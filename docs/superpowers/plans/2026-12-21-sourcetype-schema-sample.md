# Compressed archives and sourcetype schema sample — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** The edge agent reads every archive format Ingest Actions writes, and the page shows a per-sourcetype field schema (path, types, presence) in an expandable one-row-per-sourcetype catalog table.

**Architecture:** Part 1 teaches `TA-promotion_agent` six file endings and decompresses zstd/lz4 through the forwarder's `zstd`/`lz4` commands, reporting missing tools through the heartbeat and failing tasks early. Part 2 extends the existing field sampler (`FieldSample`) with a flat schema inference, publishes it in `promotion_fields`, passes it through the REST API, merges it in the page and renders it in an expanded table row.

**Tech Stack:** Python 3 standard library (agent, REST handler; `unittest`), React 18 + `@splunk/react-ui` 5.18.1 (Jest + jsdom).

**Spec:** `docs/superpowers/specs/2026-12-21-sourcetype-schema-sample-design.md`

## Global Constraints

- Agent and REST handler: Python standard library only. Subprocesses with an argv list, never a shell.
- Event values never leave the edge: only paths, type names and counts are published.
- File endings: `.ndjson`, `.ndjson.gz`, `.ndjson.gzip`, `.ndjson.zst`, `.ndjson.zstd`, `.ndjson.lz4`.
- Decompress argv: `[zstd_command, "-dcq", "--", path]`, `[lz4_command, "-dcq", "--", path]`.
- New `[agent]` settings and defaults: `zstd_command = zstd`, `lz4_command = lz4`, `schema_max_depth = 8`, `schema_max_keys = 50`, `schema_max_paths = 500`, `schema_max_path_length = 200`.
- Missing-tool message (exact): `zstd is not installed on this forwarder; its .zst files cannot be sampled or promoted. Install zstd or set zstd_command.` (for lz4: `lz4 … its .lz4 files … Install lz4 or set lz4_command.`)
- Schema types: `string`, `integer`, `number`, `boolean`, `null`, `object`, `array`.
- Versions: `TA-promotion_agent` stays 3.0.0 (unreleased); `promotion_control` 3.3.0 in `promotion_control/default/app.conf` and `ui/package.json`, `[install] build` raised to 330.
- Tests: `python3 -m unittest discover -s tests -v` and `(cd ui && npm test)` pass after every task.

## Review Focus

1. **A zstd file still being written** (truncated frame) in sampling: `read_head` must stop quietly and leave no `zstd` process behind — test in Task 2 (`test_sample_truncated_zst_no_zombie`).
2. **A sourcetype whose events mix JSON and raw text**: presence denominators must use `json_events`, not `events_sampled` — test in Task 6 (`presence uses json events`).
3. **A JSON event whose top level is a scalar or array** (`"event": "[1,2]"`, `"event": "42"`): `[]` path for arrays; a bare number string is raw text — test in Task 4 (`test_schema_top_level_shapes`).
4. **The upgrade run**: old `.catalog.json` (version 1) and old field cache entries without `schema` must not crash and must cause exactly one relisting/resample — tests in Task 3 (`test_old_catalog_cache_relists`) and Task 5 (`test_old_field_cache_resampled`).
5. **A stored `schema` string that is not valid JSON** (manual KV edit, truncated write): the page ignores it for the schema and still shows indexed fields — test in Task 6 (`bad schema string ignored`).

---

## Part 1 — Compressed archives

### Task 1: File endings and decompression in `open_ndjson`

**Files:**
- Modify: `TA-promotion_agent/bin/promotion_agent.py` (`FILE_RE`, `GUID_RE`, `staged_name`, `open_ndjson`, `Config` defaults, `FilesystemBackend.__init__`/`open`, `make_backend`)
- Test: `tests/test_promotion_agent.py`

**Interfaces:**
- Produces:
  - `compression_of(name: str) -> str | None` — `None`, `"gzip"`, `"zstd"` or `"lz4"`.
  - `resolve_tools(cfg) -> dict` — `{"zstd": abs_path_or_None, "lz4": abs_path_or_None}` via `shutil.which`.
  - `class MissingTool(Exception)` — `str()` is the exact missing-tool message; attribute `.kind`.
  - `missing_tool_message(kind: str) -> str`.
  - `open_ndjson(path: str, tools: dict | None = None)` context manager yielding a binary line-iterable.
  - `FilesystemBackend(root, mount=None, tools=None)`; `backend.tools` dict; `backend.open(handle)` passes it.
- Test helper: `Base.write_hour(start, events, st="splunkd", gz=False, guid=GUID, fmt=None)` where `fmt` in `None|"gz"|"gzip"|"zst"|"zstd"|"lz4"` compresses with `gzip` module or the local `zstd`/`lz4` CLI; `gz=True` stays an alias for `fmt="gz"`.

- [ ] **Step 1: Write failing tests** (class `CompressionTest(Base)`, skip a format with `unittest.skipUnless(shutil.which("zstd"))` / `"lz4"`):
  - `test_file_re_accepts_all_endings`: `FILE_RE.match` and `parse_writer_guid` succeed for each of the six endings; `.ndjson.bz2` does not match.
  - `test_staged_name_strips_every_ending`: each ending → `events_..._<GUID>.stash_hec`.
  - `test_promote_each_format`: for each `fmt`, write 3 events, run a job like the existing `.gz` promotion test; `events_staged == 3`.
  - `test_corrupt_zst_fails_task`: a `.zst` file holding `b"not zstd"`; task status `failed`, message starts with `zstd:`.
  - `test_open_stops_early_without_zombie`: open a 10 000-line `.zst`, read 5 lines, leave the context; the `Popen` object (patched to record itself) has `returncode is not None`.

- [ ] **Step 2:** Run `python3 -m unittest tests.test_promotion_agent.CompressionTest -v` → FAIL.

- [ ] **Step 3: Implement.** Regex suffix `\.ndjson(?:\.(?:gz|gzip|zst|zstd|lz4))?$` in both regexes. `open_ndjson` for zstd/lz4: `Popen(argv, stdout=PIPE, stderr=PIPE)`; yield `proc.stdout`; on exit: if a read returned EOF (wrap `stdout` in a small iterator class that records it) then `wait()` and raise `OSError("%s: %s" % (kind, first stderr line or "exit %d"))` on non-zero; otherwise `terminate()`, `wait(5)`, `kill()` on timeout, ignore status. If `tools[kind]` is `None`, raise `MissingTool(kind)`. `make_backend` passes `resolve_tools(cfg)`. Defaults `zstd_command`/`lz4_command` in `Config`.

- [ ] **Step 4:** Run the class, then the whole suite → PASS.

- [ ] **Step 5: Commit** `git commit -m "Agent: read .gzip, .zst, .zstd and .lz4 archives"`

### Task 2: Missing tools — heartbeat, early task failure, sampling

**Files:**
- Modify: `TA-promotion_agent/bin/promotion_agent.py` (`scan_store`, `CATALOG_CACHE_VERSION`, `publish_catalog` totals, `run_task`, `sample_sourcetype`, `heartbeat`)
- Modify: `promotion_control/default/collections.conf` (`[promotion_agents] field.decompress_missing = array`)
- Test: `tests/test_promotion_agent.py`

**Interfaces:**
- Consumes: Task 1 `compression_of`, `MissingTool`, `missing_tool_message`, `backend.tools`.
- Produces:
  - `scan_store` part entries gain a 6th element: sorted list of compression kinds in that part (`[]` when uncompressed only). `CATALOG_CACHE_VERSION = 2`.
  - `publish_catalog(...)` totals dict gains `"decompress_missing": [kinds]` — kinds present in any part (recent or cached) whose `backend.tools[kind]` is `None`, sorted.
  - `promotion_agents` record field `decompress_missing` (array; `[]` when none) — written by `heartbeat(..., totals)`.

- [ ] **Step 1: Write failing tests:**
  - `test_heartbeat_reports_missing_zstd`: backend with `tools={"zstd": None, "lz4": "/x"}`, one `.zst` and one `.ndjson` file; after `run_once`, `kv.get(AGENTS, GUID)["decompress_missing"] == ["zstd"]`.
  - `test_no_missing_when_format_absent`: same tools, only `.ndjson` files → `[]`.
  - `test_task_fails_before_reading_with_missing_tool`: job selecting one `.ndjson` and one `.zst`; task `failed`, message equals `missing_tool_message("zstd")`, `files_done == 0`, staging dir empty.
  - `test_sampling_skips_missing_tool_files`: newest file `.zst` with tool missing, another `.ndjson`; `promotion_fields` row has `files_sampled == 1`; `assertLogs` shows one `action=sample_skipped tool=zstd` line.
  - `test_sample_truncated_zst_no_zombie` (Review Focus 1): first 64 KiB of a valid 10 000-line `.zst`; sampling returns events > 0, no exception, recorded `Popen` has exited.
  - `test_old_catalog_cache_relists` (Review Focus 4): a version-1 cache file → full scan once (`scan=full` in log), totals include `decompress_missing`.

- [ ] **Step 2:** Run → FAIL.

- [ ] **Step 3: Implement.** In `run_task` after `select_files`: collect kinds of selected names whose tool is `None`; raise `MissingTool(first sorted kind)` before `task.save(files_total=…)`, so `process_jobs` records it as `failed`. In `sample_sourcetype`, catch `MissingTool`: skip the file, log `action=sample_skipped tool=<kind>` once per kind per call.

- [ ] **Step 4:** Run the suite → PASS.

- [ ] **Step 5: Commit** `git commit -m "Agent: report missing zstd/lz4 and fail tasks before reading"`

### Task 3: Missing-tool warning on the page and the API

**Files:**
- Modify: `promotion_control/bin/promotion_api.py` (`build_forwarders`: add `decompress_missing` from the agent record, `[]` when absent)
- Modify: `ui/src/components/AgentView.jsx`, `ui/src/components/Catalog.jsx` (`forwarderColumns` status cell)
- Modify: `ui/dev/mockApi.js` (one forwarder with `decompress_missing: ['zstd']`)
- Test: `tests/test_promotion_api.py`, `ui/src/components/render.test.jsx`

**Interfaces:**
- Consumes: Task 2 `promotion_agents.decompress_missing`.
- Produces: `GET forwarders` items carry `decompress_missing: string[]`; `missingToolMessage(kind)` exported from `ui/src/lib/promotion.js` returning the exact Global Constraints copy.

- [ ] **Step 1: Failing tests:** API `test_forwarders` extension: agent record with `decompress_missing: ["lz4"]` → item has `["lz4"]`; an agent without the field → `[]`. Jest: `AgentView shows missing decompressor` renders the zstd message; `ForwardersTable flags missing decompressor` renders text `zstd missing` next to the status.
- [ ] **Step 2:** Run → FAIL.
- [ ] **Step 3:** Implement: `AgentView` shows one `Message type="warning"` per kind; forwarder table status cell appends a muted `· zstd missing`.
- [ ] **Step 4:** `python3 -m unittest discover -s tests -v` and `(cd ui && npm test)` → PASS.
- [ ] **Step 5: Commit** `git commit -m "Page: warn when a forwarder lacks zstd or lz4"`

## Part 2 — Schema sample

### Task 4: Schema inference in `FieldSample`

**Files:**
- Modify: `TA-promotion_agent/bin/promotion_agent.py` (`FieldSample`, `Config` defaults, `sample_sourcetype` signature)
- Test: `tests/test_promotion_agent.py`

**Interfaces:**
- Produces:
  - `FieldSample(limits: dict | None = None)` with keys `max_depth`, `max_keys`, `max_paths`, `max_path_length` (defaults from Global Constraints).
  - `summary(max_values)` adds `schema: [{"path", "types", "count", "truncated"}]` (sorted count desc, path asc; `types` sorted), `json_events`, `raw_events`, `schema_truncated`.
  - `schema_limits(cfg) -> dict`; `sample_sourcetype(backend, files, max_lines, max_values, limits=None)`.

- [ ] **Step 1: Failing tests** (class `SchemaTest`, feeding `add_line` directly):
  - `test_schema_paths_and_types`: events `{"event": json.dumps({"user": {"name": "a", "id": 1}, "tags": ["x"], "ok": True, "v": 1.5, "n": None})}` ×2 and one with `"user": {"name": 3}` → `user.name` types `["integer", "string"]` count 3; `user.id` count 2; `tags[]` `["string"]`; `tags` `["array"]`; `ok` `["boolean"]`; `v` `["number"]`; `n` `["null"]`; `json_events == 3`, `raw_events == 0`.
  - `test_presence_counted_once_per_event`: `{"items": [{"id": 1}, {"id": 2}]}` once → `items[].id` count 1.
  - `test_raw_text_events`: `"event": "plain text"` and `"event": "{not json"` → `raw_events == 2`, `schema == []`.
  - `test_object_event_used_directly`: `"event": {"a": 1}` → path `a`.
  - `test_schema_top_level_shapes` (Review Focus 3): `"event": "[1,2]"` → path `[]` types `["integer"]`; `"event": "42"` → raw text.
  - `test_limits`: depth 9 nesting → deepest kept path at depth 8 has `truncated: True`; an object with 51 keys → that path `object`, `truncated: True`, no children; 501 distinct top-level keys across events with `max_keys` raised → 500 paths and `schema_truncated: True`; a 201-char key dropped.
  - `test_promoted_events_skipped`: event with `fields.promote_job` contributes nothing.
  - `test_no_values_published`: `json.dumps(summary)` does not contain the sampled value strings `"secret-value"`.
- [ ] **Step 2:** Run → FAIL.
- [ ] **Step 3:** Implement as the spec's "Agent: inference" section; walk iteratively or recursively with a per-event `seen` set for counting once.
- [ ] **Step 4:** Run the suite → PASS.
- [ ] **Step 5: Commit** `git commit -m "Agent: infer a field schema from the sample"`

### Task 5: Publish the schema; KV and API fields

**Files:**
- Modify: `TA-promotion_agent/bin/promotion_agent.py` (`publish_fields`)
- Modify: `promotion_control/default/collections.conf` (`[promotion_fields]`: `field.schema = string`, `field.json_events = number`, `field.raw_events = number`, `field.schema_truncated = bool`)
- Modify: `promotion_control/bin/promotion_api.py` (`get_fields` field list adds `schema,json_events,raw_events,schema_truncated,files_sampled`)
- Test: `tests/test_promotion_agent.py`, `tests/test_promotion_api.py`

**Interfaces:**
- Consumes: Task 4 summary keys.
- Produces: `promotion_fields` row `schema` is `json.dumps(summary["schema"], separators=(",", ":"))`; `GET fields` items carry it unchanged as a string.

- [ ] **Step 1: Failing tests:** `test_fields_row_has_schema_string` (JSON sourcetype → row `schema` is a str that `json.loads` to a list with `path` keys); `test_old_field_cache_resampled` (Review Focus 4: cache entry whose `summary` lacks `schema` with unchanged file names → file is read again, row has `schema`); API `test_fields` asserts the new keys are requested and returned.
- [ ] **Step 2:** Run → FAIL.
- [ ] **Step 3:** Implement: cache hit requires `"schema" in hit["summary"]`; `publish_fields` passes `schema_limits(cfg)`.
- [ ] **Step 4:** Run the suite → PASS.
- [ ] **Step 5: Commit** `git commit -m "Publish the field schema to promotion_fields"`

### Task 6: Page data — merge schema, one row per sourcetype

**Files:**
- Modify: `ui/src/lib/promotion.js` (`mergeFieldSamples`, `summarizeCatalog`)
- Test: `ui/src/lib/promotion.test.js`

**Interfaces:**
- Produces:
  - `mergeFieldSamples(rows)` additionally returns `schema: [{path, types, count, truncated}]`, `jsonEvents`, `rawEvents`, `schemaTruncated`, `schemaAgents` (rows with a parseable `schema`). Returns non-null when any row has `events_sampled > 0` (unchanged).
  - `summarizeCatalog(rows)` entries: `days` counts **distinct** days; new `updated` = max `updated_at`.

- [ ] **Step 1: Failing tests:**
  - `merges schema across agents`: a1 `[{"path":"a","types":["string"],"count":3}]`, a2 `[{"path":"a","types":["integer"],"count":2},{"path":"b","types":["null"],"count":1,"truncated":true}]` → `[{path:'a',types:['integer','string'],count:5,truncated:false},{path:'b',types:['null'],count:1,truncated:true}]`.
  - `presence uses json events` (Review Focus 2): `json_events` 3 + 2, `raw_events` 7 → `jsonEvents 5`, `rawEvents 7`.
  - `bad schema string ignored` (Review Focus 5): one row `schema: '{oops'` → schema from the others only, `fields` still merged, `schemaAgents` excludes it.
  - `summarizeCatalog counts distinct days`: two agents' rows for the same sourcetype and day → `days: 1`; `updated` is the max.
- [ ] **Step 2:** `(cd ui && npx jest src/lib/promotion.test.js)` → FAIL.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** `(cd ui && npm test)` → PASS.
- [ ] **Step 5: Commit** `git commit -m "Page: merge sampled schemas; distinct days per sourcetype"`

### Task 7: Sourcetype table with an expandable schema row

**Files:**
- Modify: `ui/src/components/Catalog.jsx` (replace `PartitionsTable` with `SourcetypesTable`; `DataTable` gains optional `expansion` support)
- Create: `ui/src/components/SchemaSample.jsx` (expanded-row content)
- Modify: `ui/src/DataPromotion.jsx` (render `SourcetypesTable rows={catalogRows} forwarders={forwarders} onPick={openPlanner}`)
- Modify: `ui/dev/mockApi.js` (`fields` rows with a `schema` string, one raw-text sourcetype, one with `schema_truncated`)
- Test: `ui/src/components/render.test.jsx`

**Interfaces:**
- Consumes: Task 6 `summarizeCatalog`, `mergeFieldSamples`; `forwardersWithSourcetype`; `fetchFieldSamples`.
- Produces: `SourcetypesTable({ rows, forwarders, onPick })`; `SchemaSample({ sourcetype })` (fetches once per sourcetype; module-level `Map` cache for the page's life).
- Columns and copy: exactly the spec's "Page: catalog table" section. `Table` gets `rowExpansion="single"`; each `Table.Row` gets `expansionRow` and `onExpansion`; check exact prop names in `ui/node_modules/@splunk/react-ui/types/src/Table/Row.d.ts`.

- [ ] **Step 1: Failing tests** (replace the `PartitionsTable` test):
  - `SourcetypesTable renders one row per sourcetype`: two catalog rows for `splunkd` on different days + one `access` row → text contains `2 sourcetypes`, `270.4 MB` for the summed size, no `Day (UTC)` header.
  - `expanding a sourcetype shows its schema`: mock `fetchFieldSamples` with a1/a2 schema rows (`json_events` 200 each); click the expand toggle → text contains `user.name`, `400 / 400 · 100 %`, `Sampled 400 events from 2 forwarders`, indexed field `node_guid`.
  - `raw-text sourcetype`: rows with `json_events: 0, raw_events: 200` → `Events are raw text; no JSON fields to show.`
  - `old agents only`: rows with `events_sampled > 0` and no `schema` → `too old to sample fields (needs 3.0.0)`.
  - `more than 50 fields`: 60 paths → 50 rows and `Show all 60 fields`; after clicking, 60.
  - `clicking the sourcetype opens the planner`: `onPick` called with `('splunkd')`.
- [ ] **Step 2:** `(cd ui && npx jest src/components/render.test.jsx)` → FAIL.
- [ ] **Step 3:** Implement. Presence cell `${count} / ${jsonEvents} · ${Math.round(100*count/jsonEvents)} %` via `formatCount`; types joined with ` | `; truncated path gets a muted `(not expanded)`.
- [ ] **Step 4:** `(cd ui && npm test)` → PASS; `(cd ui && npm run build)` succeeds.
- [ ] **Step 5:** Visual check with `npm run harness` (light and dark): expand a JSON, a raw-text and a truncated sourcetype.
- [ ] **Step 6: Commit** `git commit -m "Page: one row per sourcetype, expand to see its fields"`

### Task 8: Settings, docs, versions

**Files:**
- Modify: `TA-promotion_agent/default/promotion_agent.conf`, `TA-promotion_agent/README/promotion_agent.conf.spec` (six settings, defaults from Global Constraints; spec text for `*_command`: "Command name on PATH, or an absolute path. Needed only when the archive holds such files.")
- Modify: `promotion_control/default/app.conf` (version 3.3.0, `[install] build = 330`), `ui/package.json` + `ui/package-lock.json` version 3.3.0
- Modify: `docs/admin-guide.md` (layout line with all six endings; "Compressed archives" section: install `zstd`/`lz4` on forwarders, `*_command`; settings table rows; field sample paragraph mentions schema paths and types, never values)
- Modify: `docs/user-guide.md` ("See what the edge archives hold": one row per sourcetype, expand for fields, presence meaning)
- Modify: `docs/api.md` (`GET fields` new keys; `GET forwarders` `decompress_missing`)
- Modify: `CHANGELOG.md` (Unreleased header: `TA-promotion_agent` 3.0.0 · `promotion_control` 3.3.0; Changes: schema sample, sourcetype table; Fixes: zstd/lz4/.gzip archives were ignored; Install/upgrade: install `zstd`/`lz4` where used; first run relists the archive and re-samples once)
- Modify: `README.md` if it lists file endings or the catalog table

- [ ] **Step 1:** Edit the files.
- [ ] **Step 2:** `grep -rn "ndjson\[\.gz\]\|ndjson(\.gz)" docs README.md TA-promotion_agent` → no hits.
- [ ] **Step 3:** Full suites and `(cd ui && npm run package)` → `dist/promotion_control-3.3.0.spl` built.
- [ ] **Step 4: Commit** `git commit -m "Docs, settings and versions for compressed archives and schema sample"`
