"""Tests for the promotion agent. Run: python3 -m unittest discover -s tests -v"""
import contextlib
import copy
import datetime
import json
import os
import shutil
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "TA-promotion_agent", "bin"))
import promotion_agent as ra  # noqa: E402

# 2026-11-19 06:00:00 UTC, matches the sample file events_1795071600_1795068000_...
H06 = 1795068000
HOUR = 3600
GUID = "5A8D3399-FD7B-41CB-B0A9-23CC0BCE0EF8"
GUID2 = "BF6301FD-4484-45FA-802E-F657F1AFB5F7"
AGENT = {"guid": GUID, "hostname": "hf1"}


class FakeKV:
    def __init__(self):
        self.data = {}

    def _c(self, coll):
        return self.data.setdefault(coll, {})

    def query(self, coll, query=None, sort=None, limit=None):
        rows = [copy.deepcopy(r) for r in self._c(coll).values()]

        def ok(r):
            for k, v in (query or {}).items():
                if isinstance(v, dict) and "$in" in v:
                    if r.get(k) not in v["$in"]:
                        return False
                elif isinstance(v, dict) and "$lt" in v:
                    if not r.get(k, 0) < v["$lt"]:
                        return False
                elif r.get(k) != v:
                    return False
            return True
        rows = [r for r in rows if ok(r)]
        if sort:
            rows.sort(key=lambda r: r.get(sort, 0))
        return rows

    def get(self, coll, key):
        r = self._c(coll).get(key)
        return copy.deepcopy(r) if r is not None else None

    def put(self, coll, key, rec):
        rec = dict(rec, _key=key)
        self._c(coll)[key] = copy.deepcopy(rec)

    def batch_save(self, coll, recs):
        for r in recs:
            self.put(coll, r["_key"], r)

    def delete(self, coll, query):
        for r in self.query(coll, query):
            del self._c(coll)[r["_key"]]

    def delete_key(self, coll, key):
        self._c(coll).pop(key, None)


def event(t, index="_internal", st="splunkd", fields=True):
    ev = {"time": t, "event": "msg at %s" % t, "host": "h1",
          "source": "/opt/splunk/var/log/splunk/splunkd.log",
          "sourcetype": st, "index": index}
    if fields:
        ev["fields"] = {"node_guid": "abc"}
    return ev


def compress(body, fmt):
    """Compress like Ingest Actions would, with the gzip module or the local zstd / lz4 CLI."""
    import gzip
    import subprocess
    if fmt is None:
        return body
    if fmt in ("gz", "gzip"):
        return gzip.compress(body)
    tool = "zstd" if fmt in ("zst", "zstd") else "lz4"
    return subprocess.run([tool, "-c", "-q"], input=body, stdout=subprocess.PIPE, check=True).stdout


HAVE_ZSTD = bool(shutil.which("zstd"))
HAVE_LZ4 = bool(shutil.which("lz4"))
ALL_FORMATS = [None, "gz", "gzip"] + (["zst", "zstd"] if HAVE_ZSTD else []) + (["lz4"] if HAVE_LZ4 else [])


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = self.tmp.name
        self.dumps = os.path.join(root, "dumps")
        self.cfg = ra.Config(app_dir=os.path.join(root, "noapp"), overrides={"agent": {
            "fs_root": self.dumps,
            "work_dir": os.path.join(root, "work"),
            "staging_dir": os.path.join(root, "staging"),
            "min_free_bytes": "0",
        }})
        os.makedirs(self.cfg.get("agent", "work_dir"))
        os.makedirs(self.cfg.get("agent", "staging_dir"))
        self.kv = FakeKV()
        self.backend = ra.FilesystemBackend(self.dumps)

    def tearDown(self):
        self.tmp.cleanup()

    def write_hour(self, start, events, st="splunkd", gz=False, guid=GUID, fmt=None, body=None):
        d = datetime.datetime.fromtimestamp(start, datetime.timezone.utc)
        p = os.path.join(self.dumps, "year=%d" % d.year, "month=%02d" % d.month,
                         "day=%02d" % d.day, "sourcetype=%s" % st)
        os.makedirs(p, exist_ok=True)
        name = "events_%d_%d_0_000000_%s.ndjson" % (start + HOUR, start, guid)
        if body is None:
            body = "".join(json.dumps(e) + "\n" for e in events).encode()
            body = compress(body, fmt or ("gz" if gz else None))
        if fmt or gz:
            name += "." + (fmt or "gz")
        with open(os.path.join(p, name), "wb") as f:
            f.write(body)
        return name

    def submit(self, earliest, latest, st="splunkd", idx="*", key="job1", fwd=None, target=None):
        job = {"job_id": key, "sourcetype": st, "index_filter": idx,
               "earliest": earliest, "latest": latest, "status": "pending", "submitted_at": 1}
        if fwd is not None:
            job["forwarders"] = fwd
        if target is not None:
            job["target_index"] = target
        self.kv.put(ra.JOBS, key, job)

    def agent_run(self, agent=AGENT, served=None):
        """One agent cycle: catalog (for 'served') + jobs, batch output."""
        if served is None:
            served = ra.build_catalog(self.backend, agent)[2]
        ra.process_jobs(self.cfg, self.backend, self.kv, agent, served, self.sink)

    def sink(self, job_key):
        return ra.make_sink(self.cfg, job_key)

    def task(self, key="job1", agent=AGENT):
        return self.kv.get(ra.TASKS, ra.task_key(key, agent["guid"]))

    def staged_events(self, key="job1"):
        d = os.path.join(self.cfg.get("agent", "staging_dir"), key)
        out = []
        for n in sorted(os.listdir(d)):
            with open(os.path.join(d, n)) as f:
                out += [json.loads(l) for l in f if l.strip()]
        return out


class TestFileSelection(Base):
    def test_parse_file_range_either_order(self):
        self.assertEqual(ra.parse_file_range(
            "events_1795071600_1795068000_0_000000_%s.ndjson" % GUID), (H06, H06 + HOUR))
        self.assertEqual(ra.parse_file_range(
            "events_1795068000_1795071600_0_000000_x.ndjson.gz"), (H06, H06 + HOUR))
        self.assertIsNone(ra.parse_file_range("something_else.ndjson"))

    def test_selects_overlapping_hours_with_slack(self):
        for h in range(6):
            self.write_hour(H06 + h * HOUR, [event(H06 + h * HOUR + 1)])
        # 08:30 - 09:30, no slack -> 08:00 and 09:00 files
        files = ra.select_files(self.backend, "splunkd", H06 + 2.5 * HOUR, H06 + 3.5 * HOUR, 0)
        self.assertEqual([ra.parse_file_range(n)[0] for n, _, _ in files],
                         [H06 + 2 * HOUR, H06 + 3 * HOUR])
        # 1h slack widens by one file each side
        files = ra.select_files(self.backend, "splunkd", H06 + 2.5 * HOUR, H06 + 3.5 * HOUR, HOUR)
        self.assertEqual(len(files), 4)

    def test_crosses_utc_midnight(self):
        midnight = 1795132800  # 2026-11-20 00:00 UTC
        self.write_hour(midnight - HOUR, [event(midnight - 10)])
        self.write_hour(midnight, [event(midnight + 10)])
        files = ra.select_files(self.backend, "splunkd", midnight - 60, midnight + 60, 0)
        self.assertEqual(len(files), 2)

    def test_unpadded_partitions(self):
        p = os.path.join(self.dumps, "year=2026", "month=11", "day=5", "sourcetype=splunkd")
        os.makedirs(p)
        start = 1793836800  # 2026-11-05 00:00 UTC
        open(os.path.join(p, "events_%d_%d_0_0_x.ndjson" % (start + HOUR, start)), "w").close()
        self.assertEqual(len(ra.select_files(self.backend, "splunkd", start, start + 60, 0)), 1)


class TestStaging(unittest.TestCase):
    def test_staged_name_matches_builtin_stash_hec_input(self):
        base = "events_1795071600_1795068000_0_000000_%s" % GUID
        for src in (base + ".ndjson", base + ".ndjson.gz"):
            self.assertEqual(ra.staged_name(src), base + ".stash_hec")


class CompressionTest(Base):
    ENDINGS = [".ndjson", ".ndjson.gz", ".ndjson.gzip", ".ndjson.zst", ".ndjson.zstd", ".ndjson.lz4"]

    def test_file_re_accepts_all_endings(self):
        base = "events_1795071600_1795068000_0_000000_%s" % GUID
        for end in self.ENDINGS:
            self.assertTrue(ra.FILE_RE.match(base + end), end)
            self.assertEqual(ra.parse_writer_guid(base + end), GUID, end)
        self.assertIsNone(ra.FILE_RE.match(base + ".ndjson.bz2"))

    def test_staged_name_strips_every_ending(self):
        base = "events_1795071600_1795068000_0_000000_%s" % GUID
        for end in self.ENDINGS:
            self.assertEqual(ra.staged_name(base + end), base + ".stash_hec", end)

    def test_compression_of(self):
        self.assertEqual([ra.compression_of("x" + e) for e in self.ENDINGS],
                         [None, "gzip", "gzip", "zstd", "zstd", "lz4"])

    def test_promote_each_format(self):
        for i, fmt in enumerate(ALL_FORMATS):
            with self.subTest(fmt=fmt):
                start = H06 + i * 24 * HOUR
                self.write_hour(start, [event(start + s) for s in range(3)], fmt=fmt)
                key = "job%d" % i
                self.submit(start, start + HOUR, key=key)
                self.agent_run()
                t = self.task(key)
                self.assertEqual((t["status"], t["events_staged"]), ("done", 3), t.get("message"))

    @unittest.skipUnless(HAVE_ZSTD, "zstd not installed")
    def test_corrupt_zst_fails_task(self):
        self.write_hour(H06, [], fmt="zst", body=b"not zstd")
        self.submit(H06, H06 + HOUR)
        self.agent_run()
        t = self.task()
        self.assertEqual(t["status"], "failed")
        self.assertTrue(t["message"].startswith("zstd:"), t["message"])

    @unittest.skipUnless(HAVE_ZSTD, "zstd not installed")
    def test_open_stops_early_without_zombie(self):
        import subprocess
        from unittest import mock
        name = self.write_hour(H06, [event(H06 + i % 3000) for i in range(10000)], fmt="zst")
        path = os.path.join(self.dumps, "year=2026", "month=11", "day=19", "sourcetype=splunkd", name)
        procs = []
        real = subprocess.Popen

        def record(*a, **k):
            procs.append(real(*a, **k))
            return procs[-1]
        with mock.patch.object(ra.subprocess, "Popen", side_effect=record):
            with self.backend.open(path) as f:
                lines = [next(iter(f)) for _ in range(5)]
        self.assertEqual(len(lines), 5)
        self.assertEqual(len(procs), 1)
        self.assertIsNotNone(procs[0].returncode)

    @unittest.skipUnless(HAVE_ZSTD, "zstd not installed")
    def test_cut_off_zst_stages_nothing(self):
        body = compress("".join(json.dumps(event(H06 + i % 3000)) + "\n" for i in range(20000)).encode(), "zst")
        self.write_hour(H06, [], fmt="zst", body=body[:len(body) // 2])
        self.submit(H06, H06 + HOUR)
        self.agent_run()
        t = self.task()
        self.assertEqual(t["status"], "failed")
        self.assertTrue(t["message"].startswith("zstd:"), t["message"])
        d = os.path.join(self.cfg.get("agent", "staging_dir"), "job1")
        self.assertEqual(os.listdir(d) if os.path.isdir(d) else [], [])

    @unittest.skipUnless(HAVE_ZSTD, "zstd not installed")
    def test_decompressor_does_not_inherit_splunk_libraries(self):
        import subprocess
        from unittest import mock
        name = self.write_hour(H06, [event(H06)], fmt="zst")
        path = os.path.join(self.dumps, "year=2026", "month=11", "day=19", "sourcetype=splunkd", name)
        seen = []
        real = subprocess.Popen

        def record(*a, **k):
            seen.append(k.get("env"))
            return real(*a, **k)
        with mock.patch.dict(os.environ, {"LD_LIBRARY_PATH": "/opt/splunk/lib", "PATH": os.environ["PATH"]}), \
                mock.patch.object(ra.subprocess, "Popen", side_effect=record):
            with self.backend.open(path) as f:
                self.assertEqual(len(list(f)), 1)
        self.assertIsNotNone(seen[0])
        self.assertNotIn("LD_LIBRARY_PATH", seen[0])
        self.assertEqual(seen[0]["PATH"], os.environ["PATH"])

    def test_missing_tool_raises(self):
        name = self.write_hour(H06, [], fmt="zst", body=b"x")
        path = os.path.join(self.dumps, "year=2026", "month=11", "day=19", "sourcetype=splunkd", name)
        backend = ra.FilesystemBackend(self.dumps, tools={"zstd": None, "lz4": None})
        with self.assertRaises(ra.MissingTool) as cm:
            with backend.open(path):
                pass
        self.assertEqual(str(cm.exception), ra.missing_tool_message("zstd"))
        self.assertEqual(ra.missing_tool_message("zstd"),
                         "zstd is not installed on this forwarder; its .zst files cannot be sampled or "
                         "promoted. Install zstd or set zstd_command.")

    def test_resolve_tools_from_settings(self):
        self.cfg.cp.read_dict({"agent": {"zstd_command": "/nonexistent/zstd", "lz4_command": "sh"}})
        tools = ra.resolve_tools(self.cfg)
        self.assertIsNone(tools["zstd"])
        self.assertTrue(os.path.isabs(tools["lz4"]))


class MissingToolTest(Base):
    def setUp(self):
        super().setUp()
        self.backend = ra.FilesystemBackend(self.dumps, tools={"zstd": None, "lz4": "/x/lz4"})

    def run_once(self, now=1000):
        return ra.run_once(self.cfg, self.kv, self.backend, AGENT, {}, self.sink, now=now)

    def test_heartbeat_reports_missing_zstd(self):
        self.write_hour(H06, [], fmt="zst", body=b"x")
        self.write_hour(H06 + HOUR, [event(H06 + HOUR + 1)])
        self.run_once()
        self.assertEqual(self.kv.get(ra.AGENTS, GUID)["decompress_missing"], ["zstd"])

    def test_no_missing_when_format_absent(self):
        self.write_hour(H06, [event(H06 + 1)])
        self.run_once()
        self.assertEqual(self.kv.get(ra.AGENTS, GUID)["decompress_missing"], [])

    def test_missing_counts_cached_days(self):
        self.write_hour(H06, [], fmt="zst", body=b"x")  # 2026-11-19
        cache = ra.publish_catalog(self.kv, self.backend, AGENT, 0, None, 2, 86400, now=H06 + 10)[3]
        later = H06 + 10 * 86400  # that day is now only in the cache
        totals = ra.publish_catalog(self.kv, self.backend, AGENT, 0, cache, 2, 10 ** 9, now=later)[1]
        self.assertEqual(totals["decompress_missing"], ["zstd"])

    def test_task_fails_before_reading_with_missing_tool(self):
        self.write_hour(H06, [event(H06 + 1)])
        self.write_hour(H06 + HOUR, [], fmt="zst", body=b"x")
        self.submit(H06, H06 + 2 * HOUR)
        self.agent_run()
        t = self.task()
        self.assertEqual(t["status"], "failed")
        self.assertEqual(t["message"], ra.missing_tool_message("zstd"))
        self.assertEqual(t.get("files_done", 0), 0)
        d = os.path.join(self.cfg.get("agent", "staging_dir"), "job1")
        self.assertEqual(os.listdir(d) if os.path.isdir(d) else [], [])

    def test_sampling_skips_missing_tool_files(self):
        self.write_hour(H06, [event(H06 + 1)])
        self.write_hour(H06 + HOUR, [], fmt="zst", body=b"x")
        self.write_hour(H06 + 2 * HOUR, [], fmt="zst", body=b"x")
        newest = ra.build_catalog(self.backend, AGENT, newest_per_sourcetype=3)[3]
        with self.assertLogs(ra.log, "WARNING") as logs:
            ra.publish_fields(self.kv, self.cfg, self.backend, AGENT, newest, {}, 100)
        self.assertEqual(self.kv.get(ra.FIELDS, "%s|splunkd" % GUID)["files_sampled"], 1)
        skipped = [l for l in logs.output if "action=sample_skipped" in l]
        self.assertEqual(len(skipped), 1)
        self.assertIn("tool=zstd", skipped[0])

    @unittest.skipUnless(HAVE_ZSTD, "zstd not installed")
    def test_sample_truncated_zst_no_zombie(self):
        import subprocess
        from unittest import mock
        body = compress("".join(json.dumps(event(H06 + i % 3000)) + "\n" for i in range(10000)).encode(), "zst")
        self.write_hour(H06, [], fmt="zst", body=body[:len(body) // 2])
        backend = ra.FilesystemBackend(self.dumps)
        newest = ra.build_catalog(backend, AGENT, newest_per_sourcetype=1)[3]
        procs = []
        real = subprocess.Popen

        def record(*a, **k):
            procs.append(real(*a, **k))
            return procs[-1]
        with mock.patch.object(ra.subprocess, "Popen", side_effect=record):
            summary = ra.sample_sourcetype(backend, newest["splunkd"], 200, 10)
        self.assertEqual(summary["events_sampled"], 200)
        self.assertIsNotNone(procs[0].returncode)

    @unittest.skipUnless(HAVE_ZSTD, "zstd not installed")
    def test_sample_cut_off_zst_shorter_than_limit(self):
        body = compress("".join(json.dumps(event(H06 + i % 3000)) + "\n" for i in range(20000)).encode(), "zst")
        self.write_hour(H06, [], fmt="zst", body=body[:len(body) // 2])
        backend = ra.FilesystemBackend(self.dumps)
        newest = ra.build_catalog(backend, AGENT, newest_per_sourcetype=1)[3]
        with self.assertNoLogs(ra.log, "WARNING") if hasattr(self, "assertNoLogs") else contextlib.nullcontext():
            summary = ra.sample_sourcetype(backend, newest["splunkd"], 100000, 10)
        self.assertGreater(summary["events_sampled"], 0)
        self.assertEqual(summary["files_sampled"], 1)

    def test_old_catalog_cache_relists(self):
        self.write_hour(H06, [], fmt="zst", body=b"x")
        cache = ra.publish_catalog(self.kv, self.backend, AGENT, 0, None, 2, 86400, now=H06 + 10)[3]
        cache["version"] = 1
        with self.assertLogs(ra.log, "INFO") as logs:
            totals = ra.publish_catalog(self.kv, self.backend, AGENT, 0, cache, 2, 10 ** 9, now=H06 + 20)[1]
        self.assertTrue(any("scan=full" in l for l in logs.output))
        self.assertEqual(totals["decompress_missing"], ["zstd"])


class TestRunJob(Base):
    def test_filters_by_event_time_and_tags(self):
        evs = [event(H06 + m * 60) for m in range(60)]
        self.write_hour(H06, evs)
        self.write_hour(H06 + HOUR, [event(H06 + HOUR + 5)])
        self.submit(H06 + 10 * 60, H06 + 20 * 60)
        self.agent_run()

        t = self.task()
        self.assertEqual(t["status"], "done", t.get("message"))
        self.assertEqual((t["events_staged"], t["agent_host"]), (10, "hf1"))
        out = self.staged_events()
        self.assertEqual([e["time"] for e in out], [H06 + m * 60 for m in range(10, 20)])
        for e in out:
            self.assertEqual(e["fields"], {"node_guid": "abc", "promote_job": "job1", "edge_forwarder": GUID})
            self.assertEqual(e["index"], "_internal")
            self.assertEqual(e["sourcetype"], "splunkd")
        self.assertEqual(os.listdir(self.cfg.get("agent", "work_dir")), [])
        # The agent never writes the job record.
        self.assertEqual(self.kv.get(ra.JOBS, "job1")["status"], "pending")

    def test_stamps_writer_guid(self):
        # A file written by GUID2 and read by this agent (GUID), as on a shared store
        self.write_hour(H06, [event(H06 + 5)], guid=GUID2)
        self.submit(H06, H06 + HOUR)
        self.agent_run(served={GUID2: ["splunkd"]})
        out = self.staged_events()
        self.assertEqual(out[0]["fields"], {"node_guid": "abc", "promote_job": "job1", "edge_forwarder": GUID2})

    def test_unknown_writer_not_stamped(self):
        name = self.write_hour(H06, [event(H06 + 5)])
        d = os.path.join(self.dumps, "year=2026", "month=11", "day=19", "sourcetype=splunkd")
        os.rename(os.path.join(d, name), os.path.join(d, name.replace("_" + GUID, "")))
        self.submit(H06, H06 + HOUR)
        self.agent_run(served={ra.UNKNOWN_GUID: ["splunkd"]})
        self.assertNotIn("edge_forwarder", self.staged_events()[0]["fields"])
        self.assertEqual(self.task()["status"], "done", self.task().get("message"))
        self.assertIn("1 event(s) without edge_forwarder", self.task()["message"])

    def test_no_stamp_without_tag_events(self):
        self.cfg.cp.set("agent", "tag_events", "false")
        self.write_hour(H06, [event(H06 + 5)])
        self.submit(H06, H06 + HOUR)
        self.agent_run()
        fields = self.staged_events()[0].get("fields") or {}
        self.assertNotIn("edge_forwarder", fields)
        self.assertNotIn("promote_job", fields)
        self.assertNotIn("without edge_forwarder", self.task()["message"])

    def test_runs_each_job_once(self):
        self.write_hour(H06, [event(H06 + 5)])
        self.submit(H06, H06 + HOUR)
        self.agent_run()
        os.remove(os.path.join(self.cfg.get("agent", "staging_dir"), "job1",
                               os.listdir(os.path.join(self.cfg.get("agent", "staging_dir"), "job1"))[0]))
        self.agent_run()
        self.assertEqual(self.staged_events(), [])

    def test_adds_fields_when_missing_and_reads_gzip(self):
        self.write_hour(H06, [event(H06 + 5, fields=False)], gz=True)
        self.submit(H06, H06 + HOUR)
        self.agent_run()
        out = self.staged_events()
        self.assertEqual(out[0]["fields"], {"promote_job": "job1", "edge_forwarder": GUID})
        self.assertTrue(all(n.endswith(".stash_hec") for n in
                            os.listdir(os.path.join(self.cfg.get("agent", "staging_dir"), "job1"))))

    def test_skips_events_from_earlier_promotions(self):
        promoted = event(H06 + 2)
        promoted["fields"]["promote_job"] = "older"
        self.write_hour(H06, [event(H06 + 1), promoted])
        self.submit(H06, H06 + HOUR)
        self.agent_run()
        t = self.task()
        self.assertEqual((t["events_staged"], t["events_skipped"]), (1, 1))


    def test_index_filter_and_bad_lines(self):
        name = self.write_hour(H06, [event(H06 + 1, index="main"), event(H06 + 2, index="_internal")])
        path = os.path.join(self.dumps, "year=2026", "month=11", "day=19", "sourcetype=splunkd", name)
        with open(path, "a") as f:
            f.write("not json\n{\"event\":\"no time\"}\n")
        self.submit(H06, H06 + HOUR, idx="_int*")
        self.agent_run()
        t = self.task()
        self.assertEqual((t["events_staged"], t["events_skipped"], t["events_bad"]), (1, 1, 2))

    def test_destination_index(self):
        self.write_hour(H06, [event(H06 + 1, index="main"), event(H06 + 2, index="_internal")])
        self.submit(H06, H06 + HOUR, idx="_int*", target="promotion_test")
        self.agent_run()
        out = self.staged_events()
        self.assertEqual([(e["time"], e["index"]) for e in out], [(H06 + 2, "promotion_test")])
        self.assertEqual(out[0]["fields"]["promote_job"], "job1")

    def test_destination_index_without_tagging(self):
        self.write_hour(H06, [event(H06 + 1)])
        self.cfg.cp.set("agent", "tag_events", "false")
        self.submit(H06, H06 + HOUR, target="promotion_test")
        self.agent_run()
        out = self.staged_events()
        self.assertEqual(out[0]["index"], "promotion_test")
        self.assertNotIn("promote_job", out[0]["fields"])

    def test_original_index_when_no_destination(self):
        for target in ("", "*"):
            key = "job_%s" % ("empty" if not target else "star")
            self.write_hour(H06, [event(H06 + 1)])
            self.submit(H06, H06 + HOUR, key=key, target=target)
            self.agent_run()
            self.assertEqual(self.staged_events(key)[0]["index"], "_internal")

    def test_invalid_destination_index_fails(self):
        self.write_hour(H06, [event(H06 + 1)])
        self.submit(H06, H06 + HOUR, target="Bad Index")
        self.agent_run()
        t = self.task()
        self.assertEqual(t["status"], "failed")
        self.assertIn("destination index", t["message"])

    def test_no_files_in_range(self):
        self.write_hour(H06, [event(H06 + 1)])
        self.submit(H06 + 10 * HOUR, H06 + 11 * HOUR)
        self.agent_run()
        t = self.task()
        self.assertEqual((t["status"], t["events_staged"]), ("done", 0))
        self.assertIn("no files", t["message"])

    def test_not_targeted_creates_no_task(self):
        self.write_hour(H06, [event(H06 + 1)])
        self.submit(H06, H06 + HOUR, st="other")
        self.submit(H06, H06 + HOUR, key="job2", fwd=GUID2)
        self.agent_run()
        self.assertEqual(self.kv.query(ra.TASKS), [])

    def test_invalid_jobs_fail(self):
        self.write_hour(H06, [event(H06 + 1)])
        self.submit(H06 + HOUR, H06, key="bad_range")
        self.agent_run()
        self.assertEqual(self.task("bad_range")["status"], "failed")
        self.assertIn("time range", self.task("bad_range")["message"])

    def test_size_limit(self):
        self.write_hour(H06, [event(H06 + 1)])
        self.cfg.cp.set("agent", "max_bytes_per_job", "10")
        self.submit(H06, H06 + HOUR)
        self.agent_run()
        t = self.task()
        self.assertEqual(t["status"], "failed")
        self.assertIn("max_bytes_per_job", t["message"])

    def test_cancel_while_running(self):
        for h in range(3):
            self.write_hour(H06 + h * HOUR, [event(H06 + h * HOUR + 1)])
        self.submit(H06, H06 + 3 * HOUR)
        real_put = self.kv.put
        fired = []

        def put(coll, key, rec):
            real_put(coll, key, rec)
            if coll == ra.TASKS and rec.get("files_done") == 1 and not fired:
                fired.append(1)
                self.kv.data[ra.JOBS]["job1"]["status"] = "cancel_requested"
        self.kv.put = put
        ra.Task.__init__.__defaults__ = (0,)  # save progress after every file
        try:
            self.agent_run()
        finally:
            ra.Task.__init__.__defaults__ = (5,)
        self.assertEqual(self.task()["status"], "cancelled")
        self.assertEqual(len(self.staged_events()), 1)

    def test_disk_guard_while_writing(self):
        frees = iter([100, 5])
        w = ra.GuardedWriter(open(os.devnull, "wb"), lambda: next(frees), min_free=10, check_every=4)
        w.write(b"abcd")  # check: 100 free
        with self.assertRaises(ra.JobError):
            w.write(b"abcd")  # check: 5 free < 10

    def test_low_disk_fails_task_and_cleans_work_dir(self):
        self.write_hour(H06, [event(H06 + 1)])
        self.cfg.cp.set("agent", "min_free_bytes", str(10 ** 18))
        self.submit(H06, H06 + HOUR)
        self.agent_run()
        t = self.task()
        self.assertEqual(t["status"], "failed")
        self.assertIn("free disk space", t["message"])
        self.assertFalse(os.path.exists(os.path.join(self.cfg.get("agent", "work_dir"), "job1")))


class TestSelect(Base):
    def submit_select(self, entries, key="job1"):
        job = {"job_id": key, "sourcetype": "splunkd", "index_filter": "*",
               "forwarders": " ".join(sorted({e["forwarder"] for e in entries})),
               "earliest": min(e["earliest"] for e in entries), "latest": max(e["latest"] for e in entries),
               "select": json.dumps(entries), "status": "pending", "submitted_at": 1}
        self.kv.put(ra.JOBS, key, job)

    def sel(self, lo, hi, guid=GUID, index="_internal"):
        return {"forwarder": guid, "index": index, "earliest": lo, "latest": hi}

    def test_select_keeps_only_matching_slices(self):
        self.write_hour(H06, [event(H06 + 60 * m) for m in range(60)])
        self.submit_select([self.sel(H06 + 600, H06 + 1200), self.sel(H06 + 1800, H06 + 2400)])
        self.agent_run()
        self.assertEqual([e["time"] for e in self.staged_events()],
                         [H06 + 60 * m for m in list(range(10, 20)) + list(range(30, 40))])

    def test_select_other_index_dropped(self):
        self.write_hour(H06, [event(H06 + 5, index="main"), event(H06 + 6)])
        self.submit_select([self.sel(H06, H06 + HOUR)])
        self.agent_run()
        self.assertEqual([e["index"] for e in self.staged_events()], ["_internal"])

    def test_select_skips_writers_without_entries(self):
        self.write_hour(H06, [event(H06 + 5)], guid=GUID)
        self.write_hour(H06, [event(H06 + 7)], guid=GUID2)
        self.submit_select([self.sel(H06, H06 + HOUR, guid=GUID2)])
        self.agent_run(served={GUID: ["splunkd"], GUID2: ["splunkd"]})
        out = self.staged_events()
        self.assertEqual([(e["time"], e["fields"]["edge_forwarder"]) for e in out], [(H06 + 7, GUID2)])
        self.assertEqual(self.task()["files_total"], 1)

    def test_select_ignores_missing_tool_for_unselected_writer(self):
        self.backend = ra.FilesystemBackend(self.dumps, tools={"zstd": None, "lz4": None})
        self.write_hour(H06, [], guid=GUID, fmt="zst", body=b"x")
        self.write_hour(H06, [event(H06 + 7)], guid=GUID2)
        self.submit_select([self.sel(H06, H06 + HOUR, guid=GUID2)])
        job = self.kv.get(ra.JOBS, "job1")
        del job["forwarders"]  # a job written by hand: only select names the forwarders
        self.kv.put(ra.JOBS, "job1", job)
        self.agent_run(served={GUID: ["splunkd"], GUID2: ["splunkd"]})
        t = self.task()
        self.assertEqual((t["status"], t["events_staged"]), ("done", 1), t.get("message"))

    def test_select_fails_early_when_selected_writer_needs_missing_tool(self):
        self.backend = ra.FilesystemBackend(self.dumps, tools={"zstd": None, "lz4": None})
        self.write_hour(H06, [], guid=GUID, fmt="zst", body=b"x")
        self.submit_select([self.sel(H06, H06 + HOUR, guid=GUID)])
        self.agent_run()
        self.assertEqual(self.task()["message"], ra.missing_tool_message("zstd"))

    def test_select_boundaries(self):
        self.write_hour(H06, [event(H06 + t) for t in (100, 200, 300, 400)])
        self.submit_select([self.sel(H06 + 100, H06 + 200), self.sel(H06 + 300, H06 + 400)])
        self.agent_run()
        self.assertEqual([e["time"] for e in self.staged_events()], [H06 + 100, H06 + 300])

    def test_select_overlapping_ranges_keep_event_once(self):
        self.write_hour(H06, [event(H06 + 60 * m) for m in range(60)])
        self.submit_select([self.sel(H06, H06 + 1800), self.sel(H06 + 900, H06 + 2400),
                            self.sel(H06 + 3000, H06 + HOUR)])
        self.agent_run()
        self.assertEqual([e["time"] for e in self.staged_events()],
                         [H06 + 60 * m for m in list(range(40)) + list(range(50, 60))])

    def test_select_lower_case_guid(self):
        self.write_hour(H06, [event(H06 + 5)])
        self.submit_select([self.sel(H06, H06 + HOUR, guid=GUID.lower())])
        self.agent_run()
        self.assertEqual(len(self.staged_events()), 1)

    def test_bad_select_fails_task(self):
        self.write_hour(H06, [event(H06 + 5)])
        self.submit(H06, H06 + HOUR)
        job = self.kv.get(ra.JOBS, "job1")
        job["select"] = "not json"
        self.kv.put(ra.JOBS, "job1", job)
        self.agent_run()
        self.assertEqual(self.task()["status"], "failed")
        self.assertIn("invalid select", self.task()["message"])

    def test_parse_select(self):
        self.assertIsNone(ra.parse_select(None))
        self.assertIsNone(ra.parse_select(""))
        self.assertEqual(ra.parse_select(json.dumps([self.sel(1, 2, guid=GUID.lower()), self.sel(3, 4, index="main")])),
                         {GUID: {"_internal": [(1.0, 2.0)], "main": [(3.0, 4.0)]}})
        for bad in ("not json", "{}", '[{"forwarder": "x"}]',
                    json.dumps([self.sel(5, 5)]), json.dumps([self.sel("a", 5)])):
            with self.assertRaises(ra.JobError):
                ra.parse_select(bad)


class TestBackPressure(Base):
    """Staged *.stash_hec files are read by Splunk; here a fake clock and a fake 'input'
    that drains the staging dir stand in for it."""

    def setUp(self):
        super().setUp()
        for h in range(3):
            self.write_hour(H06 + h * HOUR, [event(H06 + h * HOUR + 1)])
        self.cfg.cp.set("agent", "max_staged_bytes", "1")  # one staged file is already too much
        self.cfg.cp.set("agent", "staging_stall_seconds", "60")
        self.clock = [0.0]
        self.sleeps = 0
        self.on_sleep = lambda: None
        self._orig = (ra._sleep, ra._now)
        ra._now = lambda: self.clock[0]

        def sleep(sec):
            self.sleeps += 1
            self.clock[0] += sec
            self.on_sleep()
        ra._sleep = sleep

    def tearDown(self):
        ra._sleep, ra._now = self._orig
        super().tearDown()

    def drain(self):
        """What the stash_hec batch input does: index and delete staged files."""
        root = self.cfg.get("agent", "staging_dir")
        for dirpath, _, names in os.walk(root):
            for n in names:
                if n.endswith(ra.STAGED_SUFFIX):
                    os.remove(os.path.join(dirpath, n))

    def test_waits_for_input_to_read_staged_files(self):
        self.on_sleep = self.drain
        self.submit(H06, H06 + 3 * HOUR)
        self.agent_run()
        t = self.task()
        self.assertEqual(t["status"], "done")
        self.assertEqual(t["events_staged"], 3)
        self.assertEqual(self.sleeps, 2)  # waited before the 2nd and 3rd file

    def test_counts_files_left_by_other_jobs(self):
        other = os.path.join(self.cfg.get("agent", "staging_dir"), "older_job")
        os.makedirs(other)
        with open(os.path.join(other, "x.stash_hec"), "wb") as f:
            f.write(b"{}\n")
        self.on_sleep = self.drain
        self.submit(H06, H06 + 3 * HOUR)
        self.agent_run()
        self.assertEqual(self.task()["status"], "done")
        self.assertEqual(self.sleeps, 3)

    def test_fails_when_input_never_reads(self):
        self.submit(H06, H06 + 3 * HOUR)
        self.agent_run()
        t = self.task()
        self.assertEqual(t["status"], "failed")
        self.assertIn("stash_hec", t["message"])
        self.assertEqual(t["files_done"], 1)

    def test_slow_progress_is_not_a_stall(self):
        # Staged bytes keep shrinking, a little at a time, for longer than the stall limit.
        staged = os.path.join(self.cfg.get("agent", "staging_dir"), "older_job")
        os.makedirs(staged)
        for i in range(30):
            with open(os.path.join(staged, "f%02d.stash_hec" % i), "wb") as f:
                f.write(b"x" * 10)
        self.cfg.cp.set("agent", "max_staged_bytes", "0")

        def drain_one():
            names = sorted(os.listdir(staged))
            if names:
                os.remove(os.path.join(staged, names[0]))
            else:
                self.drain()
        self.on_sleep = drain_one
        self.submit(H06, H06 + HOUR)
        self.agent_run()
        self.assertEqual(self.task()["status"], "done")
        self.assertGreater(self.clock[0], 60)

    def test_cancel_while_waiting(self):
        def cancel():
            self.kv.data[ra.JOBS]["job1"]["status"] = "cancel_requested"
        self.on_sleep = cancel
        self.submit(H06, H06 + 3 * HOUR)
        self.agent_run()
        t = self.task()
        self.assertEqual(t["status"], "cancelled")
        self.assertEqual(t["files_done"], 1)

    def test_recover_stale(self):
        self.kv.put(ra.TASKS, "j|" + GUID, {"agent": GUID, "status": "running"})
        self.kv.put(ra.TASKS, "j|" + GUID2, {"agent": GUID2, "status": "running"})
        ra.recover_stale(self.kv, AGENT)
        self.assertEqual(self.kv.get(ra.TASKS, "j|" + GUID)["status"], "failed")
        self.assertEqual(self.kv.get(ra.TASKS, "j|" + GUID2)["status"], "running")


class TestManyAgents(Base):
    """Two agents (HF1 and HF2), each with its own local dumps, sharing one job."""

    def test_each_agent_promotes_its_own_files(self):
        self.write_hour(H06, [event(H06 + 1)], guid=GUID)
        other = ra.FilesystemBackend(os.path.join(self.tmp.name, "dumps2"))
        self.dumps, keep = other.root, self.dumps
        self.write_hour(H06, [event(H06 + 2), event(H06 + 3)], guid=GUID2)
        self.dumps = keep
        agent2 = {"guid": GUID2, "hostname": "hf2"}

        self.submit(H06, H06 + HOUR, fwd="*")
        self.agent_run()
        ra.process_jobs(self.cfg, other, self.kv, agent2, ra.build_catalog(other, agent2)[2], self.sink)
        self.assertEqual(self.task()["events_staged"], 1)
        self.assertEqual(self.task(agent=agent2)["events_staged"], 2)

    def test_catalogs_do_not_overwrite_each_other(self):
        self.write_hour(H06, [event(H06 + 1)], guid=GUID)
        other = ra.FilesystemBackend(os.path.join(self.tmp.name, "dumps2"))
        self.dumps, keep = other.root, self.dumps
        self.write_hour(H06, [event(H06 + 1)], guid=GUID2)
        self.dumps = keep
        ra.publish_catalog(self.kv, self.backend, AGENT)
        ra.publish_catalog(self.kv, other, {"guid": GUID2, "hostname": "hf2"})
        self.assertEqual(sorted(self.kv.data[ra.SOURCES]), sorted(["%s|%s" % (GUID, GUID), "%s|%s" % (GUID2, GUID2)]))
        self.assertEqual(len(self.kv.data[ra.CATALOG]), 2)


class TestCatalog(Base):
    def test_catalog_rows(self):
        self.write_hour(H06, [event(H06 + 1)])
        self.write_hour(H06 + HOUR, [event(H06 + HOUR + 1)])
        self.write_hour(H06, [event(H06 + 1)], guid=GUID2)
        self.write_hour(H06, [event(H06 + 1, st="other")], st="other")
        parts, sources, served, _ = ra.build_catalog(self.backend, AGENT, now=5)
        rows = {r["_key"]: r for r in parts}
        r = rows["%s|splunkd|2026-11-19" % GUID]
        self.assertEqual((r["files"], r["earliest"], r["latest"], r["forwarders"], r["agent"]),
                         (3, H06, H06 + 2 * HOUR, 2, GUID))
        src = {s["guid"]: s for s in sources}
        self.assertEqual(src[GUID]["sourcetypes"], ["other", "splunkd"])
        self.assertEqual((src[GUID]["files"], src[GUID]["days"], src[GUID]["agent_host"]), (3, 1, "hf1"))
        self.assertEqual(served, {GUID: ["other", "splunkd"], GUID2: ["splunkd"]})

    def test_publish_removes_only_own_stale_rows(self):
        self.kv.put(ra.CATALOG, "%s|gone|2020-01-01" % GUID, {"agent": GUID, "updated_at": 1})
        self.kv.put(ra.CATALOG, "%s|x|2020-01-01" % GUID2, {"agent": GUID2, "updated_at": 1})
        self.kv.put(ra.SOURCES, "%s|gone" % GUID, {"agent": GUID, "guid": "gone", "updated_at": 1})
        self.write_hour(H06, [event(H06 + 1)])
        ra.publish_catalog(self.kv, self.backend, AGENT)
        self.assertEqual(sorted(self.kv.data[ra.CATALOG]),
                         sorted(["%s|splunkd|2026-11-19" % GUID, "%s|x|2020-01-01" % GUID2]))
        self.assertEqual(list(self.kv.data[ra.SOURCES]), ["%s|%s" % (GUID, GUID)])

    def test_run_once_registers_agent(self):
        self.write_hour(H06, [event(H06 + 1)])
        state = ra.run_once(self.cfg, self.kv, self.backend, AGENT, {}, self.sink, now=1000)
        a = self.kv.get(ra.AGENTS, GUID)
        self.assertEqual((a["hostname"], a["forwarders"]), ("hf1", 1))
        self.assertEqual(state["served"], {GUID: ["splunkd"]})

    def test_heartbeat_reports_size_limit(self):
        self.cfg.cp.set("agent", "max_bytes_per_job", "1234")
        ra.heartbeat(self.kv, self.cfg, AGENT)
        self.assertEqual(self.kv.get(ra.AGENTS, GUID)["max_bytes_per_job"], 1234)


class RecordingKV(FakeKV):
    """FakeKV that counts catalog writes and deletes."""

    def __init__(self):
        super().__init__()
        self.saved, self.deleted_keys = [], []

    def batch_save(self, coll, recs):
        if coll == ra.CATALOG:
            self.saved += [r["_key"] for r in recs]
        super().batch_save(coll, recs)

    def delete_key(self, coll, key):
        self.deleted_keys.append(key)
        super().delete_key(coll, key)


class CountingBackend(ra.FilesystemBackend):
    def __init__(self, root):
        super().__init__(root)
        self.walks = []

    def walk(self, days=None):
        self.walks.append(None if days is None else sorted(d.isoformat() for d in days))
        return super().walk(days)


class TestIncrementalCatalog(Base):
    # H06 is 2026-11-19 06:00 UTC; "now" is the next day, so 11-19 and 11-20 are recent.
    NOW = H06 + 24 * HOUR
    OLD = H06 - 5 * 24 * HOUR  # 2026-11-14

    def setUp(self):
        super().setUp()
        self.kv = RecordingKV()
        self.backend = CountingBackend(self.dumps)

    def publish(self, cache, now=None, recent=2, full_every=86400):
        out = ra.publish_catalog(self.kv, self.backend, AGENT, 2, cache, recent, full_every,
                                 now or self.NOW)
        self.kv.saved = []
        return out

    def keys(self):
        return sorted(k.split("|", 1)[1] for k in self.kv.data[ra.CATALOG])

    def test_first_publish_is_a_full_scan(self):
        self.write_hour(self.OLD, [event(self.OLD + 1)])
        _, totals, _, cache = ra.publish_catalog(self.kv, self.backend, AGENT, 2, None, 2, 86400, self.NOW)
        self.assertEqual(self.backend.walks, [None])
        self.assertEqual(self.kv.saved, ["%s|splunkd|2026-11-14" % GUID])
        self.assertEqual((cache["full_at"], totals["files"]), (self.NOW, 1))

    def test_later_publish_lists_only_recent_days_and_writes_only_changes(self):
        self.write_hour(self.OLD, [event(self.OLD + 1)])
        self.write_hour(H06, [event(H06 + 1)])
        cache = self.publish(None)[3]
        self.write_hour(H06 + HOUR, [event(H06 + HOUR + 1)])
        served, totals, newest, cache = ra.publish_catalog(
            self.kv, self.backend, AGENT, 2, cache, 2, 86400, self.NOW + 900)
        self.assertEqual(self.backend.walks[-1], ["2026-11-19", "2026-11-20"])
        self.assertEqual(self.kv.saved, ["%s|splunkd|2026-11-19" % GUID])
        self.assertEqual(self.keys(), ["splunkd|2026-11-14", "splunkd|2026-11-19"])
        self.assertEqual(self.kv.get(ra.CATALOG, "%s|splunkd|2026-11-19" % GUID)["files"], 2)
        # Old days still count towards the forwarder totals and sampling.
        self.assertEqual((totals["files"], served), (3, {GUID: ["splunkd"]}))
        self.assertEqual(len(newest["splunkd"]), 2)
        self.assertEqual(self.kv.get(ra.SOURCES, "%s|%s" % (GUID, GUID))["days"], 2)

    def test_unchanged_store_writes_no_catalog_rows(self):
        self.write_hour(H06, [event(H06 + 1)])
        cache = self.publish(None)[3]
        ra.publish_catalog(self.kv, self.backend, AGENT, 2, cache, 2, 86400, self.NOW + 900)
        self.assertEqual(self.kv.saved, [])

    def test_removed_recent_partition_is_deleted(self):
        name = self.write_hour(H06, [event(H06 + 1)], st="gone")
        self.write_hour(self.OLD, [event(self.OLD + 1)])
        cache = self.publish(None)[3]
        p = os.path.join(self.dumps, "year=2026", "month=11", "day=19", "sourcetype=gone", name)
        os.remove(p)
        _, _, newest, _ = self.publish(cache, now=self.NOW + 900)
        self.assertEqual(self.kv.deleted_keys, ["%s|gone|2026-11-19" % GUID])
        self.assertEqual(self.keys(), ["splunkd|2026-11-14"])
        self.assertNotIn("gone", newest)

    def test_full_scan_when_due_and_repairs_lost_rows(self):
        self.write_hour(self.OLD, [event(self.OLD + 1)])
        cache = self.publish(None)[3]
        self.kv.data[ra.CATALOG].clear()
        self.publish(cache, now=self.NOW + 900)
        self.assertEqual(self.kv.data[ra.CATALOG], {})  # incremental: old day not rewritten
        self.publish(cache, now=self.NOW + 86400)
        self.assertEqual(self.backend.walks[-1], None)
        self.assertEqual(self.keys(), ["splunkd|2026-11-14"])

    def test_full_scan_when_cache_is_from_another_agent_or_disabled(self):
        self.write_hour(H06, [event(H06 + 1)])
        cache = self.publish(None)[3]
        self.publish(dict(cache, agent=GUID2), now=self.NOW + 900)
        self.publish(cache, now=self.NOW + 900, recent=0)
        self.assertEqual(self.backend.walks, [None, None, None])

    def test_full_scan_when_archive_location_changed(self):
        self.write_hour(self.OLD, [event(self.OLD + 1)])
        cache = self.publish(None)[3]
        moved = os.path.join(self.tmp.name, "dumps2")
        self.dumps = moved
        self.write_hour(self.OLD - 24 * HOUR, [event(self.OLD - 24 * HOUR + 1)], st="other")
        self.backend = CountingBackend(moved)
        self.publish(cache, now=self.NOW + 900)
        self.assertEqual(self.backend.walks, [None])
        self.assertEqual(self.keys(), ["other|2026-11-13"])

    def test_cache_location_is_the_archive(self):
        os.makedirs(self.dumps)  # an empty archive is fine; a missing one is an error
        self.assertEqual(self.publish(None)[3]["location"], "file://" + os.path.realpath(self.dumps))

    def test_run_once_keeps_cache_in_work_dir(self):
        self.write_hour(self.OLD, [event(self.OLD + 1)])
        self.cfg.cp.set("agent", "sample_files", "0")
        state = ra.run_once(self.cfg, self.kv, self.backend, AGENT, {}, self.sink, now=self.NOW)
        path = os.path.join(self.cfg.get("agent", "work_dir"), ".catalog.json")
        self.assertEqual(ra.load_state(path)["full_at"], self.NOW)
        state["catalog_at"] = 0
        ra.run_once(self.cfg, self.kv, self.backend, AGENT, state, self.sink, now=self.NOW + 900)
        self.assertEqual(self.backend.walks, [None, ["2026-11-19", "2026-11-20"]])


def jev(doc, raw=False, **kw):
    """One HEC line whose event is doc: as a JSON string (Ingest Actions), or as is when raw."""
    ev = {"time": H06, "host": "h1", "event": doc if raw else json.dumps(doc)}
    ev.update(kw)
    return json.dumps(ev)


class SchemaTest(unittest.TestCase):
    def sample(self, lines, **limits):
        s = ra.FieldSample(limits or None)
        for line in lines:
            s.add_line(line)
        return s.summary(100)

    def paths(self, summary):
        return {r["path"]: r for r in summary["schema"]}

    def test_schema_paths_and_types(self):
        doc = {"user": {"name": "a", "id": 1}, "tags": ["x"], "ok": True, "v": 1.5, "n": None}
        out = self.sample([jev(doc), jev(doc), jev({"user": {"name": 3}})])
        p = self.paths(out)
        self.assertEqual(p["user.name"]["types"], ["integer", "string"])
        self.assertEqual(p["user.name"]["count"], 3)
        self.assertEqual(p["user"]["types"], ["object"])
        self.assertEqual(p["user.id"]["count"], 2)
        self.assertEqual(p["tags[]"]["types"], ["string"])
        self.assertEqual(p["tags"]["types"], ["array"])
        self.assertEqual(p["ok"]["types"], ["boolean"])
        self.assertEqual(p["v"]["types"], ["number"])
        self.assertEqual(p["n"]["types"], ["null"])
        self.assertEqual((out["json_events"], out["raw_events"], out["schema_truncated"]), (3, 0, False))
        self.assertEqual(out["schema"][0]["count"], 3)  # most common first
        self.assertFalse(p["user.name"]["truncated"])

    def test_presence_counted_once_per_event(self):
        p = self.paths(self.sample([jev({"items": [{"id": 1}, {"id": 2}]})]))
        self.assertEqual(p["items[].id"]["count"], 1)

    def test_raw_text_events(self):
        out = self.sample([jev("plain text", raw=True), jev("{not json", raw=True)])
        self.assertEqual((out["raw_events"], out["json_events"], out["schema"]), (2, 0, []))

    def test_object_event_used_directly(self):
        self.assertIn("a", self.paths(self.sample([jev({"a": 1}, raw=True)])))

    def test_schema_top_level_shapes(self):
        out = self.sample([jev("  [1,2]", raw=True), jev("42", raw=True)])
        self.assertEqual(self.paths(out)["[]"]["types"], ["integer"])
        self.assertEqual((out["json_events"], out["raw_events"]), (1, 1))

    def test_depth_limit(self):
        doc = 1
        for k in "abcdefghi":  # 9 levels
            doc = {k: doc}
        p = self.paths(self.sample([jev(doc)], max_depth=8))
        self.assertIn("i.h.g.f.e.d.c.b", p)
        self.assertTrue(p["i.h.g.f.e.d.c.b"]["truncated"])
        self.assertEqual(p["i.h.g.f.e.d.c.b"]["types"], ["object"])
        self.assertNotIn("i.h.g.f.e.d.c.b.a", p)

    def test_wide_object_not_walked(self):
        p = self.paths(self.sample([jev({"by_ip": {"10.0.0.%d" % i: 1 for i in range(51)}})]))
        self.assertEqual((p["by_ip"]["types"], p["by_ip"]["truncated"]), (["object"], True))
        self.assertEqual(len(p), 1)

    def test_path_count_and_length_limits(self):
        lines = [jev({"k%03d" % i: 1 for i in range(j * 50, j * 50 + 50)}) for j in range(11)]
        out = self.sample(lines)
        self.assertEqual((len(out["schema"]), out["schema_truncated"]), (500, True))
        p = self.paths(self.sample([jev({"x" * 201: 1, "ok": 1})]))
        self.assertEqual(list(p), ["ok"])

    def test_wide_top_level_object_not_walked(self):
        out = self.sample([jev({"user%d@corp.example" % i: 1 for i in range(80)})])
        self.assertEqual(out["schema"], [{"path": "{}", "types": ["object"], "count": 1, "truncated": True}])
        self.assertNotIn("corp.example", json.dumps(out))

    def test_promoted_events_skipped(self):
        out = self.sample([jev({"a": 1}, fields={ra.JOB_FIELD: "j"})])
        self.assertEqual((out["schema"], out["json_events"]), ([], 0))

    def test_no_values_published(self):
        out = self.sample([jev({"password": "secret-value", "n": [12345]})])
        self.assertNotIn("secret-value", json.dumps(out))
        self.assertNotIn("12345", json.dumps(out))

    def test_schema_limits_from_settings(self):
        cfg = ra.Config(app_dir="/nonexistent", overrides={"agent": {"schema_max_keys": "7"}})
        self.assertEqual(ra.schema_limits(cfg),
                         {"max_depth": 8, "max_keys": 7, "max_paths": 500, "max_path_length": 200})


class TestFieldSampling(Base):
    def publish(self, cache=None, now=100):
        newest = ra.build_catalog(self.backend, AGENT, newest_per_sourcetype=2)[3]
        return ra.publish_fields(self.kv, self.cfg, self.backend, AGENT, newest, cache or {}, now)

    def test_newest_files_per_sourcetype(self):
        old = self.write_hour(H06, [event(H06 + 1)])
        mid = self.write_hour(H06 + HOUR, [event(H06 + HOUR + 1)])
        new = self.write_hour(H06 + 2 * HOUR, [event(H06 + 2 * HOUR + 1)])
        newest = ra.build_catalog(self.backend, AGENT, newest_per_sourcetype=2)[3]
        self.assertEqual([n for n, _ in newest["splunkd"]], [new, mid])
        self.assertNotIn(old, [n for n, _ in newest["splunkd"]])
        self.assertEqual(ra.build_catalog(self.backend, AGENT)[3], {})

    def test_publishes_envelope_values_and_field_names_only(self):
        evs = [event(H06 + i, index="main") for i in range(3)] + [event(H06 + 9, index="_internal")]
        evs[0]["fields"]["secret"] = "s3cr3t"
        evs.append({"time": H06, "event": "x", "index": "loop", "fields": {ra.JOB_FIELD: "j0"}})
        self.write_hour(H06, evs, gz=True)
        self.publish()
        row = self.kv.get(ra.FIELDS, "%s|splunkd" % GUID)
        self.assertEqual(row["indexes"], ["main", "_internal"])
        self.assertEqual(row["hosts"], ["h1"])
        self.assertEqual(row["indexed_fields"], ["node_guid", "secret"])
        self.assertEqual((row["events_sampled"], row["files_sampled"], row["agent"]), (4, 1, GUID))
        self.assertNotIn("s3cr3t", json.dumps(row))
        self.assertNotIn("msg at", json.dumps(row))

    def test_line_and_value_limits(self):
        self.cfg.cp.read_dict({"agent": {"sample_lines": "5", "sample_max_values": "2"}})
        self.write_hour(H06, [dict(event(H06 + i), host="h%d" % i) for i in range(10)])
        self.publish()
        row = self.kv.get(ra.FIELDS, "%s|splunkd" % GUID)
        self.assertEqual((row["events_sampled"], len(row["hosts"]), row["hosts_truncated"]), (5, 2, True))

    def test_cut_off_head_is_tolerated(self):
        import gzip
        name = self.write_hour(H06, [event(H06 + i) for i in range(50)])
        p = os.path.join(self.backend.root, "year=2026", "month=11", "day=19", "sourcetype=splunkd")
        with open(os.path.join(p, name), "rb") as f:
            body = gzip.compress(f.read())[:200]
        os.remove(os.path.join(p, name))
        with open(os.path.join(p, name + ".gz"), "wb") as f:
            f.write(body)
        self.publish()
        self.assertEqual(self.kv.get(ra.FIELDS, "%s|splunkd" % GUID)["files_sampled"], 1)

    def test_unchanged_files_are_not_read_again(self):
        from unittest import mock
        self.write_hour(H06, [event(H06 + 1)])
        cache = self.publish(now=100)
        with mock.patch.object(ra, "sample_sourcetype") as sample:
            cache2 = self.publish(cache, now=200)
            sample.assert_not_called()
        self.assertEqual(cache2, cache)
        self.assertEqual(self.kv.get(ra.FIELDS, "%s|splunkd" % GUID)["updated_at"], 200)
        self.write_hour(H06 + HOUR, [event(H06 + HOUR + 1, index="new")])
        self.publish(cache2, now=300)
        self.assertEqual(self.kv.get(ra.FIELDS, "%s|splunkd" % GUID)["indexes"], ["_internal", "new"])

    def test_fields_row_has_schema_string(self):
        self.write_hour(H06, [dict(event(H06 + i), event=json.dumps({"user": {"name": "x"}})) for i in range(3)])
        self.publish()
        row = self.kv.get(ra.FIELDS, "%s|splunkd" % GUID)
        self.assertIsInstance(row["schema"], str)
        schema = json.loads(row["schema"])
        self.assertEqual([r["path"] for r in schema], ["user", "user.name"])
        self.assertEqual((row["json_events"], row["raw_events"], row["schema_truncated"]), (3, 0, False))

    def test_old_field_cache_resampled(self):
        self.write_hour(H06, [event(H06 + 1)])
        cache = self.publish(now=100)
        del cache["splunkd"]["summary"]["schema"]  # written by an agent before 3.0.0
        self.publish(cache, now=200)
        self.assertIn("schema", self.kv.get(ra.FIELDS, "%s|splunkd" % GUID))

    def test_schema_limits_apply_when_publishing(self):
        self.cfg.cp.read_dict({"agent": {"schema_max_paths": "1"}})
        self.write_hour(H06, [dict(event(H06), event=json.dumps({"a": 1, "b": 2}))])
        self.publish()
        row = self.kv.get(ra.FIELDS, "%s|splunkd" % GUID)
        self.assertEqual((len(json.loads(row["schema"])), row["schema_truncated"]), (1, True))

    def test_removes_only_own_stale_rows(self):
        self.kv.put(ra.FIELDS, "%s|gone" % GUID, {"agent": GUID, "updated_at": 1})
        self.kv.put(ra.FIELDS, "%s|x" % GUID2, {"agent": GUID2, "updated_at": 1})
        self.write_hour(H06, [event(H06 + 1)])
        self.publish()
        self.assertEqual(sorted(self.kv.data[ra.FIELDS]), sorted(["%s|splunkd" % GUID, "%s|x" % GUID2]))

    def test_run_once_samples_and_failure_does_not_block_jobs(self):
        from unittest import mock
        self.write_hour(H06, [event(H06 + 1)])
        state = ra.run_once(self.cfg, self.kv, self.backend, AGENT, {}, self.sink, now=1000)
        self.assertIn("splunkd", state["field_samples"])
        with mock.patch.object(ra, "publish_fields", side_effect=RuntimeError("boom")), \
                mock.patch.object(ra, "process_jobs") as jobs:
            state = ra.run_once(self.cfg, self.kv, self.backend, AGENT, {}, self.sink, now=1000)
        jobs.assert_called_once()
        self.assertEqual(state["served"], {GUID: ["splunkd"]})


class TestForwarders(Base):
    def test_parse_writer_guid(self):
        self.assertEqual(ra.parse_writer_guid(
            "events_1795071600_1795068000_0_000000_5a8d3399-fd7b-41cb-b0a9-23cc0bce0ef8.ndjson.gz"), GUID)
        self.assertEqual(ra.parse_writer_guid("events_1_2_x.ndjson"), ra.UNKNOWN_GUID)

    def test_parse_forwarders(self):
        self.assertIsNone(ra.parse_forwarders(None))
        self.assertIsNone(ra.parse_forwarders("*"))
        self.assertIsNone(ra.parse_forwarders(""))
        self.assertEqual(ra.parse_forwarders("%s %s" % (GUID.lower(), GUID2)), {GUID, GUID2})
        self.assertEqual(ra.parse_forwarders([GUID]), {GUID})
        with self.assertRaises(ra.JobError):
            ra.parse_forwarders("not-a-guid")

    def test_shared_store_agent_limits_to_selected_forwarders(self):
        self.write_hour(H06, [event(H06 + 1)], guid=GUID)
        self.write_hour(H06, [event(H06 + 2), event(H06 + 3)], guid=GUID2)
        self.submit(H06, H06 + HOUR, fwd=GUID2)
        self.agent_run()
        t = self.task()
        self.assertEqual((t["status"], t["files_total"], t["events_staged"]), ("done", 1, 2))

    def test_all_forwarders_by_default(self):
        self.write_hour(H06, [event(H06 + 1)], guid=GUID)
        self.write_hour(H06, [event(H06 + 2)], guid=GUID2)
        self.submit(H06, H06 + HOUR, fwd="*")
        self.agent_run()
        self.assertEqual(self.task()["events_staged"], 2)

    def test_invalid_forwarders_fail_task(self):
        self.write_hour(H06, [event(H06 + 1)])
        self.submit(H06, H06 + HOUR, fwd="nope")
        self.agent_run()
        t = self.task()
        self.assertEqual(t["status"], "failed")
        self.assertIn("forwarder", t["message"])



class TestKVStoreClient(unittest.TestCase):
    """The real KV store only updates on POST .../<key>; new records need batch_save."""

    def test_put_upserts_with_batch_save(self):
        kv = ra.KVStore("https://sh:8089", "promotion_control", "Splunk X", verify=False)
        calls = []
        kv._do = lambda method, url, body=None: calls.append((method, url, body))
        kv.put(ra.AGENTS, GUID, {"hostname": "hf1", "_user": "nobody"})
        method, url, body = calls[0]
        self.assertEqual(method, "POST")
        self.assertTrue(url.endswith("/storage/collections/data/promotion_agents/batch_save"), url)
        self.assertEqual(body, [{"hostname": "hf1", "_key": GUID}])

    def test_heartbeat_failure_does_not_block_jobs(self):
        from unittest import mock
        with tempfile.TemporaryDirectory() as d:
            cfg = ra.Config(app_dir="/nonexistent", overrides={"agent": {"fs_root": d}})
            state = {"catalog_at": 10 ** 10, "served": {}}
            with mock.patch.object(ra, "heartbeat", side_effect=RuntimeError("HTTP 404")), \
                    mock.patch.object(ra, "process_jobs") as jobs:
                ra.run_once(cfg, FakeKV(), ra.FilesystemBackend(d), AGENT, state, None, now=10 ** 10)
            jobs.assert_called_once()


class TestControlTarget(unittest.TestCase):
    def cfg(self, sh_uri):
        return ra.Config(app_dir="/nonexistent", overrides={"control": {"sh_uri": sh_uri}})

    def no_token(self, cfg, key):
        raise AssertionError("token must not be read for a local target")

    def test_empty_sh_uri_is_all_in_one(self):
        uri, auth, verify = ra.control_target(self.cfg(""), "SK", self.no_token)
        self.assertEqual((uri, auth, verify), ("https://127.0.0.1:8089", "Splunk SK", False))

    def test_localhost_uses_session_key(self):
        for u in ("https://localhost:8089", "https://127.0.0.1:8089", "https://[::1]:8089"):
            self.assertEqual(ra.control_target(self.cfg(u), "SK", self.no_token)[1], "Splunk SK")

    def test_remote_uses_stored_token(self):
        uri, auth, verify = ra.control_target(
            self.cfg("https://sh1.example.com:8089"), "SK", lambda c, k: "TOK")
        self.assertEqual((uri, auth, verify), ("https://sh1.example.com:8089", "Bearer TOK", True))


class TestStoreGuard(Base):
    """A missing or unmounted archive is an error, never an empty archive: an empty
    listing would delete the forwarder's catalog and end jobs as 'no files'."""

    def write_one(self):
        self.write_hour(H06, [event(H06 + 1)])

    def test_missing_fs_root_is_an_error(self):
        b = ra.FilesystemBackend(os.path.join(self.tmp.name, "nowhere"))
        with self.assertRaises(ra.StoreUnavailable):
            list(b.walk())
        with self.assertRaises(ra.StoreUnavailable):
            b.list_partition(datetime.date(2026, 11, 19), "splunkd")

    def test_unmounted_fs_mount_is_an_error(self):
        self.write_one()
        b = ra.FilesystemBackend(self.dumps, mount=self.dumps)
        with self.assertRaises(ra.StoreUnavailable) as cm:
            list(b.walk())
        self.assertIn("not mounted", str(cm.exception))
        with self.assertRaises(ra.StoreUnavailable):
            b.list_partition(datetime.date(2026, 11, 19), "splunkd")

    def test_mounted_fs_mount_is_read(self):
        from unittest import mock
        self.write_one()
        b = ra.FilesystemBackend(self.dumps, mount=self.tmp.name)
        with mock.patch.object(ra.os.path, "ismount", lambda p: p == self.tmp.name):
            self.assertEqual(len(list(b.walk())), 1)

    def test_fs_root_must_be_inside_fs_mount(self):
        cfg = ra.Config(app_dir="/nonexistent", overrides={"agent": {
            "fs_root": "/data/archive", "fs_mount": "/mnt/edge-archive"}})
        with self.assertRaises(ValueError):
            ra.make_backend(cfg)
        cfg.cp.set("agent", "fs_root", "/mnt/edge-archive/site1")
        b = ra.make_backend(cfg)
        self.assertEqual((b.root, b.mount), ("/mnt/edge-archive/site1", "/mnt/edge-archive"))

    def test_s3_backend_setting_fails_with_instructions(self):
        cfg = ra.Config(app_dir="/nonexistent", overrides={"agent": {"backend": "s3"}})
        with self.assertRaises(ValueError) as cm:
            ra.make_backend(cfg)
        self.assertIn("fs_root", str(cm.exception))
        self.assertIn("mount", str(cm.exception))

    def test_unreadable_directory_is_an_error_not_skipped(self):
        self.write_one()
        month = os.path.join(self.dumps, "year=2026", "month=11")
        os.chmod(month, 0)
        try:
            with self.assertRaises(OSError):
                list(self.backend.walk())
        finally:
            os.chmod(month, 0o755)

    def test_unavailable_store_keeps_the_catalog(self):
        self.write_one()
        self.cfg.cp.set("agent", "sample_files", "0")
        state = ra.run_once(self.cfg, self.kv, self.backend, AGENT, {}, self.sink, now=1000)
        self.assertEqual(len(self.kv.data[ra.CATALOG]), 1)
        gone = ra.FilesystemBackend(self.dumps, mount=self.dumps)  # not a mount point
        os.remove(os.path.join(self.cfg.get("agent", "work_dir"), ".catalog.json"))  # force a full scan
        state["catalog_at"] = 0
        ra.run_once(self.cfg, self.kv, gone, AGENT, state, self.sink, now=10 ** 6)
        self.assertEqual(len(self.kv.data[ra.CATALOG]), 1)

    def test_job_fails_when_store_unavailable(self):
        self.write_one()
        served = ra.build_catalog(self.backend, AGENT)[2]
        self.submit(H06, H06 + HOUR)
        gone = ra.FilesystemBackend(self.dumps, mount=self.dumps)
        ra.process_jobs(self.cfg, gone, self.kv, AGENT, served, self.sink)
        t = self.task()
        self.assertEqual(t["status"], "failed")
        self.assertIn("not mounted", t["message"])


class CountingScandir:
    """Wraps os.scandir: counts directory listings and stat() calls on their entries."""

    def __init__(self):
        self.real = os.scandir
        self.listed, self.stats = [], 0

    def __call__(self, path):
        self.listed.append(os.path.relpath(path, self.root))
        outer = self

        class Entry:
            def __init__(self, e):
                self.e = e
                self.name, self.path = e.name, e.path

            def is_dir(self, **kw):
                return self.e.is_dir(**kw)

            def is_file(self, **kw):
                return self.e.is_file(**kw)

            def stat(self, **kw):
                outer.stats += 1
                return self.e.stat(**kw)

        class It:
            def __init__(self, it):
                self.it = it

            def __enter__(self):
                return self

            def __exit__(self, *a):
                self.it.close()

            def __iter__(self):
                return (Entry(e) for e in self.it)

        return It(self.real(path))


class TestListing(Base):
    """On a network mount (S3 through FUSE) every lookup or stat can be a request, so the
    archive is read with one listing per directory and one stat per data file, and
    never by probing paths that may not exist."""

    def listing(self, fn):
        from unittest import mock
        counter = CountingScandir()
        counter.root = self.dumps

        def no_probe(*a, **kw):
            raise AssertionError("path probe on the archive")
        with mock.patch.object(ra.os, "scandir", counter), \
                mock.patch.object(ra.os.path, "isdir", no_probe), \
                mock.patch.object(ra.os.path, "isfile", no_probe), \
                mock.patch.object(ra.os.path, "exists", no_probe), \
                mock.patch.object(ra.os.path, "getsize", no_probe), \
                mock.patch.object(ra.os, "listdir", no_probe):
            out = fn()
        return out, counter

    def test_full_walk_lists_each_directory_once_and_stats_only_data_files(self):
        self.write_hour(H06, [event(H06 + 1)])
        self.write_hour(H06 + HOUR, [event(H06 + HOUR + 1)], st="other")
        sp = os.path.join(self.dumps, "year=2026", "month=11", "day=19", "sourcetype=splunkd")
        open(os.path.join(sp, "README.txt"), "w").close()
        open(os.path.join(sp, "events_partial.tmp"), "w").close()
        os.makedirs(os.path.join(self.dumps, "lost+found"))
        out, c = self.listing(lambda: list(self.backend.walk()))
        self.assertEqual(sorted(st for st, *_ in out), ["other", "splunkd"])
        self.assertEqual(c.stats, 2)
        self.assertEqual(sorted(c.listed), sorted([
            ".", "year=2026", "year=2026/month=11", "year=2026/month=11/day=19",
            "year=2026/month=11/day=19/sourcetype=splunkd",
            "year=2026/month=11/day=19/sourcetype=other"]))

    def test_partition_listing_reads_only_the_path_to_the_day(self):
        self.write_hour(H06, [event(H06 + 1)])
        self.write_hour(H06 + 24 * HOUR, [event(H06 + 24 * HOUR + 1)])
        out, c = self.listing(lambda: self.backend.list_partition(datetime.date(2026, 11, 19), "splunkd"))
        self.assertEqual(len(out), 1)
        self.assertEqual(c.stats, 1)
        self.assertEqual(c.listed, ["year=2026", "year=2026/month=11", "year=2026/month=11/day=19",
                                    "year=2026/month=11/day=19/sourcetype=splunkd"])

    def test_missing_day_costs_one_listing(self):
        self.write_hour(H06, [event(H06 + 1)])
        out, c = self.listing(lambda: self.backend.list_partition(datetime.date(2025, 1, 1), "splunkd"))
        self.assertEqual((out, c.listed), ([], ["year=2025"]))

    def test_unpadded_and_padded_day_directories(self):
        for month, day in (("1", "5"), ("01", "05")):
            p = os.path.join(self.dumps, "year=2026", "month=" + month, "day=" + day, "sourcetype=splunkd")
            os.makedirs(p)
            t = 1767571200 + (0 if month == "1" else HOUR)  # 2026-01-05 UTC
            with open(os.path.join(p, "events_%d_%d_0_000000_%s.ndjson" % (t + HOUR, t, GUID)), "w") as f:
                f.write(json.dumps(event(t + 1)) + "\n")
        day = datetime.date(2026, 1, 5)
        self.assertEqual(len(self.backend.list_partition(day, "splunkd")), 2)
        self.assertEqual(len(list(self.backend.walk([day]))), 2)
        self.assertEqual(len(list(self.backend.walk())), 2)


if __name__ == "__main__":
    unittest.main()
