#!/usr/bin/env python3
"""
Data promotion agent. Runs inside every Heavy Forwarder whose Ingest Actions output should
be promotable, reads that forwarder's own dump directory and promotes it through the
forwarder's built-in stash_hec input. Any number of forwarders work against one Search Head.

Runs as a Splunk scripted input (passAuth = splunk-system-user). Each run:
  1. Takes a non-blocking lock so runs never overlap.
  2. Identifies itself (server GUID and name from this instance's server/info) and
     registers in the Search Head KV store (promotion_agents).
  3. Publishes what it can promote (promotion_catalog, promotion_sources), every
     `catalog_interval` seconds. Rows are keyed by this agent's GUID, so agents never
     overwrite each other. Between full scans (`catalog_full_scan_interval`) only the
     newest `catalog_recent_days` UTC days are listed again; older days come from a local
     cache (.catalog.json in work_dir), and only rows that changed are written.
     With the catalog it samples the head of the newest files per sourcetype and
     publishes the indexes, hosts, sources and indexed field names seen there
     (promotion_fields). Event contents are never published.
  4. Pulls active jobs (promotion_jobs). For each job that targets data this agent holds,
     it creates its own task record (promotion_tasks, key <job id>|<agent GUID>) and:
       - selects Ingest Actions output files by day directory + filename epochs
       - streams them, keeping only events whose "time" is inside
         [earliest, latest) (and optionally matching an index filter)
       - tags each event with the indexed fields promote_job=<job id> and
         edge_forwarder=<GUID of the forwarder that wrote the file>
       - sets the event's index to the job's destination index, if the job has one
       - renames filtered files (*.stash_hec) into the staging dir below
         $SPLUNK_HOME/var/spool/splunk, where Splunk's built-in [batch://...stash_hec]
         input (INDEXED_EXTRACTIONS = hec) reads them, so this forwarder sends them to
         its indexers
       - before each file, waits while more than max_staged_bytes are staged and not yet
         read, so a long range never fills the disk with uncompressed events
  Agents never write the job record; the Search Head's "Promotion - Track indexing"
  search rolls the tasks up into the job status.

Only the Python standard library is used. An edge archive in S3 is read through a
read-only file system mount (fs_root, guarded by fs_mount); see the admin guide.
"""

import configparser
import contextlib
import datetime
import fcntl
import fnmatch
import gzip
import hashlib
import json
import logging
import logging.handlers
import os
import re
import shutil
import socket
import ssl
import stat
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib

APP_NAME = "TA-promotion_agent"
APP_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
JOBS = "promotion_jobs"
CATALOG = "promotion_catalog"
SOURCES = "promotion_sources"
FIELDS = "promotion_fields"
TASKS = "promotion_tasks"
AGENTS = "promotion_agents"
ACTIVE_JOB_STATUSES = ["pending", "running"]
STOP_JOB_STATUSES = ("cancel_requested", "cancelled", "failed", "rejected")

# events_<epoch>_<epoch>_<n>_<seq>_<guid>.ndjson[.gz|.gzip|.zst|.zstd|.lz4]
# Observed order is <latest>_<earliest>; we take min/max so order does not matter.
COMPRESSED_EXT = {".gz": "gzip", ".gzip": "gzip", ".zst": "zstd", ".zstd": "zstd", ".lz4": "lz4"}
FILE_RE = re.compile(r"^events_(\d{9,11})_(\d{9,11})_.*\.ndjson(?:\.(?:gz|gzip|zst|zstd|lz4))?$")
# The trailing GUID is the server GUID of the instance that wrote the file (the HF).
GUID_RE = re.compile(
    r"_([0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12})\.ndjson(?:\.(?:gz|gzip|zst|zstd|lz4))?$")
UNKNOWN_GUID = "UNKNOWN"
DIR_RE = {
    "year": re.compile(r"^year=(\d{4})$"),
    "month": re.compile(r"^month=(\d{1,2})$"),
    "day": re.compile(r"^day=(\d{1,2})$"),
    "sourcetype": re.compile(r"^sourcetype=(.+)$"),
}

# Splunk index names: lowercase letters, digits, _ and -, not starting with - (max 80).
INDEX_NAME_RE = re.compile(r"^[a-z0-9_][a-z0-9_-]{0,79}$")

# Indexed field that marks promoted events. Events in the dump that carry it are never
# promoted again.
JOB_FIELD = "promote_job"
# Indexed field that names the forwarder (writer GUID from the file name) a promoted event
# came from, so the Search Head can tell which hours of which forwarder are already promoted.
EDGE_FIELD = "edge_forwarder"

log = logging.getLogger("promotion_agent")


class Cancelled(Exception):
    pass


class JobError(Exception):
    pass


# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #

DEFAULTS = {
    "agent": {
        "backend": "filesystem",
        "fs_root": "/dumps/splunk9.4-filesystemout",
        "fs_mount": "",
        "work_dir": "$SPLUNK_HOME/var/promotion/work",
        "staging_dir": "$SPLUNK_HOME/var/spool/splunk/promotion",
        "file_slack_seconds": "3600",
        "max_bytes_per_job": "53687091200",
        "min_free_bytes": "10737418240",
        "max_staged_bytes": "2147483648",
        "staging_stall_seconds": "1800",
        "staging_poll_seconds": "5",
        "catalog_interval": "900",
        "catalog_recent_days": "2",
        "catalog_full_scan_interval": "86400",
        "sample_files": "3",
        "sample_lines": "200",
        "sample_max_values": "100",
        "schema_max_depth": "8",
        "schema_max_keys": "50",
        "schema_max_paths": "500",
        "schema_max_path_length": "200",
        "zstd_command": "zstd",
        "lz4_command": "lz4",
        "tag_events": "true",
        "heartbeat_interval": "300",
        "task_retention_days": "30",
        "log_level": "INFO",
    },
    "control": {
        "sh_uri": "",
        "app": "promotion_control",
        "verify_ssl": "true",
        "ca_file": "",
        "local_uri": "https://127.0.0.1:8089",
        "credential_realm": "promotion_agent",
        "credential_name": "sh_token",
        "request_timeout": "60",
    },
}


class Config:
    def __init__(self, app_dir=APP_DIR, overrides=None):
        cp = configparser.ConfigParser(interpolation=None)
        cp.read_dict(DEFAULTS)
        cp.read([
            os.path.join(app_dir, "default", "promotion_agent.conf"),
            os.path.join(app_dir, "local", "promotion_agent.conf"),
        ])
        if overrides:
            cp.read_dict(overrides)
        self.cp = cp

    def get(self, section, key):
        return os.path.expandvars(self.cp.get(section, key).strip())

    def getint(self, section, key):
        return int(self.get(section, key))

    def getbool(self, section, key):
        return self.get(section, key).lower() in ("1", "true", "yes", "t", "y", "on")


# --------------------------------------------------------------------------- #
# HTTP / KV store
# --------------------------------------------------------------------------- #

def _http(method, url, headers, body=None, timeout=60, ctx=None):
    data = None
    headers = dict(headers)
    if body is not None:
        if isinstance(body, (bytes, str)):
            data = body.encode() if isinstance(body, str) else body
        else:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
        raw = resp.read()
    if not raw:
        return None
    return json.loads(raw)


def get_credential(cfg, session_key, name):
    """Read a secret from this instance's storage/passwords (realm credential_realm)."""
    realm = cfg.get("control", "credential_realm")
    entity = urllib.parse.quote("%s:%s:" % (realm, name), safe="")
    url = "%s/servicesNS/nobody/%s/storage/passwords/%s?output_mode=json" % (
        cfg.get("control", "local_uri").rstrip("/"), APP_NAME, entity)
    # Local management port normally uses the default self-signed cert.
    ctx = ssl._create_unverified_context()
    res = _http("GET", url, {"Authorization": "Splunk %s" % session_key},
                timeout=30, ctx=ctx)
    return res["entry"][0]["content"]["clear_password"]


def get_sh_token(cfg, session_key):
    """Read the Search Head auth token from this HF's storage/passwords."""
    return get_credential(cfg, session_key, cfg.get("control", "credential_name"))


def read_app_version(app_dir=APP_DIR):
    try:
        with open(os.path.join(app_dir, "default", "app.conf")) as f:
            for line in f:
                m = re.match(r"\s*version\s*=\s*(\S+)", line)
                if m:
                    return m.group(1)
    except OSError:
        pass
    return ""


def whoami(cfg, session_key):
    """This instance's identity: server GUID (as used in dump filenames) and name."""
    url = "%s/services/server/info?output_mode=json" % cfg.get("control", "local_uri").rstrip("/")
    res = _http("GET", url, {"Authorization": "Splunk %s" % session_key}, timeout=30,
                ctx=ssl._create_unverified_context())
    c = res["entry"][0]["content"]
    return {"guid": str(c["guid"]).upper(), "hostname": c.get("serverName") or socket.gethostname(),
            "splunk_version": c.get("version", ""), "os": c.get("os_name", "")}


LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1"}


def control_target(cfg, session_key, token_reader=None):
    """Return (uri, auth_header, verify_ssl) for the KV store holding promotion_control.

    All-in-one: when sh_uri is empty or points at this host, use the session key
    Splunk passes to the scripted input. No stored token is needed.
    Otherwise use the Search Head token from storage/passwords.
    """
    uri = cfg.get("control", "sh_uri") or cfg.get("control", "local_uri")
    if urllib.parse.urlparse(uri).hostname in LOCAL_HOSTS:
        return uri, "Splunk %s" % session_key, False
    token = (token_reader or get_sh_token)(cfg, session_key)
    return uri, "Bearer %s" % token, cfg.getbool("control", "verify_ssl")


class KVStore:
    """Minimal client for /storage/collections/data on the Search Head."""

    def __init__(self, base_uri, app, auth_header, verify=True, ca_file=None, timeout=60):
        self.base = "%s/servicesNS/nobody/%s/storage/collections/data" % (
            base_uri.rstrip("/"), app)
        self.headers = {"Authorization": auth_header}
        self.timeout = timeout
        if verify:
            self.ctx = ssl.create_default_context(cafile=ca_file or None)
        else:
            self.ctx = ssl._create_unverified_context()

    def _url(self, coll, key=None, suffix=None, params=None):
        url = "%s/%s" % (self.base, coll)
        if key is not None:
            url += "/" + urllib.parse.quote(key, safe="")
        if suffix:
            url += "/" + suffix
        if params:
            url += "?" + urllib.parse.urlencode(params)
        return url

    def _do(self, method, url, body=None):
        return _http(method, url, self.headers, body, self.timeout, self.ctx)

    def query(self, coll, query=None, sort=None, limit=None):
        params = {}
        if query is not None:
            params["query"] = json.dumps(query)
        if sort:
            params["sort"] = sort
        if limit:
            params["limit"] = str(limit)
        return self._do("GET", self._url(coll, params=params)) or []

    def get(self, coll, key):
        try:
            return self._do("GET", self._url(coll, key))
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None
            raise

    def put(self, coll, key, record):
        """Insert or replace one record. (POST to .../<key> only updates existing
        records and returns 404 for new keys; batch_save upserts by _key.)"""
        rec = {k: v for k, v in record.items() if k != "_user"}
        rec["_key"] = key
        return self._do("POST", self._url(coll, suffix="batch_save"), [rec])

    def batch_save(self, coll, records, chunk=500):
        for i in range(0, len(records), chunk):
            self._do("POST", self._url(coll, suffix="batch_save"), records[i:i + chunk])

    def delete(self, coll, query):
        return self._do("DELETE", self._url(coll, params={"query": json.dumps(query)}))

    def delete_key(self, coll, key):
        try:
            return self._do("DELETE", self._url(coll, key))
        except urllib.error.HTTPError as e:
            if e.code != 404:
                raise


# --------------------------------------------------------------------------- #
# Storage backends
# --------------------------------------------------------------------------- #

def parse_writer_guid(name):
    """Server GUID of the HF that wrote the file (upper case), or UNKNOWN."""
    m = GUID_RE.search(name)
    return m.group(1).upper() if m else UNKNOWN_GUID


def parse_forwarders(value):
    """Job 'forwarders' field -> set of GUIDs, or None for all forwarders."""
    if value is None:
        return None
    if isinstance(value, (list, tuple)):
        items = value
    else:
        items = re.split(r"[\s,;|]+", str(value))
    guids = {i.strip().upper() for i in items if i and i.strip()}
    if not guids or "*" in guids:
        return None
    bad = [g for g in guids if g != UNKNOWN_GUID and not re.match(r"^[0-9A-F-]{36}$", g)]
    if bad:
        raise JobError("invalid forwarder GUID(s): %s" % ", ".join(sorted(bad)[:5]))
    return guids


def parse_file_range(name):
    m = FILE_RE.match(name)
    if not m:
        return None
    a, b = int(m.group(1)), int(m.group(2))
    return min(a, b), max(a, b)


def utc_days(lo, hi):
    d = datetime.datetime.fromtimestamp(max(lo, 0), datetime.timezone.utc).date()
    end = datetime.datetime.fromtimestamp(max(hi, 0), datetime.timezone.utc).date()
    while d <= end:
        yield d
        d += datetime.timedelta(days=1)


def _variants(n):
    # Partition values may or may not be zero-padded; try both.
    return list(dict.fromkeys(["%02d" % n, str(n)]))


def compression_of(name):
    """None (plain NDJSON), "gzip", "zstd" or "lz4", from the file name."""
    return COMPRESSED_EXT.get(os.path.splitext(name)[1].lower())


# Decompressed by the forwarder's own command: Python has no zstd or lz4 before 3.14.
TOOL_EXT = {"zstd": ".zst", "lz4": ".lz4"}


def missing_tool_message(kind):
    return ("%s is not installed on this forwarder; its %s files cannot be sampled or promoted. "
            "Install %s or set %s_command." % (kind, TOOL_EXT[kind], kind, kind))


class MissingTool(Exception):
    """The command that decompresses a file is not installed (or not where the setting says)."""

    def __init__(self, kind):
        super().__init__(missing_tool_message(kind))
        self.kind = kind


def resolve_tools(cfg=None):
    """{"zstd": absolute path or None, "lz4": ...} from zstd_command / lz4_command."""
    out = {}
    for kind in TOOL_EXT:
        cmd = cfg.get("agent", "%s_command" % kind) if cfg else kind
        out[kind] = shutil.which(cmd) if cmd else None
    return out


class _ToolStream:
    """A decompressing process's stdout. At the end of the output it waits for the process
    and raises OSError if it failed (a damaged or cut-off file), from inside the read, as a
    truncated gzip stream does, so a caller never commits what such a file gave it."""

    def __init__(self, proc, kind):
        self.proc = proc
        self.kind = kind
        self.done = False

    def _finish(self):
        err = self.proc.stderr.read().decode("utf-8", "replace").strip()
        rc = self.proc.wait()
        self.done = True
        if rc != 0:
            first = err.splitlines()[0] if err else "exit %d" % rc
            if first.startswith(self.kind + ": "):
                first = first[len(self.kind) + 2:]
            raise OSError("%s: %s" % (self.kind, first))

    def __iter__(self):
        for line in self.proc.stdout:
            yield line
        self._finish()

    def read(self, n=-1):
        b = self.proc.stdout.read(n)
        if not b or n < 0:
            self._finish()
        return b


def _close_tool(proc, stream):
    """Close the pipes; a process that was not read to the end is stopped."""
    proc.stdout.close()
    proc.stderr.close()
    if not stream.done and proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()


# Splunk runs scripted inputs with its own libraries first on the search path; the system's
# zstd / lz4 must load the system's libraries, not Splunk's copies of them.
_SPLUNK_LIB_VARS = ("LD_LIBRARY_PATH", "DYLD_LIBRARY_PATH")


def _tool_env():
    return {k: v for k, v in os.environ.items() if k not in _SPLUNK_LIB_VARS}


@contextlib.contextmanager
def open_ndjson(path, tools=None):
    kind = compression_of(path)
    if kind in TOOL_EXT:
        exe = (tools if tools is not None else resolve_tools()).get(kind)
        if not exe:
            raise MissingTool(kind)
        proc = subprocess.Popen([exe, "-dcq", "--", path], stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=_tool_env())
        stream = _ToolStream(proc, kind)
        try:
            yield stream
        finally:
            _close_tool(proc, stream)
        return
    f = gzip.open(path, "rb") if kind == "gzip" else open(path, "rb")
    try:
        yield f
    finally:
        f.close()


class StoreUnavailable(Exception):
    """The edge archive cannot be read (not mounted, missing or unreadable). Never treated
    as an empty archive: that would delete this forwarder's catalog and end jobs with
    'no files'."""


def _entries(path):
    """One directory, read with a single listing. Entry types come from the listing
    itself, so nothing is looked up per entry (on S3 through FUSE, a lookup or stat can
    be a request)."""
    with os.scandir(path) as it:
        return list(it)


class FilesystemBackend:
    """Reads the Ingest Actions layout from a directory: a local disk, NFS, or an S3
    bucket mounted read-only (Mountpoint for Amazon S3, s3fs, rclone).

    The archive is read with one listing per directory on the path to the data and one
    stat per data file (for its size). Partition values may be zero-padded or not; the
    parent's listing says which exist, so no name variant is ever tried."""
    name = "filesystem"

    def __init__(self, root, mount=None, tools=None):
        self.root = root
        self.mount = mount or None
        self.tools = tools if tools is not None else resolve_tools()

    @property
    def location(self):
        """Identifies the archive, so a cache from another archive is never reused."""
        return "file://" + os.path.realpath(self.root)

    def check(self):
        """Raise StoreUnavailable unless the archive can be read now."""
        if self.mount and not os.path.ismount(self.mount):
            raise StoreUnavailable("edge archive not mounted: %s is not a mount point (fs_mount)"
                                   % self.mount)
        try:
            st = os.stat(self.root)
        except OSError as e:
            raise StoreUnavailable("edge archive not readable: %s (%s)"
                                   % (self.root, e.strerror or e)) from e
        if not stat.S_ISDIR(st.st_mode):
            raise StoreUnavailable("edge archive is not a directory: %s" % self.root)

    @staticmethod
    def _subdirs(path, kind, want=None):
        """[(value, path)] of the partition directories of one kind in path, optionally
        only those whose value is want (a number, or the sourcetype). A directory that
        is gone (retention) has none; every other error is raised, so a failing mount
        never looks like an empty archive."""
        try:
            entries = _entries(path)
        except FileNotFoundError:
            return []
        out = []
        for e in entries:
            m = DIR_RE[kind].match(e.name)
            if not m:
                continue
            value = m.group(1)
            if want is not None and (value if kind == "sourcetype" else int(value)) != want:
                continue
            if e.is_dir():
                out.append((value, e.path))
        return out

    @staticmethod
    def _files(path):
        """[(name, size, path)] of the data files in one sourcetype directory."""
        try:
            entries = _entries(path)
        except FileNotFoundError:
            return []
        out = []
        for e in entries:
            if not (FILE_RE.match(e.name) and e.is_file()):
                continue
            try:
                out.append((e.name, e.stat().st_size, e.path))
            except FileNotFoundError:
                continue  # removed by retention since the listing
        return out

    def _day_dirs(self, date):
        """Directories of one UTC day (month and day zero-padded or not)."""
        year = os.path.join(self.root, "year=%04d" % date.year)
        return [dp for _, mp in self._subdirs(year, "month", date.month)
                for _, dp in self._subdirs(mp, "day", date.day)]

    def list_partition(self, day, sourcetype):
        """Return [(name, size, handle)] for one day/sourcetype partition."""
        self.check()
        out = []
        for dp in self._day_dirs(day):
            for _, sp in self._subdirs(dp, "sourcetype", sourcetype):
                out.extend(self._files(sp))
        return out

    @contextlib.contextmanager
    def open(self, handle):
        with open_ndjson(handle, self.tools) as f:
            yield f

    def walk(self, days=None):
        """Yield (sourcetype, date, name, size, handle) for every file, or only for the
        files of the given UTC days."""
        self.check()
        if days is not None:
            dirs = [(date, dp) for date in sorted(set(days)) for dp in self._day_dirs(date)]
        else:
            dirs = []
            for y, yp in self._subdirs(self.root, "year"):
                for mo, mp in self._subdirs(yp, "month"):
                    for d, dp in self._subdirs(mp, "day"):
                        try:
                            dirs.append((datetime.date(int(y), int(mo), int(d)), dp))
                        except ValueError:
                            continue
        for date, dp in dirs:
            for st, sp in self._subdirs(dp, "sourcetype"):
                for name, size, path in self._files(sp):
                    yield st, date, name, size, path


def make_backend(cfg):
    kind = cfg.get("agent", "backend").lower()
    if kind == "s3":
        raise ValueError(
            "backend = s3 was removed in TA-promotion_agent 3.0.0: mount the bucket read-only "
            "(for example with Mountpoint for Amazon S3), set fs_root to the archive in the "
            "mount and fs_mount to the mount point, and remove backend, s3_uri and aws_cli "
            "from local/promotion_agent.conf")
    if kind != "filesystem":
        raise ValueError("unknown backend %r" % kind)
    root, mount = cfg.get("agent", "fs_root"), cfg.get("agent", "fs_mount")
    if mount:
        r, m = os.path.normpath(root), os.path.normpath(mount)
        if r != m and not r.startswith(m.rstrip("/") + "/"):
            raise ValueError("fs_root %s must be fs_mount %s or a directory inside it" % (root, mount))
    return FilesystemBackend(root, mount, resolve_tools(cfg))


# --------------------------------------------------------------------------- #
# Catalog and registration
# --------------------------------------------------------------------------- #

CATALOG_CACHE_VERSION = 2  # 2: parts list the compression formats they hold


def scan_store(backend, days=None):
    """Walk the store (or only the given UTC days) once.

    Returns (parts, candidates):
    parts:      {"<sourcetype>|<day>": [files, bytes, earliest, latest,
                                        {writer GUID: [files, bytes, earliest, latest]},
                                        [compression formats, e.g. "zstd"]]}
    candidates: [[latest epoch, name, handle, sourcetype, day]] for every file, used to pick
                the newest files per sourcetype for field sampling.
    """
    parts, candidates = {}, []
    for st, date, name, size, handle in backend.walk(days):
        lo, hi = parse_file_range(name)
        day = date.isoformat()
        candidates.append([hi, name, handle, st, day])
        p = parts.setdefault("%s|%s" % (st, day), [0, 0, lo, hi, {}, []])
        kind = compression_of(name)
        if kind and kind not in p[5]:
            p[5].append(kind)
            p[5].sort()
        g = p[4].setdefault(parse_writer_guid(name), [0, 0, lo, hi])
        for acc in (p, g):
            acc[0] += 1
            acc[1] += size
            acc[2] = min(acc[2], lo)
            acc[3] = max(acc[3], hi)
    return parts, candidates


def newest_files(candidates, n):
    """Keep the n newest candidates per sourcetype, newest first."""
    if n <= 0:
        return {}
    top = {}
    for c in candidates:
        top.setdefault(c[3], []).append(c)
    return {st: sorted(cs, key=lambda c: (c[0], c[1]), reverse=True)[:n] for st, cs in top.items()}


def catalog_rows(parts, agent, backend_name, now):
    """parts (see scan_store) -> (catalog rows, source rows, served).

    catalog rows: one per sourcetype + UTC day held by this agent, with the number of
                  writing forwarders. Key <agent>|<sourcetype>|<day>.
    source rows:  one per writing forwarder (server GUID in the filename) held by this
                  agent. Key <agent>|<writer>.
    served:       {writer GUID: [sourcetypes]}, used to decide which jobs target this agent.
    """
    aguid = agent["guid"]
    rows, sources = [], {}
    for pkey in sorted(parts):
        st, day = pkey.rsplit("|", 1)
        files, size, lo, hi, guids = parts[pkey][:5]
        rows.append({
            "_key": "%s|%s" % (aguid, pkey), "agent": aguid, "sourcetype": st, "day": day,
            "files": files, "bytes": size, "earliest": lo, "latest": hi,
            "backend": backend_name, "forwarders": len(guids), "updated_at": now,
        })
        for guid, (gfiles, gsize, glo, ghi) in guids.items():
            s = sources.setdefault(guid, {
                "_key": "%s|%s" % (aguid, guid), "agent": aguid, "agent_host": agent["hostname"],
                "guid": guid, "sourcetypes": set(), "days": set(),
                "files": 0, "bytes": 0, "earliest": glo, "latest": ghi,
                "backend": backend_name, "updated_at": now,
            })
            s["sourcetypes"].add(st)
            s["days"].add(day)
            s["files"] += gfiles
            s["bytes"] += gsize
            s["earliest"] = min(s["earliest"], glo)
            s["latest"] = max(s["latest"], ghi)
    for s in sources.values():
        s["sourcetypes"] = sorted(s["sourcetypes"])
        s["days"] = len(s["days"])
    served = {g: s["sourcetypes"] for g, s in sources.items()}
    return rows, list(sources.values()), served


def build_catalog(backend, agent, now=None, newest_per_sourcetype=0):
    """Walk the whole store once and return (partitions, sources, served, newest).
    See catalog_rows; newest is {sourcetype: [(name, handle)]}, its newest_per_sourcetype
    newest files (by the latest epoch in the filename), newest first."""
    now = int(now or time.time())
    parts, candidates = scan_store(backend)
    rows, sources, served = catalog_rows(parts, agent, backend.name, now)
    newest = {st: [(c[1], c[2]) for c in cs]
              for st, cs in newest_files(candidates, newest_per_sourcetype).items()}
    return rows, sources, served, newest


def _row_digest(row):
    body = {k: v for k, v in row.items() if k != "updated_at"}
    return hashlib.sha1(json.dumps(body, sort_keys=True).encode()).hexdigest()[:16]


def recent_days(now, n):
    """The n newest UTC days up to now, newest first."""
    today = datetime.datetime.fromtimestamp(now, datetime.timezone.utc).date()
    return [today - datetime.timedelta(days=i) for i in range(n)]


def publish_catalog(kv, backend, agent, newest_per_sourcetype=0, cache=None,
                    recent=0, full_scan_interval=0, now=None):
    """Publish this agent's catalog and remove only this agent's stale rows.

    cache: what the previous publish found (load it from .catalog.json), or None.
    With a cache of this agent and archive (backend.location) younger than
    full_scan_interval and recent > 0, only the newest
    `recent` UTC days are listed again, the rest comes from the cache, and only catalog
    rows that changed are written or deleted. Otherwise the whole store is walked and
    every row is written, which also repairs a collection that lost rows.

    Returns (served, totals, newest, cache); newest as in build_catalog."""
    now = int(now or time.time())
    aguid = agent["guid"]
    full = (not cache or cache.get("version") != CATALOG_CACHE_VERSION
            or cache.get("agent") != aguid or cache.get("backend") != backend.name
            or cache.get("location") != backend.location
            or recent <= 0 or now - int(cache.get("full_at") or 0) >= full_scan_interval)
    keep = max(newest_per_sourcetype, 0)
    if full:
        parts, candidates = scan_store(backend)
        full_at = now
    else:
        days = recent_days(now, recent)
        fresh = {d.isoformat() for d in days}
        parts, candidates = scan_store(backend, days)
        for pkey, p in cache["parts"].items():
            if pkey.rsplit("|", 1)[1] not in fresh:
                parts[pkey] = p
        candidates += [c for cs in cache.get("newest", {}).values() for c in cs if c[4] not in fresh]
        full_at = int(cache["full_at"])

    rows, sources, served = catalog_rows(parts, agent, backend.name, now)
    digests = {r["_key"]: _row_digest(r) for r in rows}
    if full:
        kv.batch_save(CATALOG, rows)
        kv.delete(CATALOG, {"agent": aguid, "updated_at": {"$lt": now}})
        written, removed = len(rows), None
    else:
        old = cache.get("published") or {}
        changed = [r for r in rows if old.get(r["_key"]) != digests[r["_key"]]]
        gone = sorted(k for k in old if k not in digests)
        kv.batch_save(CATALOG, changed)
        for key in gone:
            kv.delete_key(CATALOG, key)
        written, removed = len(changed), len(gone)
    kv.batch_save(SOURCES, sources)
    kv.delete(SOURCES, {"agent": aguid, "updated_at": {"$lt": now}})
    log.info("action=catalog_published scan=%s partitions=%d written=%d removed=%s forwarders=%d",
             "full" if full else "recent", len(rows), written,
             "stale" if removed is None else removed, len(sources))

    newest_c = newest_files(candidates, keep)
    newest = {st: [(c[1], c[2]) for c in cs] for st, cs in newest_c.items()}
    new_cache = {"version": CATALOG_CACHE_VERSION, "agent": aguid, "backend": backend.name,
                 "location": backend.location,
                 "full_at": full_at, "parts": parts, "newest": newest_c, "published": digests}
    return served, {
        "forwarders": len(sources),
        "files": sum(s["files"] for s in sources),
        "bytes": sum(s["bytes"] for s in sources),
        "sourcetypes": sorted({st for s in sources for st in s["sourcetypes"]}),
        "decompress_missing": missing_tools(backend, {k for p in parts.values() for k in p[5]}),
    }, newest, new_cache


def missing_tools(backend, kinds):
    """The formats among kinds whose decompression command this forwarder lacks."""
    return sorted(k for k in kinds if k in TOOL_EXT and not backend.tools.get(k))


# --------------------------------------------------------------------------- #
# Field sampling: what the sourcetypes contain (envelope values and field names only)
# --------------------------------------------------------------------------- #

def read_head(f, max_lines):
    """Yield up to max_lines raw lines; stop quietly at a cut-off end (a file still
    being written, or a truncated gzip stream)."""
    it = iter(f)
    n = 0
    while n < max_lines:
        try:
            raw = next(it)
        except StopIteration:
            return
        except (EOFError, OSError, zlib.error):
            return
        n += 1
        yield raw


SCHEMA_LIMITS = {"max_depth": 8, "max_keys": 50, "max_paths": 500, "max_path_length": 200}


def schema_limits(cfg):
    return {k: cfg.getint("agent", "schema_" + k) for k in SCHEMA_LIMITS}


def json_type(v):
    if isinstance(v, bool):
        return "boolean"
    if isinstance(v, int):
        return "integer"
    if isinstance(v, float):
        return "number"
    if isinstance(v, str):
        return "string"
    if isinstance(v, dict):
        return "object"
    if isinstance(v, list):
        return "array"
    return "null"


def event_document(ev):
    """The event's JSON document (object or array), or None for raw text. Ingest Actions
    writes the raw event as a string, so a JSON sourcetype holds JSON inside that string."""
    doc = ev.get("event")
    if isinstance(doc, str) and doc.lstrip()[:1] in ("{", "["):
        try:
            doc = json.loads(doc)
        except ValueError:
            return None
    return doc if isinstance(doc, (dict, list)) else None


class FieldSample:
    """Counts what a sample of HEC events of one sourcetype holds. Only the envelope
    values (index, host, source), the names of indexed fields and the schema of JSON
    events (field paths, JSON types, how many events had each) are kept: never the
    event text or field values, which may be data that was kept out of Splunk on purpose."""

    def __init__(self, limits=None):
        self.indexes, self.hosts, self.sources, self.fields = {}, {}, {}, {}
        self.events = self.files = 0
        self.limits = dict(SCHEMA_LIMITS, **(limits or {}))
        self.schema = {}  # path -> [types set, events, truncated]
        self.json_events = self.raw_events = 0
        self.schema_truncated = False

    def _walk(self, doc):
        """{path: [types, truncated]} for one document, within the limits."""
        lim, seen, new = self.limits, {}, [0]

        def note(path, v, truncated=False):
            if len(path) > lim["max_path_length"]:
                self.schema_truncated = True
                return False
            e = seen.get(path)
            if e is None:
                if path not in self.schema:
                    if len(self.schema) + new[0] >= lim["max_paths"]:
                        self.schema_truncated = True
                        return False
                    new[0] += 1
                e = seen[path] = [set(), False]
            e[0].add(json_type(v))
            e[1] = e[1] or truncated
            return True

        def children(path, v):
            if isinstance(v, dict):
                return [((path + "." + k) if path else k, x) for k, x in v.items()]
            return [(path + "[]", x) for x in v]

        if isinstance(doc, dict) and len(doc) > lim["max_keys"]:
            # A whole event keyed by data (users, IPs): its keys are data, so none are kept.
            note("{}", doc, True)
            return seen
        stack = [(p, x, 1) for p, x in children("", doc)]
        while stack:
            path, v, depth = stack.pop()
            container = isinstance(v, (dict, list)) and len(v) > 0
            wide = isinstance(v, dict) and len(v) > lim["max_keys"]
            deep = container and depth >= lim["max_depth"]
            if not note(path, v, wide or deep) or not container or wide or deep:
                continue
            stack.extend((p, x, depth + 1) for p, x in children(path, v))
        return seen

    def _add_schema(self, ev):
        doc = event_document(ev)
        if doc is None:
            self.raw_events += 1
            return
        self.json_events += 1
        for path, (types, truncated) in self._walk(doc).items():
            e = self.schema.setdefault(path, [set(), 0, False])
            e[0] |= types
            e[1] += 1
            e[2] = e[2] or truncated

    @staticmethod
    def _inc(d, v):
        if v is None or v == "":
            return
        v = str(v)
        d[v] = d.get(v, 0) + 1

    def add_line(self, raw):
        line = raw.strip()
        if not line:
            return
        try:
            ev = json.loads(line)
        except ValueError:
            return
        if not isinstance(ev, dict):
            return
        fields = ev.get("fields")
        if isinstance(fields, dict) and JOB_FIELD in fields:
            return  # output of an earlier promotion; never promoted again
        self.events += 1
        self._add_schema(ev)
        self._inc(self.indexes, ev.get("index"))
        self._inc(self.hosts, ev.get("host"))
        self._inc(self.sources, ev.get("source"))
        if isinstance(fields, dict):
            for k in fields:
                self._inc(self.fields, k)

    def summary(self, max_values):
        def top(d):
            vals = sorted(d, key=lambda k: (-d[k], k))
            return vals[:max_values], len(vals) > max_values
        indexes, _ = top(self.indexes)
        hosts, hosts_more = top(self.hosts)
        sources, sources_more = top(self.sources)
        fields, fields_more = top(self.fields)
        return {
            "indexes": indexes, "hosts": hosts, "sources": sources, "indexed_fields": fields,
            "hosts_truncated": hosts_more, "sources_truncated": sources_more,
            "fields_truncated": fields_more,
            "events_sampled": self.events, "files_sampled": self.files,
            "schema": [{"path": p, "types": sorted(e[0]), "count": e[1], "truncated": e[2]}
                       for p, e in sorted(self.schema.items(), key=lambda kv: (-kv[1][1], kv[0]))],
            "json_events": self.json_events, "raw_events": self.raw_events,
            "schema_truncated": self.schema_truncated,
        }


def sample_sourcetype(backend, files, max_lines, max_values, limits=None):
    """Sample the first max_lines events of each (name, handle) in files."""
    s = FieldSample(limits)
    skipped = set()
    for name, handle in files:
        kind = compression_of(name)
        if kind in TOOL_EXT and not backend.tools.get(kind):
            if kind not in skipped:
                log.warning("action=sample_skipped tool=%s reason=%s", kind, missing_tool_message(kind))
                skipped.add(kind)
            continue
        try:
            with backend.open(handle) as f:
                for raw in read_head(f, max_lines):
                    s.add_line(raw)
            s.files += 1
        except Exception as e:  # noqa: BLE001 - one unreadable file must not stop sampling
            log.warning("action=sample_failed file=%s error=%s", name, e)
    return s.summary(max_values)


def publish_fields(kv, cfg, backend, agent, newest, cache, now=None):
    """Publish one promotion_fields row per sourcetype this agent holds.

    cache: {sourcetype: {"files": [names], "summary": {...}}} from the previous run.
    A sourcetype is sampled again only when its newest files changed, so an unchanged
    store costs no reads. Returns the new cache."""
    now = int(now or time.time())
    max_lines = cfg.getint("agent", "sample_lines")
    max_values = cfg.getint("agent", "sample_max_values")
    limits = schema_limits(cfg)
    new_cache, rows = {}, []
    for st, files in sorted(newest.items()):
        names = [n for n, _ in files]
        hit = cache.get(st)
        # A summary without "schema" was written by an older agent: sample it once more.
        if hit and hit.get("files") == names and "schema" in (hit.get("summary") or {}):
            entry = hit
        else:
            entry = {"files": names, "sampled_at": now,
                     "summary": sample_sourcetype(backend, files, max_lines, max_values, limits)}
        new_cache[st] = entry
        summary = dict(entry["summary"], schema=json.dumps(entry["summary"]["schema"], separators=(",", ":")))
        rows.append(dict(summary, _key="%s|%s" % (agent["guid"], st),
                         agent=agent["guid"], sourcetype=st,
                         sampled_at=entry.get("sampled_at", now), updated_at=now))
    kv.batch_save(FIELDS, rows)
    kv.delete(FIELDS, {"agent": agent["guid"], "updated_at": {"$lt": now}})
    log.info("action=fields_published sourcetypes=%d sampled=%d", len(rows),
             sum(1 for st in new_cache if cache.get(st) is not new_cache[st]))
    return new_cache


def heartbeat(kv, cfg, agent, totals=None):
    """Register this forwarder (name, versions) in promotion_agents."""
    rec = kv.get(AGENTS, agent["guid"]) or {}
    rec.update({
        "guid": agent["guid"], "hostname": agent["hostname"],
        "splunk_version": agent.get("splunk_version", ""), "os": agent.get("os", ""),
        "agent_version": read_app_version(), "backend": cfg.get("agent", "backend"),
        "max_bytes_per_job": cfg.getint("agent", "max_bytes_per_job"),
        "last_seen": int(time.time()),
    })
    if totals is not None:
        rec.update(totals)
        rec["catalog_at"] = int(time.time())
    kv.put(AGENTS, agent["guid"], rec)


# --------------------------------------------------------------------------- #
# Output: Splunk's built-in stash_hec input on this forwarder
# --------------------------------------------------------------------------- #

# Splunk's default inputs.conf reads every file under $SPLUNK_HOME/var/spool/splunk whose
# name ends in "stash_hec" with sourcetype stash_hec (INDEXED_EXTRACTIONS = hec), then
# deletes it. Each event's own time, host, source, sourcetype, index and fields apply.
STAGED_SUFFIX = ".stash_hec"


def staged_name(name):
    """events_..._<guid>.ndjson[.gz|.gzip|.zst|.zstd|.lz4] -> events_..._<guid>.stash_hec"""
    if compression_of(name):
        name = os.path.splitext(name)[0]
    if name.endswith(".ndjson"):
        name = name[:-len(".ndjson")]
    return name + STAGED_SUFFIX


class GuardedWriter:
    """Fails the task instead of filling the disk: filtered events are written
    uncompressed, so one file can be many times the size of its .gz source."""
    CHECK_EVERY = 64 * 1024 * 1024

    def __init__(self, f, free_fn, min_free, check_every=None):
        self.f, self.free_fn, self.min_free = f, free_fn, min_free
        self.check_every = check_every or self.CHECK_EVERY
        self.unchecked = 0

    def write(self, b):
        self.unchecked += len(b)
        if self.unchecked >= self.check_every:
            self.unchecked = 0
            free = self.free_fn()
            if free is not None and free < self.min_free:
                raise JobError("stopped: free disk space fell below min_free_bytes (free=%d, min=%d)"
                               % (free, self.min_free))
        return self.f.write(b)


class StagingSink:
    """Filtered files are written to work/<job>/, then renamed into staging/<job>/,
    where Splunk's stash_hec batch input indexes and deletes them."""

    def __init__(self, work_root, staging_root, job_key):
        self.work = os.path.join(work_root, job_key)
        self.staging_root = staging_root
        self.staging = os.path.join(staging_root, job_key)
        os.makedirs(self.work, exist_ok=True)
        os.makedirs(self.staging, exist_ok=True)
        self.tmp = self.f = None

    def free_bytes(self):
        return shutil.disk_usage(self.work).free

    def staged_bytes(self):
        """Bytes staged by any job on this forwarder that the stash_hec input has not read yet."""
        total = 0
        for dirpath, _, names in os.walk(self.staging_root):
            for n in names:
                if n.endswith(STAGED_SUFFIX):
                    with contextlib.suppress(OSError):
                        total += os.path.getsize(os.path.join(dirpath, n))
        return total

    def begin(self, name, min_free=0):
        self.name_out = staged_name(name)
        self.tmp = os.path.join(self.work, self.name_out)
        self.f = open(self.tmp, "wb")
        return GuardedWriter(self.f, self.free_bytes, min_free) if min_free > 0 else self.f

    def end(self, kept):
        self.f.close()
        if kept:
            # Same filesystem -> atomic; the input never sees partial files (and the work
            # file's name does not end in stash_hec, so it is never read early).
            os.replace(self.tmp, os.path.join(self.staging, self.name_out))
        else:
            os.remove(self.tmp)

    def close(self):
        if self.f and not self.f.closed:
            self.f.close()
        shutil.rmtree(self.work, ignore_errors=True)

    def done_message(self, events, files):
        return "%d events from %d files handed to the stash_hec input" % (events, files)


def make_sink(cfg, job_key):
    return StagingSink(cfg.get("agent", "work_dir"), cfg.get("agent", "staging_dir"), job_key)


# --------------------------------------------------------------------------- #
# Job processing
# --------------------------------------------------------------------------- #

def select_files(backend, sourcetype, earliest, latest, slack, forwarders=None):
    """Files whose (slack-widened) epoch range overlaps [earliest, latest).

    forwarders: set of writer GUIDs to include, or None for all.
    """
    picked = {}
    for day in utc_days(earliest - slack, latest + slack):
        for name, size, handle in backend.list_partition(day, sourcetype):
            if forwarders is not None and parse_writer_guid(name) not in forwarders:
                continue
            lo, hi = parse_file_range(name)
            if hi + slack > earliest and lo - slack < latest:
                picked.setdefault(name, (lo, name, size, handle))
    return [(n, s, h) for _, n, s, h in sorted(picked.values())]


def filter_stream(src, dst, earliest, latest, index_filter, job_id, tag, target_index=None, writer=None,
                  ranges=None):
    """Copy matching NDJSON lines from src to dst. Returns (kept, skipped, bad).

    Events that already carry promote_job (output of an earlier promotion that was written
    to the dump again) are skipped, so a promotion loop cannot multiply events.
    target_index: send every event to this index instead of its own (index_filter still
    matches the original index).
    writer: the file's writer GUID; tagged events get edge_forwarder=<writer> unless it is
    None or UNKNOWN.
    ranges: {index: [(earliest, latest), ...]} of a select job; an event is kept only inside
    one of its index's ranges."""
    stamp = writer if writer not in (None, UNKNOWN_GUID) else None
    kept = skipped = bad = 0
    match_all = index_filter in ("", "*")
    for raw in src:
        line = raw.strip()
        if not line:
            continue
        try:
            ev = json.loads(line)
            t = float(ev["time"])
        except (ValueError, KeyError, TypeError):
            bad += 1
            continue
        if t < earliest or t >= latest:
            skipped += 1
            continue
        if not match_all and not fnmatch.fnmatchcase(str(ev.get("index", "")), index_filter):
            skipped += 1
            continue
        if ranges is not None and not any(lo <= t < hi for lo, hi in ranges.get(str(ev.get("index", "")), ())):
            skipped += 1
            continue
        fields = ev.get("fields")
        if isinstance(fields, dict) and JOB_FIELD in fields:
            skipped += 1
            continue
        if tag or target_index:
            if tag:
                if not isinstance(fields, dict):
                    fields = {}
                    ev["fields"] = fields
                fields[JOB_FIELD] = job_id
                if stamp:
                    fields[EDGE_FIELD] = stamp
            if target_index:
                ev["index"] = target_index
            dst.write(json.dumps(ev, ensure_ascii=False, separators=(",", ":")).encode("utf-8") + b"\n")
        else:
            dst.write(line + b"\n")
        kept += 1
    return kept, skipped, bad


def parse_select(value):
    """A job's select (JSON string or list) -> {writer GUID: {index: [(earliest, latest), ...]}},
    or None when the job has none. Raises JobError on a malformed selection."""
    if value in (None, "", []):
        return None
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            raise JobError("invalid select: not JSON")
    if not isinstance(value, list) or not value:
        raise JobError("invalid select: expected a non-empty list")
    out = {}
    for entry in value:
        if not isinstance(entry, dict):
            raise JobError("invalid select: entries must be objects")
        guid = str(entry.get("forwarder") or "").strip().upper()
        index = str(entry.get("index") or "").strip()
        if not guid or not index:
            raise JobError("invalid select: forwarder and index are required")
        try:
            lo, hi = float(entry["earliest"]), float(entry["latest"])
        except (KeyError, TypeError, ValueError):
            raise JobError("invalid select: earliest and latest must be numbers")
        if not lo < hi:
            raise JobError("invalid select: earliest must be before latest")
        out.setdefault(guid, {}).setdefault(index, []).append((lo, hi))
    return out


def _num(v, name):
    try:
        return float(v)
    except (TypeError, ValueError):
        raise JobError("invalid %s: %r" % (name, v))


def task_key(job_id, agent_guid):
    return "%s|%s" % (job_id, agent_guid)


def is_targeted(job, served):
    """Does this job need this agent? Same rule the promote_submit macro uses to count
    agents_expected: the agent holds the sourcetype for at least one selected writer."""
    st = str(job.get("sourcetype") or "").strip()
    try:
        fwd = parse_forwarders(job.get("forwarders"))
    except JobError:
        fwd = None  # invalid selection: take the job so the error is reported on a task
    return any(st in sts and (fwd is None or w in fwd) for w, sts in served.items())


def job_stopped(kv, job_key):
    cur = kv.get(JOBS, job_key)
    return cur is None or cur.get("status") in STOP_JOB_STATUSES


class Task:
    """This agent's share of one job (promotion_tasks). Only this agent writes it."""
    STATS = ("files_total", "files_done", "bytes_read", "events_staged",
             "events_skipped", "events_bad")

    def __init__(self, kv, job, agent, min_interval=5):
        self.kv = kv
        self.job_id = job.get("job_id") or job["_key"]
        self.key = task_key(self.job_id, agent["guid"])
        self.min_interval = min_interval
        self.last_save = 0
        self.rec = {"job_id": self.job_id, "agent": agent["guid"], "agent_host": agent["hostname"],
                    "status": "running", "started_at": int(time.time()), "message": "selecting files"}
        self.rec.update({k: 0 for k in self.STATS})
        self.save(force=True)

    def save(self, force=False, **changes):
        self.rec.update(changes)
        now = time.time()
        if force or now - self.last_save >= self.min_interval:
            self.rec["updated_at"] = int(now)
            self.kv.put(TASKS, self.key, self.rec)
            self.last_save = now

    def finish(self, status, message):
        self.save(force=True, status=status, finished_at=int(time.time()), message=message[:1000])


_sleep = time.sleep
_now = time.time


def wait_for_room(cfg, kv, sink, task, job_key):
    """Back-pressure: before staging the next file, wait until the stash_hec input has read
    enough of what is already staged, and free disk is above min_free_bytes. Cancels and
    fails like the rest of the task; fails if the staged data stops shrinking."""
    max_staged = cfg.getint("agent", "max_staged_bytes")
    min_free = cfg.getint("agent", "min_free_bytes")
    stall = cfg.getint("agent", "staging_stall_seconds")
    poll = max(1, cfg.getint("agent", "staging_poll_seconds"))
    staged = sink.staged_bytes()
    free = sink.free_bytes()
    if staged <= max_staged and (free is None or free >= min_free):
        return
    log.info("action=staging_wait job=%s staged=%d free=%s", task.job_id, staged, free)
    low, low_at = staged, _now()
    while True:
        if staged == 0 and free is not None and free < min_free:
            raise JobError("not enough free disk space (free=%d, min_free_bytes=%d)" % (free, min_free))
        if job_stopped(kv, job_key):
            raise Cancelled()
        task.save(message="waiting for the forwarder to send %s staged" % _fmt_bytes(staged))
        _sleep(poll)
        staged = sink.staged_bytes()
        free = sink.free_bytes()
        if staged <= max_staged and (free is None or free >= min_free):
            task.save(message="promoting")
            return
        if staged < low:
            low, low_at = staged, _now()
        elif _now() - low_at > stall:
            raise JobError("staged events were not read for %d s (%s waiting); check that the "
                           "stash_hec batch input is enabled and the forwarder can reach its "
                           "indexers" % (stall, _fmt_bytes(staged)))


def _fmt_bytes(n):
    for unit in ("B", "KiB", "MiB", "GiB"):
        if n < 1024 or unit == "GiB":
            return ("%d %s" % (n, unit)) if unit == "B" else ("%.1f %s" % (n, unit))
        n /= 1024.0


def run_task(cfg, backend, kv, job, task, sink_factory):
    key = job["_key"]
    job_id = task.job_id
    slack = cfg.getint("agent", "file_slack_seconds")
    tag = cfg.getbool("agent", "tag_events")

    sourcetype = str(job.get("sourcetype") or "").strip()
    index_filter = str(job.get("index_filter") or "*").strip()
    target_index = str(job.get("target_index") or "").strip()
    if target_index in ("*", "-"):
        target_index = ""
    forwarders = parse_forwarders(job.get("forwarders"))
    selection = parse_select(job.get("select"))
    if selection is not None:
        index_filter = "*"
    earliest = _num(job.get("earliest"), "earliest")
    latest = _num(job.get("latest"), "latest")
    if not sourcetype or sourcetype == "*" or "/" in sourcetype or ".." in sourcetype:
        raise JobError("invalid sourcetype %r" % sourcetype)
    if earliest <= 0 or latest <= earliest:
        raise JobError("invalid time range %s - %s" % (earliest, latest))
    if target_index and not INDEX_NAME_RE.match(target_index):
        raise JobError("invalid destination index %r" % target_index)

    files = select_files(backend, sourcetype, earliest, latest, slack, forwarders)
    if selection is not None:
        files = [f for f in files if parse_writer_guid(f[0]) in selection]
    # Only the files this job reads count: a tool missing for other files is no reason to fail.
    missing = missing_tools(backend, {compression_of(n) for n, _, _ in files})
    if missing:
        raise MissingTool(missing[0])
    total = sum(s for _, s, _ in files)
    log.info("action=task_selected job=%s sourcetype=%s earliest=%d latest=%d forwarders=%s "
             "target_index=%s files=%d bytes=%d", job_id, sourcetype, earliest, latest,
             "all" if forwarders is None else len(forwarders), target_index or "original",
             len(files), total)
    if not files:
        task.finish("done", "no files in this time range")
        return

    max_bytes = cfg.getint("agent", "max_bytes_per_job")
    if total > max_bytes:
        raise JobError("selected %d bytes exceeds max_bytes_per_job=%d" % (total, max_bytes))

    min_free = cfg.getint("agent", "min_free_bytes")
    sink = sink_factory(key)
    unstamped = 0
    try:
        task.save(force=True, files_total=len(files), message="promoting")
        for name, size, handle in files:
            if job_stopped(kv, key):
                raise Cancelled()
            wait_for_room(cfg, kv, sink, task, key)
            with backend.open(handle) as src:
                dst = sink.begin(name, min_free)
                writer = parse_writer_guid(name)
                kept, skipped, bad = filter_stream(src, dst, earliest, latest, index_filter, job_id, tag,
                                                    target_index, writer=writer,
                                                    ranges=None if selection is None else selection[writer])
                if writer == UNKNOWN_GUID:
                    unstamped += kept
                sink.end(kept)
            r = task.rec
            task.save(files_done=r["files_done"] + 1, bytes_read=r["bytes_read"] + size,
                      events_staged=r["events_staged"] + kept,
                      events_skipped=r["events_skipped"] + skipped,
                      events_bad=r["events_bad"] + bad)
    finally:
        sink.close()

    message = sink.done_message(task.rec["events_staged"], task.rec["files_done"])
    if tag and unstamped:
        message += "; %d event(s) without edge_forwarder (file names without a forwarder GUID)" % unstamped
    task.finish("done", message)
    log.info("action=task_done job=%s %s", job_id,
             " ".join("%s=%s" % (k, task.rec[k]) for k in Task.STATS))


def process_jobs(cfg, backend, kv, agent, served, sink_factory):
    jobs = kv.query(JOBS, {"status": {"$in": ACTIVE_JOB_STATUSES}}, sort="submitted_at")
    if not jobs:
        return
    ids = [j.get("job_id") or j["_key"] for j in jobs]
    done = {t.get("job_id") for t in kv.query(TASKS, {"agent": agent["guid"], "job_id": {"$in": ids}})}
    for job in jobs:
        job_id = job.get("job_id") or job["_key"]
        if job_id in done or not is_targeted(job, served):
            continue
        task = Task(kv, job, agent)
        try:
            run_task(cfg, backend, kv, job, task, sink_factory)
        except Cancelled:
            log.info("action=task_cancelled job=%s", job_id)
            task.finish("cancelled", "cancelled; events already handed over will still be indexed")
        except Exception as e:  # noqa: BLE001 - report every failure on the task
            log.exception("action=task_failed job=%s", job_id)
            with contextlib.suppress(Exception):
                task.finish("failed", str(e))


def recover_stale(kv, agent):
    """We hold the lock, so any 'running' task of this agent is orphaned."""
    for t in kv.query(TASKS, {"agent": agent["guid"], "status": "running"}):
        log.warning("action=task_orphaned task=%s", t["_key"])
        t.update(status="failed", finished_at=int(time.time()), updated_at=int(time.time()),
                 message="the promotion stopped on this forwarder while the task was running (Splunk or the add-on restarted); resubmit the job")
        kv.put(TASKS, t["_key"], t)


def purge_old_tasks(kv, agent, days):
    kv.delete(TASKS, {"agent": agent["guid"], "updated_at": {"$lt": int(time.time()) - days * 86400}})


def cleanup_staging(staging_root, min_age=600):
    """Remove empty per-job staging dirs once the stash_hec input has drained them."""
    if not os.path.isdir(staging_root):
        return
    now = time.time()
    for name in os.listdir(staging_root):
        p = os.path.join(staging_root, name)
        try:
            if os.path.isdir(p) and not os.listdir(p) and now - os.path.getmtime(p) > min_age:
                os.rmdir(p)
        except OSError:
            pass


# --------------------------------------------------------------------------- #
# Entry point
# --------------------------------------------------------------------------- #

def setup_logging(level):
    path = os.path.join(os.environ.get("SPLUNK_HOME", "/opt/splunk"),
                        "var", "log", "splunk", "promotion_agent.log")
    handler = logging.handlers.RotatingFileHandler(path, maxBytes=25 * 1024 * 1024,
                                                   backupCount=5)
    handler.setFormatter(logging.Formatter(
        "%(asctime)s %(levelname)s pid=%(process)d %(message)s"))
    log.addHandler(handler)
    log.setLevel(getattr(logging, level.upper(), logging.INFO))


def load_state(path):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_state(path, state):
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(state, f)
    os.replace(tmp, path)


def run_once(cfg, kv, backend, agent, state, sink_factory, now=None):
    """One agent cycle. Returns the updated state."""
    now = now or time.time()
    recover_stale(kv, agent)
    if now - state.get("catalog_at", 0) >= cfg.getint("agent", "catalog_interval") or "served" not in state:
        try:
            sample_files = cfg.getint("agent", "sample_files")
            cache_path = os.path.join(cfg.get("agent", "work_dir"), ".catalog.json")
            served, totals, newest, cache = publish_catalog(
                kv, backend, agent, sample_files, load_state(cache_path) or None,
                cfg.getint("agent", "catalog_recent_days"),
                cfg.getint("agent", "catalog_full_scan_interval"), now)
            save_state(cache_path, cache)
            state.update(catalog_at=int(now), served=served)
            heartbeat(kv, cfg, agent, totals)
            state["heartbeat_at"] = int(now)
            purge_old_tasks(kv, agent, cfg.getint("agent", "task_retention_days"))
            if sample_files > 0:
                try:
                    state["field_samples"] = publish_fields(
                        kv, cfg, backend, agent, newest, state.get("field_samples") or {}, now)
                except Exception:  # noqa: BLE001 - sampling must never block promotions
                    log.exception("action=fields_failed")
        except Exception:  # noqa: BLE001
            log.exception("action=catalog_failed")
    elif now - state.get("heartbeat_at", 0) >= cfg.getint("agent", "heartbeat_interval"):
        try:
            heartbeat(kv, cfg, agent)
            state["heartbeat_at"] = int(now)
        except Exception:  # noqa: BLE001 - registration must never block promotions
            log.exception("action=heartbeat_failed")
    process_jobs(cfg, backend, kv, agent, state.get("served") or {}, sink_factory)
    return state


def main():
    session_key = sys.stdin.readline().strip()
    cfg = Config()
    setup_logging(cfg.get("agent", "log_level"))

    work_root = cfg.get("agent", "work_dir")
    staging_root = cfg.get("agent", "staging_dir")
    os.makedirs(work_root, exist_ok=True)
    os.makedirs(staging_root, exist_ok=True)

    lock = open(os.path.join(work_root, ".lock"), "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return 0

    try:
        agent = whoami(cfg, session_key)
        uri, auth, verify = control_target(cfg, session_key)
        kv = KVStore(uri, cfg.get("control", "app"), auth, verify=verify,
                     ca_file=cfg.get("control", "ca_file"),
                     timeout=cfg.getint("control", "request_timeout"))
        backend = make_backend(cfg)
        state_path = os.path.join(work_root, ".state.json")
        state = run_once(cfg, kv, backend, agent, load_state(state_path),
                         lambda job_key: make_sink(cfg, job_key))
        save_state(state_path, state)
        cleanup_staging(staging_root)
    except Exception:  # noqa: BLE001
        log.exception("action=run_failed")
        return 1
    finally:
        fcntl.flock(lock, fcntl.LOCK_UN)
        lock.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
