# Admin guide

How to install Data Promotion, connect your forwarders, and keep promotions out of the Ingest Actions output they come from.

- [How it works](#how-it-works)
- [Install](#install)
- [Edge archives in S3](#edge-archives-in-s3)
- [Ingest Actions rules](#ingest-actions-rules)
- [Add-on settings](#add-on-settings)
- [Operating at scale](#operating-at-scale)
- [Limits and things to know](#limits-and-things-to-know)
- [Troubleshooting](#troubleshooting)
- [Development](#development)

## How it works

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="images/edge-archives-dark.svg">
    <img alt="Central Splunk: the Search Head with the Data Promotion page, its KV store and the indexers. At each of thousands of remote sites, a Heavy Forwarder writes a full copy to its edge archive; it reports to the KV store and, only when a job asks, sends the selected events from its own archive to the indexers." src="images/edge-archives-light.svg" width="100%">
  </picture>
</p>

An **edge archive** is the Ingest Actions file system or S3 destination of one Heavy Forwarder, in the layout Ingest Actions writes:

```
<root>/year=YYYY/month=MM/day=DD/sourcetype=<st>/events_<latest>_<earliest>_<n>_<seq>_<HF server GUID>.ndjson[.gz|.gzip|.zst|.zstd|.lz4]
```

Files are hourly partitions in UTC, uncompressed or compressed as the destination's `compression` setting says (Splunk's default is zstd; see [Compressed archives](#compressed-archives)). The GUID at the end of each filename ties a file to the forwarder that wrote it.

There are two apps:

| App | Runs on | Does |
|---|---|---|
| `promotion_control` | Search Head | The Data Promotion page, the [REST API](api.md) it uses (also for SOAR and scripts), the KV store collections for jobs, forwarders and the catalog, and the searches that track jobs. |
| `TA-promotion_agent` | Every Heavy Forwarder with an edge archive | A Python scripted input (standard library only; an archive in S3 is read through a read-only mount). It reports what the archive holds and promotes from it. |

Each forwarder tells the Search Head what its edge archive holds, but never sends event contents until you promote them:

- **Catalog**: files, bytes and time span per sourcetype and UTC day. Refreshed every 15 minutes from the last two UTC days; the whole archive is listed again once a day. Changes to older days (late data, files removed by retention, old files copied into the archive) show after that daily scan; a new forwarder, or a changed `fs_root`, gets a full scan at once. To scan at once otherwise, delete `.catalog.json` in the add-on's `work_dir`.
- **Field sample**: from the first events of the newest files per sourcetype, the indexes, hosts, sources and indexed field *names* seen there, and for JSON events their schema: each field's path, its JSON types and how many sampled events had it. The page uses them to suggest index filters and shows the schema when a sourcetype is expanded. Field values and event text are never sent.
- **Heartbeat**: hostname, versions, backend, totals and `max_bytes_per_job`. Every 5 minutes.

### A promotion, step by step

```mermaid
sequenceDiagram
    autonumber
    actor U as Analyst
    participant SH as Search Head<br/>(promotion_control)
    participant A as Forwarder at a remote site<br/>(TA-promotion_agent)
    participant P as Edge archive
    participant IDX as Indexers

    U->>SH: Promote sourcetype + time range + sites
    SH->>SH: create job (pending), count forwarders holding the data
    A->>SH: check for jobs (every 30 s)
    A->>SH: write own task (running)
    A->>P: select files by day and hour
    A->>A: keep events inside the range, add promote_job=<id>
    A->>IDX: stage *.stash_hec → built-in stash_hec input → outputs
    A->>SH: task finished (events staged)
    SH->>IDX: "Promotion - Track indexing" counts promote_job=<id>
    SH-->>U: job completed (n of n events indexed)
```

1. **Submit.** The page, SOAR or a script calls the [REST API](api.md) (`POST jobs`). It checks the request, writes a job to the `promotion_jobs` collection and counts how many forwarders hold matching data.
2. **Pick up.** Every forwarder whose edge archive holds data for the job writes its own task to `promotion_tasks`. Forwarders never overwrite each other's records.
3. **Select and filter.** The forwarder picks files by day directory and the hours in their names, plus neighbouring files for late-arriving events. It keeps only events whose own timestamp is inside the range and whose index matches the filter, and adds the indexed fields `promote_job=<id>` and `edge_forwarder=<GUID of the forwarder that wrote the file>` (and the destination index, if set). A job with a selection keeps only events inside one of its forwarder, index and time range slices.
4. **Send.** The filtered files are moved into `$SPLUNK_HOME/var/spool/splunk/promotion/<job>/` as `*.stash_hec`. Splunk's built-in `stash_hec` input reads them, and the forwarder sends them through its normal outputs. Each event keeps its sourcetype, host, source and index. Staged files are uncompressed, so the add-on stays at most `max_staged_bytes` ahead of the input: before each file it waits until the forwarder has sent enough of what is already staged.
5. **Track.** The **Promotion - Track indexing** search on the Search Head runs every minute. It rolls the tasks up into the job and counts the indexed events per `promote_job`, until every event is searchable.

Forwarders never search and never change the job itself; the Search Head owns the job status.

## Install

### Search Head: `promotion_control`

1. Install `promotion_control-<version>.spl`. On a search head cluster, deploy it through the deployer.
2. Give the users who may promote data the `promotion_user` role. It grants the `promote_data` capability, which the page and the [REST API](api.md) need; users get no direct access to the KV store collections. For SOAR or another system, create a service account with this role.
3. Create a service account for the forwarders with the `promotion_agent` role, and an authentication token for it (**Settings → Tokens**). Token authentication must be enabled. That role can only read jobs and write the forwarders' own records (tasks, catalog, heartbeat) in the KV store.
4. Make sure the app owner (`nobody`) can search every index you promote into, including `_internal` if you promote it. **Promotion - Track indexing** runs as that owner.

### Every forwarder with an edge archive: `TA-promotion_agent`

1. Deploy `TA-promotion_agent` with the Deployment Server (restart required), with a `local/promotion_agent.conf` such as:
   ```ini
   [agent]
   fs_root = /data/ingest-actions

   [control]
   sh_uri = https://sh1.example.com:8089
   ```
   For an edge archive in S3, mount the bucket and point `fs_root` at it: see [Edge archives in S3](#edge-archives-in-s3).
2. Store the Search Head token in the forwarder's credential store, in realm `promotion_agent` with the name `sh_token`:
   ```sh
   curl -k -u admin https://localhost:8089/servicesNS/nobody/TA-promotion_agent/storage/passwords \
        -d name=sh_token -d realm=promotion_agent -d password='<token>'
   ```
   With many forwarders, do this from configuration management rather than shipping the token in a deployment app.
3. Add the condition from [Ingest Actions rules](#ingest-actions-rules) to the forwarder's rulesets.
4. Check that the forwarder reports: it shows as **Reporting** on the **Forwarders** tab after its first run, and logs to `index=_internal source=*promotion_agent.log`.

### All-in-one instance

Install both apps on the same instance. You don't need the service account, the token or the credential store: leave `sh_uri` empty and the add-on uses the session key Splunk gives the scripted input.

```ini
# TA-promotion_agent/local/promotion_agent.conf
[agent]
fs_root = /data/ingest-actions
```

## Edge archives in S3

The add-on reads every edge archive as a directory. When a forwarder's Ingest Actions destination is S3, mount the bucket **read-only** on that forwarder and point `fs_root` at the archive in it. Use [Mountpoint for Amazon S3](https://github.com/awslabs/mountpoint-s3) (`mount-s3`): it is built for reading large files from start to end, which is how the add-on reads them. s3fs-fuse and `rclone mount` work too.

### One forwarder per archive

Each forwarder promotes every file it can see under `fs_root`. If several forwarders with the add-on mount the same bucket and prefix, each one promotes every file, and every event is indexed once per forwarder. Do one of these:

- **A prefix per forwarder** (recommended). Point each forwarder's Ingest Actions S3 destination at its own prefix, such as `s3://edge-archive/<site>/`, and mount only that prefix. Each forwarder then promotes its own data, through its own outputs, at the same time as the others.
- **One reader.** Forwarders without the add-on write to a shared prefix, and a single forwarder with the add-on mounts it and promotes for all of them. Jobs can still select the writing forwarders by GUID, since the GUID is in each file name.

### Mount the bucket

1. Install `mount-s3` on the forwarder.
2. Give the forwarder's credentials read access: `s3:ListBucket` on the bucket and `s3:GetObject` on the archive's prefix. Mountpoint finds credentials the way the AWS CLI does; an instance profile is recommended.
3. Mount at boot, for example with a systemd unit:
   ```ini
   # /etc/systemd/system/edge-archive.service
   [Unit]
   Description=Edge archive in S3 (read-only)
   Wants=network-online.target
   After=network-online.target

   [Service]
   Type=simple
   ExecStart=/usr/bin/mount-s3 --foreground --read-only --allow-other \
       --metadata-ttl 300 --prefix site1/ edge-archive /mnt/edge-archive
   ExecStop=/usr/bin/fusermount -u /mnt/edge-archive
   Restart=on-failure

   [Install]
   WantedBy=multi-user.target
   ```
   - `--read-only`: the add-on never writes to the archive.
   - `--allow-other`: Splunk runs as another user than the mount. Started as a non-root user, this also needs `user_allow_other` in `/etc/fuse.conf`. Instead, `--uid` and `--gid` can give the files to the Splunk user.
   - `--metadata-ttl 300`: archive files are written once and never change, so their sizes can be cached. This saves requests when the add-on lists a directory and then reads the sizes of its files.
   - `--prefix`: the archive's prefix, with a trailing `/`. Leave it out to mount the whole bucket.
   - Add `--region` if Mountpoint can't find the bucket's region.

   Check the flags against `mount-s3 --help` for your version. Mountpoint also supports `/etc/fstab`; see its documentation.
4. Point the add-on at the mount, in `local/promotion_agent.conf`:
   ```ini
   [agent]
   fs_root = /mnt/edge-archive
   fs_mount = /mnt/edge-archive
   ```
   When the archive is in a directory of the mount, `fs_root` is that directory and `fs_mount` stays the mount point.

### When the mount is down

Always set `fs_mount` for a mounted archive. An unmounted mount point is an empty directory, and to the add-on that would look like an empty archive. It would remove the forwarder's catalog from the Search Head and end every job with "no files in this time range". With `fs_mount` set, the add-on checks the mount on every run. While the mount is down, it publishes no catalog, so **Available data** keeps the last one, and job tasks fail with `edge archive not mounted`. The add-on also stops at an archive directory it can't read, rather than skipping it.

### Listing cost

The add-on reads an archive with one listing per directory on the way to the data, and one stat per data file for its size. It never tries names that may not exist. On S3, a listing is one `ListObjectsV2` request per 1,000 entries. A stat can add a `HeadObject` request unless Mountpoint has the size cached. Promoting a file reads it once from start to end.

Every 15 minutes the catalog lists only the last two UTC days. The daily full scan lists the whole archive, and the forwarder picks up jobs only after the scan is done. Before you rely on a mounted archive, time a full listing as the Splunk user:

```sh
time find /mnt/edge-archive -name 'events_*' -printf '%s\n' | wc -l
```

This makes the same listings and stats as a full scan. If it takes many minutes, raise `catalog_full_scan_interval`, for example to `604800` (weekly). Older days then pick up late changes, such as files removed by retention, less often.

## Compressed archives

Ingest Actions compresses archive files as the destination's `compression` setting says: `none`, `gzip`, `lz4` or `zstd`, the default. The add-on reads `.gz` and `.gzip` files itself. For `.zst`, `.zstd` and `.lz4` files it runs the forwarder's `zstd` or `lz4` command, so install the one your destinations use on every forwarder with an edge archive:

```sh
dnf install zstd lz4        # RHEL, Rocky, Amazon Linux
apt-get install zstd lz4    # Debian, Ubuntu
```

A scripted input may run with a short `PATH`. If the command is installed elsewhere, set `zstd_command` or `lz4_command` to its absolute path.

Without the command, the forwarder still lists those files in the catalog, but it can't sample or promote them. The **Forwarders** tab shows `zstd missing` next to its status, the forwarder's page says what to install, and a job that needs those files fails before reading anything, with the same message.

## Ingest Actions rules

Promoted events go through the forwarder's ingest pipeline again, **including its Ingest Actions rulesets**. The rulesets are chosen by sourcetype, and promoted events keep their original sourcetype. So without a change, the ruleset that wrote an event to the edge archive writes it to the archive again, and any filter, mask or drop rules apply to it again.

Give every rule that must leave promoted events alone a condition that excludes them. At least the route to the file system or S3 destination needs one. The eval expression is:

```
isnull(promote_job)
```

Ingest Actions rulesets can see `promote_job` on promoted events, so this condition works.

### Example

A ruleset for the `splunkd` sourcetype whose route rule sends events to the file system destination only when they are not promoted. Promoted events keep their existing destination and go to the indexers.

`props.conf`:

```ini
[splunkd]
RULESET-ruleset_wildcard = _rule:ruleset_wildcard:route:eval:revxh5fb
RULESET_DESC-ruleset_wildcard =
```

`transforms.conf`:

```ini
[_rule:ruleset_wildcard:route:eval:revxh5fb]
INGEST_EVAL = 'pd:_destinationKey'=if((isnull(promote_job)), "rfs:filesystem", 'pd:_destinationKey')
STOP_PROCESSING_IF = NOT isnull('pd:_destinationKey') AND 'pd:_destinationKey' != "" AND (isnull('pd:_doRouteClone') OR 'pd:_doRouteClone' == "")
```

In the Ingest Actions UI, this is a **Route to destination** rule with the eval condition `isnull(promote_job)`. Replace `rfs:filesystem` with the name of your own destination.

If the edge archive is written *before* filter or drop rules (a full copy), give those rules the same condition. Otherwise a promotion brings back only what was indexed the first time.

As a safety net, the add-on skips archived events that already carry `promote_job`, so an event written back by mistake is never promoted a second time.

To check a ruleset: promote one hour of a sourcetype from one forwarder, and wait for the next full catalog scan after the job is `completed` (promoted events keep their own time, so they would land in an older day; to scan at once, delete `.catalog.json` in the add-on's `work_dir`). The file count for that day on **Available data** must not have grown.

## Add-on settings

All settings, with defaults and explanations, are in [`TA-promotion_agent/default/promotion_agent.conf`](../TA-promotion_agent/default/promotion_agent.conf), with the spec in [`README/promotion_agent.conf.spec`](../TA-promotion_agent/README/promotion_agent.conf.spec). Put your changes in `local/promotion_agent.conf`. The ones you are most likely to change:

| Setting | Default | What it does |
|---|---|---|
| `fs_root` | | Root of the edge archive: the Ingest Actions file system destination, or the archive in a mounted bucket. |
| `fs_mount` | | Mount point that holds `fs_root`. While it isn't mounted, the add-on reads nothing. Set it for every network or FUSE mount; see [When the mount is down](#when-the-mount-is-down). |
| `max_bytes_per_job` | 50 GiB | Most archive data (as stored, often compressed) a forwarder reads for one job. Over it, the task fails before reading anything. The forwarder reports it in its heartbeat, and the page warns, by forwarder, before a job would exceed it. Forwarders with an add-on before 2.2.0 are assumed to use the default. |
| `min_free_bytes` | 10 GiB | Disk space the add-on always leaves free. Checked before every file and while writing. |
| `max_staged_bytes` | 2 GiB | Most uncompressed data waiting in the staging directory. Above it, the add-on waits for the forwarder to send what is staged before it reads the next file. |
| `staging_stall_seconds` | 1800 | Fail the task if staged data hasn't shrunk for this long while waiting. |
| `file_slack_seconds` | 3600 | Also read files this close to the range, for late-arriving events. |
| `catalog_interval` | 900 | Seconds between catalog refreshes. |
| `catalog_recent_days` | 2 | UTC days, up to today, listed again at each refresh. Older days come from the add-on's cache. `0` lists the whole archive every time. |
| `catalog_full_scan_interval` | 86400 | Seconds between listings of the whole archive. Each one also rewrites every catalog row on the Search Head. |
| `sample_files` | 3 | Newest files per sourcetype to sample. `0` turns sampling off. |
| `sample_lines` | 200 | Events read from each sampled file. |
| `schema_max_depth`, `schema_max_keys`, `schema_max_paths`, `schema_max_path_length` | 8, 50, 500, 200 | Limits for the schema of JSON events: nesting depth, keys per object (a wider object, such as a map keyed by IP or user, shows as `object` and isn't walked), paths per sourcetype and characters per path. |
| `zstd_command`, `lz4_command` | `zstd`, `lz4` | Commands that decompress `.zst`/`.zstd` and `.lz4` files: a name on `PATH` or an absolute path. See [Compressed archives](#compressed-archives). |
| `sh_uri` | | Search Head management URI. Empty on an all-in-one instance. |
| `verify_ssl`, `ca_file` | `true`, | Certificate checks for the Search Head. |

`work_dir` and `staging_dir` must be on the same file system, and `staging_dir` must stay inside `$SPLUNK_HOME/var/spool/splunk`.

## Operating at scale

Ingest Actions writes to each forwarder's own disk or bucket, so every such forwarder runs its own copy of the add-on and promotes from **its own** edge archive.

- **Identity.** Each forwarder reads its server GUID and name and registers itself. Forwarders that never registered are named from indexer metrics by the hourly **Promotion - Forwarder names** search.
- **Targeting.** A job selects all forwarders or a list of GUIDs. Only forwarders that hold matching data take part.
- **Progress.** A job is `running` until every expected forwarder has finished. Forwarders that fail or don't report within 30 minutes make it `incomplete`, with the reason.
- **Catalog size.** The catalog has a row per forwarder, sourcetype and UTC day, so years of data across many sourcetypes reach hundreds of thousands of rows. Between daily full scans a forwarder lists only the newest days and writes only rows that changed, so a quiet archive costs the KV store nothing and a mounted bucket a few listings. The cache behind this is `.catalog.json` in `work_dir`, a few MB per 20,000 days × sourcetypes.
- **Load.** Every forwarder checks the Search Head KV store for jobs once per scripted-input interval (30 seconds). With thousands of forwarders, set `interval = 60` for `[script://./bin/promotion_agent.py]` in the add-on's `local/inputs.conf`.

## Limits and things to know

- **Duplicates.** Promotions go to the *original* index unless a destination index is set. Promoting a range that is still in Splunk indexes those events again; tell them apart with `promote_job`.
- **Destination index.** It must already exist on the indexers. Splunk can't check that from the Search Head, and events for a missing index are dropped or go to `lastChanceIndex`. The index filter still matches the original index.
- **Long ranges and buckets.** Promoted events have old timestamps. Sent to an index that also takes live data, they end up in the same hot buckets as today's events. Those buckets then cover weeks, which slows time-bounded searches and keeps data until the newest event in the bucket ages out. For more than a few days, promote into a destination index used only for promotions, with its own retention (and, if you like, `maxHotSpanSecs = 86400` for one-day buckets). The page warns when a range is longer than three days and no destination index is set.
- **Forwarder load.** Promoted events share the forwarder's pipeline and outputs with live data. A large promotion can delay live events from that forwarder until it has been sent.
- **License.** Promoted data counts against your ingest license.
- **Retention.** Events older than the index's `frozenTimePeriodInSecs` are frozen almost immediately. Events older than `MAX_DAYS_AGO` (10000 days for `stash_hec`) may get their timestamps changed.
- **Input.** The add-on adds no input of its own for promoted events. They go through Splunk's built-in `[batch://$SPLUNK_HOME/var/spool/splunk/...stash_hec]` input, the same one `collect output_format=hec` uses. Don't disable it on the forwarders.
- **Partitions.** Partitions are in UTC. Month and day directories may be zero-padded or not.
- **Field sampling** reads only `_raw` and indexed fields, so search-time fields don't show up as suggestions. The schema comes from JSON events only, from the first `sample_lines` events of the newest `sample_files` files: fields that appear only in older data, or later in a file, aren't in it.

## Troubleshooting

| Symptom | Check |
|---|---|
| A forwarder is **Not registered** or **Not reporting** | `index=_internal source=*promotion_agent.log` on that forwarder: `sh_uri`, the stored token, and that the forwarder can reach the Search Head's management port. |
| A job stays `pending`, then `failed` | No forwarder picked it up within 30 minutes. Check that the forwarders holding the data are **Reporting**. |
| A forwarder's catalog stops updating, it shows **Not reporting**, or its tasks fail with `edge archive not mounted` | The mount at `fs_mount` is down. Check the mount's service on that forwarder, for example `systemctl status edge-archive`. The add-on resumes on its next run after the mount is back. |
| A forwarder shows `zstd missing` or `lz4 missing`, or a task fails with `zstd is not installed on this forwarder` | Install the command on that forwarder, or set `zstd_command` / `lz4_command` to its path. See [Compressed archives](#compressed-archives). |
| A task fails with `zstd: …` or `lz4: …` | That archive file is damaged or cut off. The message names the file. |
| A job ends `incomplete` | The job's message says which forwarders failed or which events are missing. Open the job for progress per forwarder. |
| Indexed count stays below promoted | The app owner may not be able to search the target index, or the destination index doesn't exist on the indexers. |
| The page or the API answers `403` | The user or service account lacks the `promote_data` capability: give it the `promotion_user` role. |
| The page or the API answers `500` or `502` | `index=_internal source=*promotion_api.log` on the Search Head, and `splunkd.log` for the `data_promotion` REST handler. |
| The page still shows the old version after an upgrade | Open `/_bump` on the Search Head. |

## Development

| Path | What it is |
|---|---|
| [`promotion_control/`](../promotion_control) | The Search Head app. Its [REST API](api.md) is in `bin/promotion_api.py`. |
| [`TA-promotion_agent/`](../TA-promotion_agent) | The add-on for the forwarders. |
| [`ui/`](../ui) | Source of the Data Promotion page (React, Splunk UI Toolkit). It is built into `promotion_control/appserver/static/pages/`, which is not committed. |
| [`tests/`](../tests) | Unit tests for the add-on and the REST API. |

### Test

```sh
python3 -m unittest discover -s tests -v     # add-on and REST API
cd ui && npm ci && npm test                  # UI
```

To try the page without Splunk, run `cd ui && npm run harness`, serve `ui/dev/out` and open `/?scheme=light` or `/?scheme=dark`. It uses mock data with 1,500 forwarders and jobs in every state.

### Build and package

```sh
cd ui && npm ci && npm run package           # dist/promotion_control-<version>.spl
cd .. && COPYFILE_DISABLE=1 tar --no-xattrs -czf dist/TA-promotion_agent-<version>.spl TA-promotion_agent
```

Bump the version in both `ui/package.json` and `promotion_control/default/app.conf`. `npm run dev` rebuilds on every change: symlink `promotion_control` into `$SPLUNK_HOME/etc/apps` and reload the page, using `/_bump` to clear Splunk's static cache.

The project was first called *Data Replay* (`replay_control`, `TA-replay_agent`). Releases before 2.0.0 use those names.
