# Edge promotion on a historical IOC match — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Promote only the not-yet-promoted hours of edge data around a historical IOC match, then run ATC's *Historical Threat Match Response* playbook unchanged on the same finding.

**Architecture:** The agent stamps each promoted event with `edge_forwarder=<writer GUID>` and can promote an exact `select` list of (forwarder, index, range) slices. The Search Head API accepts and validates `select`; the SOAR app passes it through. A new ES wrapper playbook finds forwarders and the window in `observable_summary`, finds already promoted hours with `tstats` on `edge_forwarder`, promotes the gaps, waits, calls ATC as a child and writes a note.

**Tech Stack:** Python 3 standard library (agent, `unittest`), Splunk REST handler (`promotion_api.py`), React UI (`ui/`, jest), SOAR SDK app (`soar_app/`, `uv`, pytest), Splunk SOAR playbook (`phantom` API).

**Spec:** `docs/superpowers/specs/2026-12-11-edge-promotion-playbook-design.md`

## Global Constraints

- Indexed field name: `edge_forwarder`; value: the upper-case writer GUID from the archive file name (`parse_writer_guid`), never the reading agent's GUID.
- A file whose writer is `UNKNOWN` gets no `edge_forwarder`.
- The stamp follows `tag_events`, like `promote_job`.
- `select` entry: `{"forwarder": <GUID>, "index": <name>, "earliest": <epoch s>, "latest": <epoch s>}`; kept when `earliest <= time < latest`; at most **5,000** entries per job.
- `select` with any of `forwarders`, `earliest`, `latest`, `index_filter` is refused.
- `select` is refused for forwarders whose `agent_version` is older than **3.0.0** (or missing).
- Versions: `TA-promotion_agent` stays **3.0.0** (unreleased); `promotion_control` **3.3.0** (`build = 330`, `ui/package.json` 3.3.0); `data_promotion_soar` **1.1.0**; playbook package **1.0.0**.
- Playbook window copied from ATC 2.7.1 `format_3`: `earliest = ioc_first - 7d`, `latest = min(ioc_last + 3600, ioc_first + 30d)`, then widened to whole UTC hours.
- Waiting: **get job** every **60 s**, at most **90** iterations; ATC runs whatever happened.
- `reject_over_limit = true` on every playbook promotion.
- Note title **Edge Promotion**, at most **10,000** characters (UTF-16 units, as ATC's `fit_note`).
- Playbook name `Edge Promotion - Historical Threat Match` (ASCII hyphen: it is also the file name).
- ATC is never modified.

## Review Focus

- A `host` in `observable_summary` that matches no forwarder, or two: that host is skipped and named in the note, the others are still promoted (test in Task 6 `test_map_forwarders_unknown_and_ambiguous`).
- An observable with `"`, `\`, `{` or `}`: the SPL stays valid and matches the exact value (Task 6 `test_escape_observable`).
- `tstats` rows whose `edge_forwarder` is lower case or whose `hour` is a string: still recognised as present (Task 6 `test_missing_select_normalizes_rows`).
- More than 5,000 missing slices (patchy data, many forwarders): split into several jobs instead of a refused one (Task 6 `test_chunk_select`).
- Overlapping `select` entries for the same writer and index: an event is promoted once (Task 2 `test_select_overlapping_ranges_keep_event_once`).

---

### Task 1: Agent stamps `edge_forwarder`

**Files:**
- Modify: `TA-promotion_agent/bin/promotion_agent.py` (`filter_stream` ~925, `run_task` ~1069, constants near `JOB_FIELD` ~92, module docstring step 4)
- Test: `tests/test_promotion_agent.py` (class `TestRunJob`)

**Interfaces:**
- Produces: `EDGE_FIELD = "edge_forwarder"`; `filter_stream(src, dst, earliest, latest, index_filter, job_id, tag, target_index=None, writer=None, ranges=None) -> (kept, skipped, bad)`. `writer`: upper-case GUID or `None`/`UNKNOWN_GUID` (no stamp). `ranges` is used in Task 2.

- [ ] **Step 1: Write the failing tests** in `TestRunJob`:

```python
def test_stamps_writer_guid(self):
    self.write_hour(H06, [event(H06 + 5)], guid=GUID2)   # file written by GUID2, read by AGENT (GUID)
    self.submit(H06, H06 + HOUR)
    self.agent_run(served={GUID2: ["splunkd"]})
    out = self.staged_events()
    self.assertEqual(out[0]["fields"], {"node_guid": "abc", "promote_job": "job1", "edge_forwarder": GUID2})

def test_unknown_writer_not_stamped(self):
    # file name without a GUID -> parse_writer_guid() == UNKNOWN
    ...write a file named events_<hi>_<lo>_0_000000.ndjson in the hour dir...
    self.agent_run(served={ra.UNKNOWN_GUID: ["splunkd"]})
    self.assertNotIn("edge_forwarder", self.staged_events()[0]["fields"])
    self.assertIn("1 event(s) without edge_forwarder", self.task()["message"])

def test_no_stamp_without_tag_events(self):
    # cfg override tag_events = false
    self.assertNotIn("edge_forwarder", (self.staged_events()[0].get("fields") or {}))
```

Update `test_filters_by_event_time_and_tags` to expect `"edge_forwarder": GUID` in `fields`.

- [ ] **Step 2: Run** `python3 -m unittest tests.test_promotion_agent -v` — the new tests FAIL (no `edge_forwarder`).
- [ ] **Step 3: Implement.** In `filter_stream`, when `tag` and `writer` not in `(None, UNKNOWN_GUID)`, set `fields[EDGE_FIELD] = writer` next to `JOB_FIELD`. In `run_task`, pass `writer=parse_writer_guid(name)`; sum `kept` of files with an `UNKNOWN` writer and, when > 0 and `tag`, append `"; N event(s) without edge_forwarder (file names without a forwarder GUID)"` to the done message. Update the docstring (step 4 list) to mention the stamp.
- [ ] **Step 4: Run** the agent tests — all PASS.
- [ ] **Step 5: Commit** `git commit -am "Agent: stamp promoted events with edge_forwarder"`

### Task 2: Agent promotes a `select` list

**Files:**
- Modify: `TA-promotion_agent/bin/promotion_agent.py` (`run_task`, `filter_stream`, new `parse_select`)
- Test: `tests/test_promotion_agent.py` (new class `TestSelect(Base)`)

**Interfaces:**
- Consumes: Task 1 `filter_stream(..., writer=None, ranges=None)`.
- Produces: `parse_select(value) -> dict[str, dict[str, list[tuple[float, float]]]] | None` — `{writer GUID: {index: [(earliest, latest), …]}}`; `value` is the job's `select` field (JSON string, list, or empty → `None`); raises `JobError("invalid select: …")` on malformed entries. In the job record `select` is a **JSON string** (Task 3 writes it).

- [ ] **Step 1: Write the failing tests** (`TestSelect`, a `submit_select(entries)` helper that stores `json.dumps(entries)` in `select` and sets `forwarders` to the entries' GUIDs, `earliest`/`latest` to their span):

```python
def test_select_keeps_only_matching_slices(self):
    self.write_hour(H06, [event(H06 + 60 * m) for m in range(60)])
    self.submit_select([{"forwarder": GUID, "index": "_internal", "earliest": H06 + 600, "latest": H06 + 1200}])
    self.agent_run()
    self.assertEqual([e["time"] for e in self.staged_events()], [H06 + 60 * m for m in range(10, 20)])

def test_select_other_index_dropped(self): ...      # event index "main" not in select -> 0 staged
def test_select_skips_writers_without_entries(self):
    # two files in the hour: GUID and GUID2 writers; select only GUID2 -> only GUID2's events, files_total == 1
def test_select_boundaries(self): ...                # time == earliest kept, time == latest dropped
def test_select_overlapping_ranges_keep_event_once(self):
    # two entries [H06, H06+1800) and [H06+900, H06+HOUR) for the same writer/index -> each event staged once
def test_parse_select_rejects_garbage(self):
    for bad in ('not json', '[{"forwarder": "x"}]', '[{"forwarder": "%s", "index": "a", "earliest": 5, "latest": 5}]' % GUID):
        with self.assertRaises(ra.JobError):
            ra.parse_select(bad)
```

- [ ] **Step 2: Run** the agent tests — `TestSelect` FAILS.
- [ ] **Step 3: Implement** `parse_select` (upper-case GUIDs, `earliest < latest`, numbers via `_num`). In `run_task`: `sel = parse_select(job.get("select"))`; when set, drop files whose writer GUID is not in `sel` (after `select_files`, before the size check), force `index_filter = "*"`, and pass `ranges=sel[writer]`. In `filter_stream`, when `ranges` is not `None`, keep an event only if `any(lo <= t < hi for lo, hi in ranges.get(index, ()))`.
- [ ] **Step 4: Run** the agent tests — all PASS.
- [ ] **Step 5: Update** `CHANGELOG.md` "Unreleased" `TA-promotion_agent` 3.0.0 *Changes*: the stamp and `select`; add to `docs/admin-guide.md` "How a promotion works" step 3 that events get `edge_forwarder`.
- [ ] **Step 6: Commit** `git commit -am "Agent: promote a select list of forwarder, index and range slices"`

### Task 3: API accepts `select`

**Files:**
- Modify: `promotion_control/bin/promotion_api.py` (constants, new `validate_select`, `version_tuple`, `create_job`)
- Modify: `promotion_control/default/collections.conf` (`[promotion_jobs]`: `field.select = string`, `field.select_count = number`)
- Modify: `promotion_control/default/fields.conf` (`[edge_forwarder]` `INDEXED = true`, with a comment)
- Modify: `promotion_control/default/app.conf` (version 3.3.0, `build = 330`), `ui/package.json` (3.3.0)
- Modify: `docs/api.md` (Create a job: `select`; a short "Promoted events" note on `edge_forwarder`)
- Test: `tests/test_promotion_api.py` (new class `TestSelect(ApiBase)`)

**Interfaces:**
- Produces: `MAX_SELECT = 5000`; `SELECT_MIN_AGENT_VERSION = (3, 0, 0)`; `validate_select(v) -> list[dict]` (normalized: GUID upper, ints, sorted by forwarder, index, earliest; `ApiError(400, …, "select")`); `version_tuple(s: str | None) -> tuple[int, ...]` (`None`/garbage → `()`). Job record gains `select` (JSON string of the normalized list) and `select_count`.

- [ ] **Step 1: Write the failing tests** (`setUp` sets both agents' `agent_version` to `"3.0.0"`):

```python
def sel(self, **kw):
    e = {"forwarder": GUID2.lower(), "index": "_internal", "earliest": H06, "latest": H06 + HOUR}
    e.update(kw)
    return e

def test_create_with_select(self):
    status, out = self.call("POST", "jobs", body={"sourcetype": "splunkd",
        "select": [self.sel(), self.sel(forwarder=GUID, earliest=H06 + HOUR, latest=H06 + 2 * HOUR)]})
    job = out["job"]
    self.assertEqual(status, 201)
    self.assertEqual((job["forwarders"], job["earliest"], job["latest"], job["select_count"]),
                     (" ".join(sorted([GUID, GUID2])), H06, H06 + 2 * HOUR, 2))
    self.assertEqual(json.loads(job["select"])[0]["forwarder"], GUID)   # normalized upper case, sorted

def test_select_refuses_mixed_fields(self):
    for extra in ({"forwarders": [GUID]}, {"earliest": H06}, {"latest": H06}, {"index_filter": "main"}):
        e = self.err("POST", "jobs", body={"sourcetype": "splunkd", "select": [self.sel()], **extra})
        self.assertEqual((e.status, e.field), (400, "select"))

def test_select_validation(self):
    for bad in ([], "x", [self.sel(earliest=H06 + HOUR)], [self.sel(forwarder="nope")],
                [self.sel(index="Bad Index")], [self.sel()] * 5001):
        self.assertEqual(self.err("POST", "jobs", body={"sourcetype": "splunkd", "select": bad}).field, "select")

def test_select_unknown_forwarder(self): ...   # GUID not in SOURCES -> 400 "select", message names it
def test_select_refused_for_old_agent(self):
    self.kv_put(api.AGENTS, {..., "_key": GUID2, "agent_version": "2.3.0"})
    e = self.err(...); self.assertIn("hf2", e.message); self.assertIn("3.0.0", e.message)
def test_select_dry_run_writes_nothing(self): ...
```

- [ ] **Step 2: Run** `python3 -m pytest -q tests/test_promotion_api.py` — `TestSelect` FAILS.
- [ ] **Step 3: Implement.** In `create_job`, when `"select" in body`: refuse mixed fields with `ApiError(400, "select replaces forwarders, earliest, latest and index_filter: send only select", "select")`; `entries = validate_select(body["select"])`; `fwd` = sorted unique GUIDs; refuse GUIDs not in `sources` (`"unknown forwarder: <GUID>"`); `earliest, latest = min/max`; `index_filter = "*"`; after `agents_for`, query `AGENTS` for those agents and refuse any with `version_tuple(agent_version) < SELECT_MIN_AGENT_VERSION` (`"<hostname> run(s) TA-promotion_agent older than 3.0.0, which cannot promote a selection: upgrade it"`). Then the existing estimate, warnings and save, with `job["select"] = json.dumps(entries, separators=(",", ":"))` and `job["select_count"]`. Without `select`, behaviour is unchanged.
- [ ] **Step 4: Run** `python3 -m pytest -q tests` — all PASS.
- [ ] **Step 5: Commit** `git commit -am "API: promote a select list; edge_forwarder indexed field (promotion_control 3.3.0)"`

### Task 4: UI shows a job's selection

**Files:**
- Modify: `ui/src/components/JobPanel.jsx` (details list, near the *Index* description ~273)
- Test: `ui/src/components/render.test.jsx`

**Interfaces:**
- Consumes: job record `select` (JSON string) and `select_count` from Task 3.

- [ ] **Step 1: Write the failing test** `JobPanel lists the selection`: render `JobPanel` with `select: JSON.stringify([{forwarder: GUID, index: '_internal', earliest: H, latest: H + 3600}])`, `select_count: 1`; expect text `Selection`, `1 slice`, the forwarder's hostname or GUID, `_internal` and the UTC range (`formatUtc`).
- [ ] **Step 2: Run** `cd ui && npm test -- render` — FAIL.
- [ ] **Step 3: Implement** a *Selection* description: `N slice(s)` and, up to 20 rows, `forwarder · index · start – end (UTC)`, then `+N more`. A `select` that does not parse shows `select_count` only.
- [ ] **Step 4: Run** `cd ui && npm test` — PASS.
- [ ] **Step 5: Commit** `git commit -am "UI: show a job's selection"`

### Task 5: SOAR app passes `select`

**Files:**
- Modify: `soar_app/src/app.py` (`SelectionParams`/`PromoteParams`), `soar_app/src/handlers.py` (`promote`)
- Modify: `soar_app/pyproject.toml` (1.1.0), `soar_app/release_notes/unreleased.md`, `soar_app/README.md` (action table: `select`)
- Test: `soar_app/tests/test_handlers_write.py`

**Interfaces:**
- Produces: `handlers.promote(client, sourcetype, forwarders, earliest, latest=None, index_filter=None, target_index=None, dry_run=False, reject_over_limit=False, select=None) -> dict` — `select`: list of entry dicts or a JSON string. Action parameter `select: str | None` ("JSON list of {forwarder, index, earliest, latest}; replaces forwarders, earliest, latest and index_filter"). `forwarders` and `earliest` become optional in `PromoteParams` only; **estimate promotion** keeps them required.

- [ ] **Step 1: Write the failing tests:**

```python
def test_promote_with_select_posts_select_only(api):
    # api fixture records POST bodies
    handlers.promote(client, "splunkd", None, None, select='[{"forwarder":"G","index":"main","earliest":1,"latest":2}]')
    assert body == {"sourcetype": "splunkd", "select": [{"forwarder": "G", "index": "main", "earliest": 1, "latest": 2}],
                    "dry_run": False, "reject_over_limit": False}

def test_promote_select_bad_json_never_posts(api): ...     # ActionFailure mentioning "select", no POST
def test_promote_select_with_forwarders_refused(api): ...  # ActionFailure, no POST
def test_promote_without_select_still_requires_forwarders_and_earliest(api): ...
```

- [ ] **Step 2: Run** `cd soar_app && uv run pytest -q` — new tests FAIL.
- [ ] **Step 3: Implement** in `promote`: with `select`, parse a string with `json.loads` (must be a non-empty list, else `ActionFailure("select must be a JSON list of {forwarder, index, earliest, latest}")`), refuse `forwarders`/`earliest`/`index_filter`, skip `_selection`, send `{"sourcetype", "select", "dry_run", "reject_over_limit"}` (+ `target_index` if given), `resolved = []`. Without `select`, raise `ActionFailure` when `forwarders` or `earliest` is empty (same wording as today).
- [ ] **Step 4: Run** `uv run pytest -q` — PASS.
- [ ] **Step 5: Commit** `git commit -am "SOAR app: promote data takes a select list (1.1.0)"`

### Task 6: Playbook logic, as plain functions

**Files:**
- Create: `soar_playbooks/Edge_Promotion_Historical_Threat_Match/edge_promotion_logic.py` (the playbook's global code; no `phantom` import)
- Test: `tests/test_edge_promotion_logic.py` (pytest/unittest; imports the module by path)

**Interfaces:**
- Produces (all pure):
  - `HOUR = 3600`; `MAX_SELECT = 5000`
  - `escape_observable(value: str) -> str` — as ATC `format_3`: `\` → `\\`, `"` → `\"` (braces are only doubled for `phantom.format`, not here).
  - `atc_window(ioc_first: int, ioc_last: int) -> tuple[int, int]` — ATC's range before hour widening: `(ioc_first - 7*86400, min(ioc_last + 3600, ioc_first + 30*86400))` (UTC, so `relative_time` days are 86,400 s).
  - `summary_spl(value: str, time_first: int) -> str` — the spec's `observable_summary` search; its final `stats` returns the raw `earliest`/`latest`, and `window_rows` widens them to whole hours (`floor` / `ceil` to 3,600).
  - `window_rows(rows: list[dict]) -> list[dict]` — `[{"sourcetype", "hosts": [..], "indexes": [..], "earliest": int, "latest": int}]`; multivalue or single string fields accepted.
  - `map_forwarders(hosts: list[str], forwarders: list[dict]) -> tuple[dict[str, str], list[str]]` — `forwarders` are **list forwarders** rows (`guid`, `hostname`); returns `{host: GUID}` and skipped messages `"<host>: no forwarder with this hostname"` / `"<host>: several forwarders (<GUIDs>)"`; case-insensitive.
  - `presence_spl(sourcetype: str, indexes: list[str], guids: list[str], earliest: int, latest: int) -> str` — the spec's `tstats` with `| eval hour=floor(_time) | fields hour edge_forwarder index`.
  - `missing_select(guids, indexes, earliest, latest, present_rows) -> list[dict]` — every hour in `[earliest, latest)` per (GUID, index) without a present row, consecutive hours merged into one entry `{"forwarder", "index", "earliest", "latest"}`; rows' `edge_forwarder` upper-cased, `hour` converted with `int(float(...))`.
  - `chunk(entries: list, size: int = MAX_SELECT) -> list[list]`
  - `fit_note(content: str, footer: str = "", limit: int = 10000) -> str` — copied from ATC 2.7.1 global code (comment says so).
  - `note_text(report: dict) -> str` — `report = {"sourcetypes": [{"sourcetype", "forwarders": [..], "earliest", "latest", "hours_present", "hours_promoted", "jobs": [{"job_id", "status", "events"}], "warnings": [..]}], "skipped": [..], "message": str | None}`; Markdown, title line `**Edge Promotion**`, UTC times, a `promote_job=<id>` search per job, passed through `fit_note`.

- [ ] **Step 1: Write the failing tests:**

```python
def test_window_matches_atc():
    # ATC format_3 for the same sightings: time_earliest_extended / time_entities_latest
    first, last = 1790839684, 1790839684 + 2 * DAY
    assert atc_window(first, last) == (floor(first - 7 * DAY), min(last + 3600, floor(first + 30 * DAY)))
    # and summary_spl contains the same relative_time offsets "-7d", "+30d" and "+3600"

def test_escape_observable():
    assert escape_observable('a"b\\c{d}') == 'a\\"b\\\\c{d}'
    assert 'observable="a\\"b\\\\c{d}"' in summary_spl('a"b\\c{d}', 100)

def test_map_forwarders_unknown_and_ambiguous():
    fw = [{"guid": "G1", "hostname": "HF1"}, {"guid": "G2", "hostname": "hf2"}, {"guid": "G3", "hostname": "hf2"}]
    assert map_forwarders(["hf1", "hf2", "hf9"], fw) == ({"hf1": "G1"},
        ["hf2: several forwarders (G2, G3)", "hf9: no forwarder with this hostname"])

def test_missing_select_all_missing_merges():
    assert missing_select(["G1"], ["main"], 0, 3 * HOUR, []) == [{"forwarder": "G1", "index": "main", "earliest": 0, "latest": 3 * HOUR}]

def test_missing_select_gaps_two_forwarders_two_indexes(): ...
def test_missing_select_all_present(): ...                       # -> []
def test_missing_select_normalizes_rows():
    rows = [{"hour": "3600.0", "edge_forwarder": "g1", "index": "main"}]
    assert missing_select(["G1"], ["main"], 0, 3 * HOUR, rows) == [
        {"forwarder": "G1", "index": "main", "earliest": 0, "latest": HOUR},
        {"forwarder": "G1", "index": "main", "earliest": 2 * HOUR, "latest": 3 * HOUR}]

def test_chunk_select():
    assert [len(c) for c in chunk(list(range(12001)))] == [5000, 5000, 2001]

def test_note_text_lists_jobs_and_skipped(): ...   # contains "**Edge Promotion**", "promote_job=J1", skipped host
def test_note_text_fits():                          # 1,000 sourcetypes -> len <= 10,000 and ends with the truncation notice
```

- [ ] **Step 2: Run** `python3 -m pytest -q tests/test_edge_promotion_logic.py` — FAIL (module missing).
- [ ] **Step 3: Implement** the functions in `edge_promotion_logic.py`.
- [ ] **Step 4: Run** — PASS.
- [ ] **Step 5: Commit** `git commit -am "Playbook logic for edge promotion on an IOC match"`

### Task 7: Spike on SOAR (with the user)

Needs the user's SOAR instance; the implementer stops here and asks the user to run it if they have no access.

**Files:**
- Create: `soar_playbooks/Edge_Promotion_Historical_Threat_Match/spike-notes.md` (results; deleted in Task 8)

- [ ] **Step 1:** In SOAR, create an ES playbook `Spike - child ES playbook` with one code block: `phantom.playbook("local/Historical Threat Match Response", container=container, name="atc", callback=done)`; attach it in a test automation rule to *Threat - Threat List Activity - Rule*; trigger a historical match. **Pass:** ATC runs on the same finding to completion (investigation, notes) and `done` is called. **Fail:** stop the plan and report to the user (spec: "approach B fails; come back to the user").
- [ ] **Step 2:** In the same playbook, add in the visual editor (a) a **get job** action block with loop enabled (60 s delay, 90 iterations, exit when `action_result.data.*.is_final == true`) and (b) the `builtin_mc_connector` action that adds a note to an investigation. Export the playbook and record in `spike-notes.md`: the generated loop code (`loop_state_json` handling), the note action's exact name and parameters, and the `.json` skeleton (`coa`, `playbook_type: es`, `schema`, `version`).
- [ ] **Step 3: Commit** `git add soar_playbooks && git commit -m "Spike: ES child playbook call, loop and note actions"`

### Task 8: The wrapper playbook

**Files:**
- Create: `soar_playbooks/Edge_Promotion_Historical_Threat_Match/Edge Promotion - Historical Threat Match.py`
- Create: `soar_playbooks/Edge_Promotion_Historical_Threat_Match/Edge Promotion - Historical Threat Match.json` (from the Task 7 export skeleton; `globalCustomCode` = the contents of `edge_promotion_logic.py` + the constants below)
- Create: `soar_playbooks/package.py` (builds `dist/data_promotion_playbooks-<version>.tgz` with the `.json` and `.py` at the archive root), `soar_playbooks/VERSION` (`1.0.0`)
- Delete: `spike-notes.md`
- Test: `tests/test_edge_promotion_playbook.py`

**Interfaces:**
- Consumes: Task 6 functions; Task 5 **promote data** `select`; SOAR app actions **list forwarders**, **get job**, **verify job**; Splunk app **run query**; Task 7 loop and note patterns.
- Produces: global constants `SPLUNK_ASSET = "splunk"`, `PROMOTION_ASSET = "data_promotion"`, `ATC_PLAYBOOK = "local/Historical Threat Match Response"`; blocks, in order: `decision_gate`, `parse_finding` (`local/parse_json`), `run_summary`, `list_forwarders`, `run_presence` (one query per sourcetype), `promote_missing` (one **promote data** per `chunk`), `wait_jobs` (loop), `verify_jobs`, `run_atc`, `add_note`. State between blocks in `phantom.save_run_data(key="edge_promotion", …)` as JSON.

- [ ] **Step 1: Write the failing tests** (load the `.py` with a stub `phantom.rules` module in `sys.modules` whose `playbook_block` is an identity decorator and whose `act`/`playbook`/`collect2`/`save_run_data` record calls):

```python
def test_global_code_matches_logic_module(): # .json globalCustomCode contains edge_promotion_logic.py verbatim; .py too
def test_gate_conditions_match_atc():        # decision_gate uses the three ATC decision_1 conditions verbatim
def test_promote_params():                   # promote data called with sourcetype, select JSON, reject_over_limit=True, assets=[PROMOTION_ASSET]
def test_nothing_missing_runs_atc_directly(): # no promote call; phantom.playbook(ATC_PLAYBOOK, container=…) called
def test_no_summary_rows_runs_atc_with_message(): # note message "IOC not in observable_summary"
def test_failed_promotion_still_runs_atc():  # promote action failure -> warning recorded, ATC still called
def test_package_contents(tmp_path):          # package.py output has exactly the .json and .py at the root, name includes 1.0.0
```

- [ ] **Step 2: Run** `python3 -m pytest -q tests/test_edge_promotion_playbook.py` — FAIL.
- [ ] **Step 3: Implement** the blocks following the spec's flow (steps 1–9) and the Task 7 patterns; `run_atc` is called exactly once (guard in run data), after every job is final, failed or capped, or when nothing was promoted.
- [ ] **Step 4: Run** `python3 -m pytest -q tests` — PASS.
- [ ] **Step 5: Manual check on SOAR (with the user):** import the tgz, set the two assets, replace ATC in the automation rule, trigger a historical match on a forwarder with archived data: one job with `select`, events carry `edge_forwarder`, ATC's raw-data note lists entities, the **Edge Promotion** note is present. Trigger again: no new promotion ("hours already in Splunk").
- [ ] **Step 6: Commit** `git commit -am "Edge Promotion - Historical Threat Match playbook (1.0.0)"`

### Task 9: Documentation

**Files:**
- Modify: `soar_app/README.md` (replace "Promote from an edge host when an IOC matches" with install and use of the playbook: assets, automation rule swap, "both attached run in parallel" warning, what the note shows)
- Modify: `README.md` (install table: the playbook package), `docs/admin-guide.md` (`edge_forwarder`: what it is; promotions before 3.0.0 have none), `CHANGELOG.md` (Unreleased: `promotion_control` 3.3.0, `data_promotion_soar` 1.1.0, playbooks 1.0.0)

- [ ] **Step 1:** Write the sections above; every setting name and value matches the code.
- [ ] **Step 2:** `python3 -m pytest -q tests && (cd soar_app && uv run pytest -q) && (cd ui && npm test)` — all PASS.
- [ ] **Step 3: Commit** `git commit -am "Docs: edge promotion playbook, select and edge_forwarder"`
