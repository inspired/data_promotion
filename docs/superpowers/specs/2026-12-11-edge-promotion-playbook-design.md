# Promote edge data on a historical IOC match — design

## Intent

Forwarders send raw events only to their own edge archive; observables are
extracted at the edge and summarized centrally into `observable_summary`. When
Artifact Time Capsule (ATC) reports a historical IOC match, the raw events
around it must be promoted from the edge **before** ATC's *Historical Threat
Match Response* playbook builds its investigation. ATC's raw-data search
(`run_query_4`) is the basis of the context lookup: affected users and hosts,
entity windows, related findings and Finding Groups. The investigation needs all
events in the window from the forwarders that saw the IOC, not only those
containing the IOC.

Events already promoted must not be promoted again. Every promoted event is
**stamped at the edge** with the forwarder it came from, so one `tstats` says
which hours of which forwarder are already in Splunk.

We reuse the ATC playbook unchanged rather than rebuild any of it.

## Goals

- **Stamp:** the agent adds the indexed field `edge_forwarder=<writer GUID>` to
  every event it promotes, next to `promote_job`.
- **Selective promotion:** a promotion can carry a `select` list of exact
  (forwarder, index, range) slices, so only the missing hours are promoted, in
  one job.
- **Wrapper playbook** *Edge Promotion – Historical Threat Match*: find the
  forwarders and window, check which hours are already promoted, promote the
  rest, wait, then run *Historical Threat Match Response* as a child;
  afterwards one note records what happened.

## Non-goals

- No change to DA-ESS-ArtifactTimeCapsule or its playbooks.
- No ingest-time stamping (`INGEST_EVAL`) on the forwarders: raw events only
  reach Splunk through promotion, so stamping at promotion covers them all.
- No event counts: an hour with any events of a forwarder and index counts as
  present (confirmed by the user).
- No promotion beyond the window `run_query_4` searches.

## Anti-goals

- Promoting an hour of a forwarder and index that is already in Splunk.
- Promoting from forwarders that did not see the IOC: forwarders always come
  from `observable_summary`, never `*`.
- Blocking the investigation on promotion: whatever happens, ATC still runs.
- Promoting for findings ATC itself would skip.

## Constraints

- Raw events exist centrally only as promoted events (confirmed by the user).
- `observable_summary` keeps `host`; with edge extraction that is the forwarder
  holding the archive (confirmed by the user).
- The writer GUID in each archive file name identifies the forwarder that wrote
  it; on a shared store one agent reads files of several writers. The stamp
  uses the writer GUID, not the reading agent's.
- The agent already skips archive events that carry `promote_job`.
- ATC is an `es`-type playbook (`artifact_created`, no `input_spec`) that reads
  the finding through `finding:` datapaths, so it must run on the same container.
- `TA-promotion_agent` 3.0.0 (S3 via a mount) is committed but unreleased.

## Approaches

**Wiring into ATC**

| | Approach | Trade-off |
|---|---|---|
| A | Child playbook inside ATC between `run_query_2` and `format_5` | Reuses ATC's window; needs an ATC release |
| **B** | **Wrapper; ATC unchanged, run as a child** (picked) | No ATC release; window logic copied; automation rule points at the wrapper |
| C | Promote after ATC, rerun its raw-data steps | Rejected: duplicates half of ATC |

**Knowing what is already in Splunk**

| Approach | Trade-off |
|---|---|
| IOC keyword search per hour | Rejected: the investigation needs all events |
| Sampled host list per forwarder | Rejected: a sample misses rare hosts |
| Count job: archive count vs. Splunk count | Rejected for stamping: new job type, collection, endpoint and actions, and a second read of the archive |
| **Stamp `edge_forwarder` on promoted events; an hour is present if it has events** (picked) | One `tstats`; small agent change; promotions made before the stamp are not recognised |
| Earlier jobs' ranges from `GET jobs` | Rejected: says what was tried, not what is in Splunk |

## Design

### Part 1 — stamp and selective promotion

**Agent (`TA-promotion_agent`).**

- `filter_stream` gets the file's writer GUID (`parse_writer_guid(name)`). When
  it tags an event (`tag_events = true`, the default), it sets
  `fields.edge_forwarder = <writer GUID>` next to `fields.promote_job`. A file
  whose name has no GUID (`UNKNOWN`) gets no stamp, and the task message says
  how many events were promoted without one.
- **`select`.** For a job with `select`, `run_task` takes the entries for each
  file's writer GUID, indexed as `{index: [(earliest, latest), …]}`, and
  `filter_stream` keeps an event only if its `index` has a range with
  `earliest <= time < latest`. Files are still selected by the job's overall
  `earliest`/`latest`; files of writers without entries are skipped. Without
  `select`, behaviour is unchanged.

**Search Head (`promotion_control`).**

- `POST jobs` accepts `select`: a list of
  `{"forwarder": <GUID>, "index": <name>, "earliest": <s>, "latest": <s>}`,
  at most 5,000 entries *(builder's call)*. Validation: known GUIDs, index names,
  `earliest < latest`. The job's `forwarders` becomes the entries' GUIDs and its
  `earliest`/`latest` their span, which the estimate and the size limit use.
  `select` together with `forwarders`, `earliest`, `latest` or `index_filter`
  is refused.
- An agent that predates `select` would promote the whole span, so `POST jobs`
  refuses `select` when a selected forwarder's add-on version (from
  `GET forwarders`) is older than the release that adds it.
- `fields.conf`: `[edge_forwarder] INDEXED = true`, so
  `edge_forwarder=<GUID>` works in ordinary searches as well as `tstats`.
- UI: the job details list the selection (forwarder, index, range) when a job
  has one *(builder's call; minimal)*.

**SOAR app (`data_promotion_soar`).**

- **promote data** gains an optional `select` (JSON list as above); with it,
  `forwarders`, `earliest` and `latest` may be empty.

### Part 2 — wrapper playbook

```
automation rule (Threat Activity Detected)
  └─ Edge Promotion – Historical Threat Match               (es playbook, new)
       1. gate: same condition as ATC decision_1
       2. parse finding orig_raw (local/parse_json)           → value, time_first
       3. observable_summary query                            → per sourcetype: forwarders, indexes, window
       4. list forwarders                                     → hostname → GUID
       5. tstats on edge_forwarder                            → hours already promoted
       6. missing = window hours without events, per (forwarder, index); merge into ranges
       7. promote data with select, per sourcetype with anything missing; wait; verify job
       8. call child: local/Historical Threat Match Response (unchanged)
       9. on child done: one "Edge Promotion" note on the investigation
```

**1. Gate.** ATC's `decision_1`: `search_name == "Threat - Threat List Activity -
Rule"`, `orig_raw` matches `observable`, `orig_source` matches
`^historical_threat_match`. No match → end, without running ATC.

**2–3. Window.** Escape the value as ATC `format_3` does, then:

```
index=observable_summary earliest=<time_first> latest=now observable="<value>"
| stats min(_time) AS t_first max(_time) AS t_last BY host original_sourcetype original_index
| eventstats min(t_first) AS ioc_first max(t_last) AS ioc_last
| eval earliest=floor(relative_time(ioc_first, "-7d")),
       latest=min(ioc_last+3600, floor(relative_time(ioc_first, "+30d")))
| stats values(host) AS forwarders values(original_index) AS indexes
        first(earliest) AS earliest first(latest) AS latest BY original_sourcetype
```

`earliest`/`latest` equal ATC's `time_earliest_extended`/`time_entities_latest`;
the offsets are copied from ATC 2.7.1 `format_3` and a comment says so. The
range is widened to whole UTC hours. No rows → step 8, note "IOC not in
observable_summary".

**4. Forwarder GUIDs.** **list forwarders**; map each `host` to its GUID by
hostname, case-insensitive. A host that matches no forwarder, or several, is
left out and named in the note.

**5. Already promoted.** Per sourcetype:

```
| tstats count WHERE index IN (<indexes>) sourcetype=<st> edge_forwarder IN (<GUIDs>)
    earliest=<e> latest=<l> BY _time span=1h edge_forwarder index
```

**6. Missing hours** (plain functions in global code, unit-tested): for each
(forwarder, index) of the sourcetype, every hour of the window without a row is
missing; consecutive missing hours merge into one `select` entry. Hours in which
the archive holds nothing cost nothing to promote, so they are not looked up.
Nothing missing for a sourcetype → no promotion for it.

**7. Promote.** **promote data** per sourcetype with `sourcetype`, `select`,
`reject_over_limit=true`. Loop **get job** every 60 s, at most 90 iterations,
then **verify job**. A job still running at the cap stays running and is noted.
An over-limit or failed promotion is noted and does not stop the others.

**8. Run ATC.** `phantom.playbook("local/Historical Threat Match Response",
container=container, callback=…)`, once every promotion is final, failed or
capped, or when nothing was missing.

**9. Note.** Through `builtin_mc_connector`, titled **Edge Promotion**: per
sourcetype, the forwarders, window (UTC), hours already in Splunk, hours
promoted (job ID, status, events indexed), warnings, skipped hosts, and the
search `promote_job=<id>`. Kept under 10,000 characters as ATC's `fit_note` does.

**Install.** Import the wrapper, set its Splunk and Data Promotion assets, and
in the **Threat Activity Detected** automation rule replace *Historical Threat
Match Response* with it. Both attached → they run in parallel and ATC searches
before the data lands; the README says so.

**Where it lives.** `soar_playbooks/Edge_Promotion_Historical_Threat_Match/`
(`.json` + `.py`), packaged as `dist/data_promotion_playbooks-<version>.tgz` and
attached to the release with the other packages. Docs: `soar_app/README.md`
(replace the manual IOC recipe), `docs/api.md` (`select`, `edge_forwarder`),
`docs/admin-guide.md` (the stamp), root README install table, CHANGELOG.

### Versions *(builder's call)*

The stamp and `select` go into the unreleased `TA-promotion_agent` 3.0.0;
`promotion_control` 3.3.0; `data_promotion_soar` 1.1.0; playbooks 1.0.0.

### Tests

- Agent: promoted events carry `edge_forwarder` = the file's writer GUID (two
  writers in one store); `UNKNOWN` writer gets no stamp; `select` keeps only
  matching (writer, index, range), boundaries inclusive/exclusive, writers
  without entries skipped.
- API: `select` validation (unknown GUID, bad range, cap, mixed with
  `forwarders`), derived span and forwarders, old-agent refusal.
- SOAR app: `select` pass-through.
- Playbook functions: window equals ATC's for the same input; missing hours
  (none present, all present, gaps, two forwarders, two indexes, merging);
  hostname → GUID mapping; note truncation.

## Must verify first

**Can an `es` playbook call another `es` playbook as a child on the same
container?** ATC's only child is a `data`-type input playbook. First step of
Part 2: a two-block spike on SOAR. If not supported, approach B fails; come back
to the user. Part 1 does not depend on it.

## Calls to check

- Promotions made before the stamp carry no `edge_forwarder`; their hours look
  missing and are promoted again once.
- Presence is per forwarder, index and hour: an hour with any events counts as
  present, so a partly promoted hour (e.g. a job cancelled midway) is not topped up.
- Over-limit forwarders are not promoted (`reject_over_limit`); the
  investigation runs without their data and the note says so.
- Waiting cap 90 min; ATC runs anyway.
- The stamp follows `tag_events`: with `tag_events = false` there is neither
  `promote_job` nor `edge_forwarder`, and the playbook cannot see earlier
  promotions.
