[agent]
backend = filesystem
* The only backend. backend = s3 was removed in 3.0.0 and stops the agent with an error:
  mount the bucket read-only and point fs_root at it.
fs_root = <path>
* Root of the edge archive (Ingest Actions layout), on a local disk or a mount.
fs_mount = <path>
* Optional. Mount point that holds fs_root (fs_root itself or a parent directory). When
  set and not mounted, the agent reads nothing: catalog publishes are skipped and job tasks
  fail. Set it for every network or FUSE mount.
work_dir = <path>
staging_dir = <path>
* Must be inside $SPLUNK_HOME/var/spool/splunk (Splunk's built-in stash_hec input) and on
  the same filesystem as work_dir.
file_slack_seconds = <integer>
max_bytes_per_job = <integer>
* Most bytes of edge archive files (as stored) one agent reads for one job.
min_free_bytes = <integer>
* Free disk space always left on the work / staging file system. Checked before every file
  and every 64 MiB written.
max_staged_bytes = <integer>
* Before staging the next file, wait while more than this many bytes are staged and not yet
  read by the stash_hec input (all jobs together).
staging_stall_seconds = <integer>
* Fail the task if staged data has not shrunk for this long while waiting.
staging_poll_seconds = <integer>
catalog_interval = <integer>
catalog_recent_days = <integer>
* UTC days, up to today, listed again at each catalog publish; older days come from the
  cache in work_dir/.catalog.json. 0 lists the whole archive every time.
catalog_full_scan_interval = <integer>
* Seconds between listings of the whole archive, which also rewrite every catalog row.
sample_files = <integer>
* Newest files per sourcetype whose first events are sampled with each catalog publish.
  0 turns field sampling off.
sample_lines = <integer>
sample_max_values = <integer>
schema_max_depth = <integer>
* Deepest nesting of a JSON field path in the schema sample. Deeper values show as their
  container's type, marked not expanded.
schema_max_keys = <integer>
* An object with more keys than this (often a map keyed by data, such as IPs) is shown
  as "object" and not walked.
schema_max_paths = <integer>
* Most field paths per sourcetype in the schema sample.
schema_max_path_length = <integer>
* Longer field paths are left out of the schema sample.
zstd_command = <string>
* Command name on PATH, or an absolute path. Needed only when the archive holds .zst /
  .zstd files. When missing, those files are listed but can't be sampled or promoted,
  and the page says so.
lz4_command = <string>
* As zstd_command, for .lz4 files.
tag_events = <boolean>
heartbeat_interval = <integer>
task_retention_days = <integer>
log_level = <DEBUG|INFO|WARNING|ERROR>

[control]
sh_uri = <uri>
app = <string>
verify_ssl = <boolean>
ca_file = <path>
local_uri = <uri>
credential_realm = <string>
credential_name = <string>
request_timeout = <integer>
