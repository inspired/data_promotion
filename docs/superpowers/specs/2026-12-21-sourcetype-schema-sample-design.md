# Sourcetype schema sample — design

## Intent

Before promoting a sourcetype from the edge, an analyst wants to know whether it
is worth it: which fields its events carry, of what type, and how consistently.
Today the page shows only that a sourcetype exists, its size and its days; the
event contents are invisible until they are promoted.

Each edge agent already samples the head of the newest files of every sourcetype
(`sample_files` × `sample_lines`) and publishes envelope values and indexed field
names to `promotion_fields`. This design infers a **field schema** from the same
read and shows it when a sourcetype is expanded in the catalog table. The catalog
table also changes from one row per sourcetype and UTC day to **one row per
sourcetype**; the time range is picked in the timeline planner, which clicking a
sourcetype already opens.

The work has two parts, built in this order on one branch:

1. **Compressed archives** (a fix): read every format Ingest Actions writes.
2. **Schema sample** (the feature): everything below Part 1.

## Part 1 — Compressed archives

### Problem

Ingest Actions destinations compress with `none | gzip | lz4 | zstd`, and the
`[rfs]` default is **zstd**. The agent accepts only `*.ndjson` and
`*.ndjson.gz` (`FILE_RE`, `GUID_RE`), so a zstd or lz4 archive is never listed:
no catalog, no sample, and promotions end with "no files", without an error.
The test destination (`rfs:filesystem`) sets `compression = none`, which is why
this has not shown up.

### Approaches

- **Decompress with the `zstd` / `lz4` command on the forwarder (chosen).**
  Agent stays standard-library only; fast; needs the tools installed on every
  forwarder with such files, so a missing tool must be reported loudly.
- Vendored compiled decompressor: nothing to install, but per-platform and
  per-Python builds inside the TA.
- Python 3.14 `compression.zstd`, then a vendored module, then the command:
  most coverage, most code paths. Splunk's Python is older than 3.14 today.

The user picked the command.

### Design

- File names (confirmed by the user): `.ndjson`, `.ndjson.gz`, `.ndjson.gzip`,
  `.ndjson.zst`, `.ndjson.zstd`, `.ndjson.lz4`. `FILE_RE`, `GUID_RE` and
  `staged_name` accept all six; the admin guide's layout line says so.
- `open_ndjson(path)` picks by extension:
  - none: `open(path, "rb")`; `.gz` / `.gzip`: `gzip.open`;
  - `.zst` / `.zstd`: `zstd -dcq -- <path>`; `.lz4`: `lz4 -dcq -- <path>`;
    run with `subprocess.Popen(stdout=PIPE, stderr=PIPE)`, never a shell. The
    yielded object is the process's stdout, so line iteration works unchanged.
  - On close: if the stream was read to EOF and the process exited non-zero,
    raise `OSError("zstd: <stderr first line>")`, which callers already treat like
    a truncated gzip stream. If the caller stopped early (sampling reads only the
    head), terminate the process and ignore its exit status.
- New `[agent]` settings: `zstd_command = zstd`, `lz4_command = lz4`: a command
  name looked up on `PATH`, or an absolute path (a scripted input's `PATH` can be
  short). Resolved with `shutil.which` once per run.
- **Missing tool, said loudly:**
  - Listing needs no decompression, so the catalog still lists these files.
  - The heartbeat adds `decompress_missing` (array, e.g. `["zstd"]`) to
    `promotion_agents` when the archive holds files of a format whose tool is
    missing; empty otherwise. The page shows it as a warning on that forwarder in
    the forwarder table and its `AgentView`: "zstd is not installed on this
    forwarder; its .zst files cannot be sampled or promoted. Install zstd or set
    zstd_command."
  - Sampling skips such files with one warning log line per run per tool.
  - A task whose selected files need a missing tool fails **before** reading any
    file, with the same message.
- `max_bytes_per_job` keeps counting bytes as stored.
- Tests: real `.zst`, `.zstd`, `.lz4` and `.gz` fixtures written with the local
  tools (skipped when the tool is absent); a corrupt file fails the task; a
  missing tool fails the task early and sets `decompress_missing`; sampling reads
  only the head and leaves no process behind.

## Part 2 — Schema sample

## Goals

- **Schema sample at the edge:** for every sourcetype, the agent publishes a flat
  list of field paths found in the sampled events, each with its JSON types and
  the number of sampled events that had it.
- **Merged across forwarders:** the page shows one schema per sourcetype, with
  counts summed over every agent that sampled it.
- **Expandable sourcetype row:** expanding a sourcetype in the catalog table shows
  its schema: path, types, and presence (`412 / 500 · 82 %`), most common first,
  plus the indexed field names already sampled.
- **One row per sourcetype** in the catalog table: span, days with data, size,
  files, forwarders. Clicking the sourcetype opens the planner as today.

## Non-goals

- No JSON Schema output, no GenSON (approach A, not chosen).
- No scan of the whole archive: the schema comes only from the existing sample.
- No new reads: schema inference runs on the lines the field sampler already reads.
- No schema for promoted data in Splunk, no field extractions or props.conf
  generation.
- No change to the per-forwarder view (`AgentView`) beyond what the shared table
  code forces.

## Anti-goals

- **Event values must never leave the edge.** Only paths, type names and counts
  are published, as with the existing sampler ("never the event text or field
  values, which may be data that was kept out of Splunk on purpose").
- Data used as JSON key names (maps keyed by IP, user, hash) must not flood the
  catalog or leak in bulk: see the limits below.
- An agent upgrade must not cause a burst of reads on every forwarder beyond one
  re-sample of the newest files per sourcetype.

## Constraints

- Agent: Python standard library only (`TA-promotion_agent/bin/promotion_agent.py`).
- Ingest Actions writes HEC NDJSON where `event` is the raw event **as a string**.
  JSON sourcetypes therefore hold a JSON document inside that string. The schema
  is inferred from the parsed `event` when it is a string starting with `{` or
  `[` (after leading whitespace) that parses with `json.loads`, or when `event`
  is already an object/array. Any other event counts as **raw text**.
- Events already stamped with `promote_job` are skipped, as the sampler does today.
- KV store row size: the schema is capped (below) so a row stays well under the
  KV limits.

## Approaches

- **A. Bundle GenSON** in the agent; publish JSON Schema per agent; merge with
  GenSON on the Search Head; render as a tree. Standard output and merge for free,
  but no per-field counts, and a vendored dependency on forwarders and Search Head.
- **B. Own inference (chosen)**: ~80 lines of standard library producing a flat
  `path → {types, count}` list; merging sums counts. Gives presence, which is
  what decides "worth promoting", keeps the agent standard-library only, and makes
  limits on width and depth trivial. Costs: non-standard output, code we maintain.
- Inference on the Search Head was ruled out: the data is not in Splunk before
  promotion.

The user picked **B**.

## Design

### Agent: inference (`FieldSample`)

`FieldSample.add_line` gains a schema step for every counted event:

- Raw-text events increment `raw_events`; JSON events increment `json_events`.
- Walk the parsed document. Path syntax: object keys joined with `.`; array
  elements add `[]` to the path (`tags[]`, `items[].id`). A top-level array is
  `[]`. A key containing `.` or `[` is kept as is (no escaping); see calls below.
- Types per path: `string`, `integer` (int, not bool), `number` (float),
  `boolean`, `null`, `object`, `array`. A path holds the set of types seen.
- `count` per path is the number of **events** in which the path occurred
  (counted once per event even if an array repeats it).
- Limits, each a new setting in `[agent]` with these defaults:
  - `schema_max_depth = 8`: deeper values are recorded as their container's type
    only, and the path is marked `truncated`.
  - `schema_max_keys = 50`: an object with more keys than this is recorded as
    `object` with `truncated` and its children are not walked (guards against maps
    keyed by data).
  - `schema_max_paths = 500`: once the sample holds this many distinct paths, new
    paths are dropped and the summary sets `schema_truncated = true`.
  - `schema_max_path_length = 200` characters: longer paths are dropped like the above.
- `sample_files = 0` still turns all sampling off, schema included.

`summary()` adds:

```
"schema": [{"path": "user.name", "types": ["string"], "count": 412, "truncated": false}, ...],
"json_events": 500, "raw_events": 0, "schema_truncated": false
```

`schema` sorted by `count` descending, then path.

### Agent: cache and publish

- The `.fields` cache entry stores the summary including `schema`. An entry whose
  summary has no `schema` key (written by an older agent) is treated as a miss and
  re-sampled once.
- `publish_fields` writes `schema` to `promotion_fields` as a JSON **string**
  (field `schema`), plus `json_events`, `raw_events`, `schema_truncated`.

### KV: `promotion_fields`

Add to `collections.conf`:

```
field.schema = string          # JSON list of {path, types, count, truncated}
field.json_events = number
field.raw_events = number
field.schema_truncated = bool
```

### API: `GET fields?sourcetype=<st>`

Add `schema,json_events,raw_events,schema_truncated` to the returned fields. The
API passes `schema` through as the stored string; the page parses it. (Document
in `docs/api.md`.)

### Page: merge

`mergeFieldSamples` (`ui/src/lib/promotion.js`) additionally returns:

- `schema`: rows from every agent's parsed `schema` merged by path: `count` summed,
  `types` unioned, `truncated` OR-ed; sorted by count desc, then path. A row whose
  `schema` does not parse is ignored for the schema only.
- `jsonEvents`, `rawEvents` summed; `schemaTruncated` OR-ed.
- The denominator for presence is `jsonEvents`.

### Page: catalog table

`PartitionsTable` becomes a sourcetype table:

| Column | Value |
|---|---|
| (expand) | toggle |
| Sourcetype | link; click opens the planner (`onPick(sourcetype)`) |
| Data (UTC) | earliest – latest over all days |
| Days | number of distinct days with data |
| Forwarders | `forwardersWithSourcetype(forwarders, st).length`: the distinct writers, from the forwarder list the page already loads |
| Files, Size | sums |
| Updated | newest `updated_at` |

Rows are aggregated in the page from the catalog rows it already loads, by
extending `summarizeCatalog` (`ui/src/lib/promotion.js`, already one entry per
sourcetype; make `days` count distinct days and add `updated`); no API change.
`PartitionsTable` receives `forwarders` as a new prop. Filter by sourcetype; initial sort by sourcetype ascending. The summary
line reads "N sourcetypes · times in UTC · catalog updated … · click a
sourcetype to pick a time range and promote it; expand it to see its fields".

Expanding a row (`@splunk/react-ui` 5.18.1 `Table` with `rowExpansion` and
`Table.Row` `expansionRow` / `onExpansion`; the builder checks the exact prop
names in `types/src/Table/Row.d.ts`) fetches `fields?sourcetype=` on first expand (cached per
sourcetype for the page's life) and shows:

- Header line: "Sampled 500 events from 3 forwarders · 2 h ago". If
  `rawEvents > 0`: "120 of 500 sampled events are raw text, not JSON."
- If `jsonEvents == 0`: "Events are raw text; no JSON fields to show." plus the
  indexed field names.
- Otherwise a compact table: **Field** (monospace path), **Type** (types joined
  with ` | `), **Present** (`412 / 500 · 82 %`, right-aligned), sorted by presence;
  a truncated path gets a muted "(not expanded)" note. Show the first 50 with a
  "Show all N fields" link.
- If `schemaTruncated`: "Only the first 500 fields are shown; the sample has more."
- **Indexed fields:** the existing `indexed_fields` names, one line.
- Loading: a wait spinner; no sample yet: "No forwarder has sampled this
  sourcetype yet."; fetch error: an inline error message.

The day-level drilldown (`onPick(sourcetype, day)`) goes away from this table.
The planner keeps its `day` argument for other callers.

### Versions and docs

- TA-promotion_agent stays 3.0.0 (not yet released; this joins its Unreleased
  changelog entry); promotion_control 3.3.0 with `ui/package.json` and
  `[install] build` raised (release conventions).
- `promotion_agent.conf` and `.spec`: the six new settings (four schema limits,
  `zstd_command`, `lz4_command`); `collections.conf`: `promotion_agents.decompress_missing`.
- `docs/user-guide.md`: catalog table section and screenshot note;
  `docs/admin-guide.md`: settings; `docs/api.md`: fields response;
  `CHANGELOG.md`.
- Older agents keep working: their rows have no `schema`, and the page shows
  "This forwarder's agent is too old to sample fields (needs 3.0.0)" when no
  agent row has a schema but some have samples.

## Calls made by Claude (check these)

- Presence is per event, not per occurrence.
- Limits and their defaults (depth 8, 50 keys per object, 500 paths, 200 chars).
- Keys with `.` or `[` are not escaped: rare, and the path is only read by a person.
- Forwarders column counts distinct writers from the forwarder list (exact),
  rather than summing or maxing the per-day counts.
- Schema stored as a JSON string, not a KV array of objects, so the page and API
  handle it as one value.
- The schema is fetched lazily on expand, not with the catalog.
- lz4 is handled like zstd although only zstd was raised.
- Missing decompressors are shown per forwarder via the heartbeat, and a task
  fails before reading anything rather than part-way.

## Left to the builder

- Exact component structure, styling within the Splunk Design System, and tests
  (agent: inference, limits, cache miss on old entries; UI: merge, aggregation,
  expanded row render).
- Whether the "Show all" control is a link or a button.
