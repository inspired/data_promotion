################################################################################
## Edge Promotion - Historical Threat Match: logic (the playbook's global code)
##
## Plain functions without phantom, tested in tests/test_edge_promotion_logic.py.
## The playbook's .py and .json carry this file verbatim as their global code.
################################################################################

import datetime

HOUR = 3600
DAY = 86400
# The API's limit on slices per promotion job
MAX_SELECT = 5000
# ATC 2.7.1 format_3: the raw-data search (run_query_4) runs from the IOC's first seen -7d to
# its last seen +1h, at most first seen +30d. Keep these in step with ATC.
WINDOW_BEFORE = 7 * DAY
WINDOW_AFTER_LAST = 3600
WINDOW_MAX_AFTER_FIRST = 30 * DAY

NOTE_MAX_CHARS = 10000
NOTE_TRUNCATED_NOTICE = "\n\n\u26a0\ufe0f *Showing {0} of {1} rows: the note exceeded the 10,000 character limit.*"


def _values(value):
    # A single or multivalue field -> its non-empty values as strings
    items = value if isinstance(value, (list, tuple)) else [value]
    return [str(item).strip() for item in items if item is not None and str(item).strip()]


def _epoch(value):
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return None


def _spl_string(value):
    # Quote a value as an SPL string literal
    return "\"" + str(value).replace("\\", "\\\\").replace("\"", "\\\"") + "\""


def escape_observable(value):
    """Escape an observable for observable="<value>", as ATC's format_3 does."""
    return str(value).replace("\\", "\\\\").replace("\"", "\\\"")


def atc_window(ioc_first, ioc_last):
    """The range ATC's raw-data search covers: (time_earliest_extended, time_entities_latest)."""
    return ioc_first - WINDOW_BEFORE, min(ioc_last + WINDOW_AFTER_LAST, ioc_first + WINDOW_MAX_AFTER_FIRST)


def summary_spl(value, time_first):
    """Where and when the IOC was seen: one row per sourcetype with its forwarders, indexes and window."""
    return (
        "index=observable_summary earliest={0} latest=now observable=\"{1}\"\n"
        "| stats min(_time) AS t_first max(_time) AS t_last BY host original_sourcetype original_index\n"
        "| eventstats min(t_first) AS ioc_first max(t_last) AS ioc_last\n"
        "| eval earliest=floor(relative_time(ioc_first, \"-7d\")), "
        "latest=min(ioc_last+3600, floor(relative_time(ioc_first, \"+30d\")))\n"
        "| stats values(host) AS forwarders values(original_index) AS indexes "
        "first(earliest) AS earliest first(latest) AS latest BY original_sourcetype"
    ).format(int(time_first), escape_observable(value))


def window_rows(rows):
    """summary_spl results -> [{sourcetype, hosts, indexes, earliest, latest}], widened to whole UTC hours."""
    out = []
    for row in rows or []:
        sourcetype = "".join(_values(row.get("original_sourcetype"))[:1])
        hosts, indexes = _values(row.get("forwarders")), _values(row.get("indexes"))
        earliest, latest = _epoch(row.get("earliest")), _epoch(row.get("latest"))
        if not sourcetype or not hosts or not indexes or earliest is None or latest is None:
            continue
        out.append({"sourcetype": sourcetype, "hosts": hosts, "indexes": indexes,
                    "earliest": earliest - earliest % HOUR, "latest": -(-latest // HOUR) * HOUR})
    return out


def map_forwarders(hosts, forwarders):
    """Hostnames from observable_summary -> ({host: GUID}, [skipped host messages]).

    forwarders are list forwarders rows (guid, hostname); matching ignores case.
    """
    by_name = {}
    for fw in forwarders or []:
        name = str(fw.get("hostname") or "").strip().lower()
        guid = str(fw.get("guid") or "").strip().upper()
        if name and guid and guid not in by_name.setdefault(name, []):
            by_name[name].append(guid)
    mapped, skipped = {}, []
    for host in hosts or []:
        host = str(host or "").strip()
        if not host:
            continue
        guids = sorted(by_name.get(host.lower(), []))
        if len(guids) == 1:
            mapped[host] = guids[0]
        elif guids:
            skipped.append("%s: several forwarders (%s)" % (host, ", ".join(guids)))
        else:
            skipped.append("%s: no forwarder with this hostname" % host)
    return mapped, skipped


def presence_spl(sourcetype, indexes, guids, earliest, latest):
    """The hours of each forwarder and index already promoted (stamped with edge_forwarder)."""
    return (
        "| tstats count WHERE index IN ({0}) sourcetype={1} edge_forwarder IN ({2}) "
        "earliest={3} latest={4} BY _time span=1h edge_forwarder index\n"
        "| eval hour=floor(_time)\n"
        "| fields hour edge_forwarder index"
    ).format(", ".join(_spl_string(i) for i in sorted(set(indexes))), _spl_string(sourcetype),
             ", ".join(_spl_string(g) for g in sorted(set(guids))), int(earliest), int(latest))


def missing_select(guids, indexes, earliest, latest, present_rows):
    """Every hour of [earliest, latest) without a present row, per forwarder and index, as select
    slices; consecutive hours merge into one slice."""
    present = set()
    for row in present_rows or []:
        hour = _epoch(row.get("hour"))
        guid = str(row.get("edge_forwarder") or "").strip().upper()
        if hour is not None and guid:
            present.add((guid, str(row.get("index") or ""), hour - hour % HOUR))
    out = []
    for guid in sorted({str(g).upper() for g in guids}):
        for index in sorted(set(indexes)):
            start = None
            for hour in range(int(earliest), int(latest), HOUR):
                if (guid, index, hour) in present:
                    if start is not None:
                        out.append({"forwarder": guid, "index": index, "earliest": start, "latest": hour})
                        start = None
                elif start is None:
                    start = hour
            if start is not None:
                out.append({"forwarder": guid, "index": index, "earliest": start, "latest": int(latest)})
    return out


def chunk(entries, size=MAX_SELECT):
    return [entries[i:i + size] for i in range(0, len(entries), size)]


# Copied from ATC 2.7.1's global code, so notes are cut the same way.
def _note_len(text):
    # Count UTF-16 code units so emoji count as 2, the conservative way to measure
    return len(text.encode("utf-16-le")) // 2


def fit_note(content, footer="", limit=NOTE_MAX_CHARS, notice=NOTE_TRUNCATED_NOTICE):
    """Return content + footer, dropping whole lines from the end of content until it fits within limit.

    Everything up to and including a markdown table separator row is kept, so tables
    stay well-formed. When lines are dropped, notice is appended (formatted with shown/total rows).
    """
    if content is None:
        return content
    if _note_len(content + footer) <= limit:
        return content + footer
    lines = content.split("\n")
    header_end = next((i + 1 for i, line in enumerate(lines) if line.startswith("|-") or line.startswith("| -")), 0)
    kept = lines[:header_end]
    rows = lines[header_end:]
    total = sum(1 for line in rows if line.strip())
    reserve = _note_len(notice.format(total, total)) + _note_len(footer) + 5  # slack for closing a code fence
    used = _note_len("\n".join(kept))
    shown = 0
    for line in rows:
        cost = _note_len(line) + 1
        if used + cost + reserve > limit:
            break
        kept.append(line)
        used += cost
        shown += 1 if line.strip() else 0
    body = "\n".join(kept).rstrip("\n")
    if used + reserve > limit:
        # The header alone is too long (e.g. a very long entity list): hard-cut it
        budget = max(limit - reserve, 0)
        body = body.encode("utf-16-le")[:budget * 2].decode("utf-16-le", errors="ignore")
    if body.count("```") % 2:
        body += "\n```"
    return body + notice.format(shown, total) + footer


def _utc(epoch):
    return datetime.datetime.fromtimestamp(int(epoch), datetime.timezone.utc).strftime("%Y-%m-%d %H:%M")


def _cell(text):
    return str(text).replace("|", "\\|").replace("\n", " ")


def note_text(report):
    """The Edge Promotion note. report = {sourcetypes: [{sourcetype, forwarders, earliest, latest,
    hours_present, hours_promoted, jobs: [{job_id, status, events}], warnings}], skipped, message}."""
    lines = ["**Edge Promotion**", ""]
    if report.get("message"):
        lines += [report["message"], ""]
    if report.get("skipped"):
        lines += ["Hosts not promoted:"] + ["- " + _cell(s) for s in report["skipped"]] + [""]
    sourcetypes = report.get("sourcetypes") or []
    if sourcetypes:
        lines += ["| Sourcetype | Forwarders | Window | In Splunk | Promoted | Job | Status | Events | Search | Notes |",
                  "|---|---|---|---|---|---|---|---|---|---|"]
    for st in sourcetypes:
        jobs = st.get("jobs") or [{}]
        for job in jobs:
            job_id = job.get("job_id")
            lines.append("| {0} | {1} | {2} → {3} UTC | {4} hour(s) already in Splunk | {5} hour(s) promoted "
                         "| {6} | {7} | {8} | {9} | {10} |".format(
                             _cell(st.get("sourcetype")), _cell(", ".join(st.get("forwarders") or [])),
                             _utc(st.get("earliest") or 0), _utc(st.get("latest") or 0),
                             st.get("hours_present", 0), st.get("hours_promoted", 0),
                             _cell(job_id or "–"), _cell(job.get("status") or "–"),
                             job.get("events") if job.get("events") is not None else "–",
                             "`promote_job=%s`" % job_id if job_id else "–",
                             _cell("; ".join(st.get("warnings") or []) or "–")))
    return fit_note("\n".join(lines).rstrip("\n"))

