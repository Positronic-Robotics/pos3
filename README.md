# pos3

**PO**sitronic **S3** — Make using S3 as simple as using local files.

`pos3` provides a Pythonic context manager for syncing directories and files with S3. It is designed for data processing pipelines and machine learning workflows where you need to integrate S3 with code that **only understands local files**.

> The main value of `pos3` is enabling you to pass S3 data to **third-party libraries or legacy scripts** that expect local file paths (e.g., `opencv`, `pandas.read_csv`, or model training scripts). Instead of rewriting their I/O logic to support S3, `pos3` transparently bridges the gap.

## Core Concepts

- **Context Manager**: All operations run within a `with pos3.mirror():` block.
    - **Enter**: Initializes the sync environment (threads, cache).
    - **Body**: You explicitly call `pos3.download()` to fetch files and `pos3.upload()` to register outputs.
    - **Exit**: Uploads registered output paths (mirroring local to S3).
- **Lazy & Efficient**: Only transfers files that have changed (based on size/presence).
  An upload also copies a same-size file that changed after the mirror last uploaded it or found it in sync (see [Same-size files](#same-size-files)).
- **Local Paths**: All API calls return a `pathlib.Path` to the local file/directory. If you pass a local path instead of an S3 URL, it is passed through unchanged (no copy).
- **Background Sync**: Can optionally upload changes in the background (e.g., every 60s) for long-running jobs.

## Quick Start

The primary API is the `pos3.mirror()` context manager.

```python
import pos3

# 1. Start the context
with pos3.mirror(cache_root='~/.cache/positronic/s3'):

    # 2. Download Input
    #    - Downloads s3://bucket/data to cache
    #    - Deletes local files that don't exist in S3 (mirroring)
    #    - Returns local Path object
    dataset_path = pos3.download('s3://bucket/data')

    # 3. Sync Output (Resume & Upload)
    #    - Downloads existing checkpoints (to resume)
    #    - Registers path for background uploads
    checkpoints_path = pos3.sync('s3://bucket/ckpt', interval=60, delete_remote=False)

    # 4. Upload Logs (Write-only)
    #    - Creates local directory
    #    - Uploads new files to S3 on exit/interval
    logs_path = pos3.upload('s3://bucket/logs', interval=30)

    # 5. Use standard local file paths
    print(f"Reading from {dataset_path}")      # -> ~/.cache/positronic/s3/bucket/data
    print(f"Writing to {checkpoints_path}")    # -> ~/.cache/positronic/s3/bucket/ckpt
    print(f"Logging to {logs_path}")           # -> ~/.cache/positronic/s3/bucket/logs

    train(dataset_path, checkpoints_path, logs_path)
```

## API Guide

> **Note**: All operational methods (`download`, `upload`, `sync`, `ls`) must be called within an active `pos3.mirror()` context. Calling them outside will raise a `RuntimeError`.

### `pos3.mirror(...)` / `@pos3.with_mirror(...)`

Context manager (or decorator) that activates the sync environment.

**Parameters:**
- `cache_root` (default: `'~/.cache/positronic/s3/'`): Base directory for caching downloaded files.
- `show_progress` (default: `True`): Display tqdm progress bars.
- `max_workers` (default: `10`): Threads for parallel S3 operations.
- `max_upload_bytes_per_second` (default: `None`): The total rate of all uploads in the context, in bytes per second. One limit covers every file worker, every multipart part and every profile, so `max_workers` does not multiply it. `None` uploads at full speed. Downloads are not limited.

**Decorator Example:**

```python
@pos3.with_mirror(cache_root='/tmp/cache')
def main():
    # Only works when called!
    data_path = pos3.download('s3://bucket/data')
    train(data_path)

if __name__ == "__main__":
    main()
```

### `pos3.download(remote, local=None, delete=True, exclude=None)`

Registers a path for download. Ensures local copy matches S3 immediately.
- `remote`: S3 URL (e.g., `s3://bucket/key`) or local path.
- `local`: Explicit local destination. Defaults to standard cache path.
- `delete`: If `True` (default), deletes local files NOT in S3 ("mirror" behavior).
- `exclude`: List of glob patterns to skip.

**Returns**: `pathlib.Path` to the local directory/file.

### `pos3.upload(remote, local=None, interval=300, delete=True, sync_on_error=False, exclude=None, profile=None, overwrite=None)`

Registers a local path for upload. Uploads on exit and optionally in background.
- `remote`: Destination S3 URL.
- `local`: Local source path. Auto-resolved from cache path if `None`.
- `interval`: Seconds between background syncs. `None` for exit-only.
- `delete`: If `True` (default), deletes S3 files NOT present locally.
- `sync_on_error`: If `True`, syncs even if the context exits with an exception.

**Returns**: `pathlib.Path` to the local directory/file.

Pass `overwrite=[".recording-attempts.sqlite", "run_metadata_*.yaml"]` to copy matching files even when the remote size matches. This selection applies to file paths relative to a directory source, or the local basename of a single-file source. Patterns use `PurePosixPath.match`, which matches from the right. A directory name does not select its contents. For example, a local `journal` file matches `"*"` or `"journal"`, even when uploaded to a different remote key. Excluded files remain excluded. Without `overwrite`, a same-size file is copied only as [Same-size files](#same-size-files) says. This option does not change deletion settings. `plan_upload(..., overwrite=...)` reports the same selection without transfers.

#### Same-size files

An upload copies a file that S3 does not have, or has at another size. It also copies a same-size file that changed after the mirror took it to match its object. The mirror keeps a record in memory, for each local file and object:

- After it uploads a file, it records the file's `st_mtime_ns` as its scan read it before the upload. The first listing that starts after the upload ends adds the object's ETag.
- When it first finds a file at the size of its object, it takes the two to match, as the size compare does, and records the file's `st_mtime_ns` and the object's ETag.

A later upload copies the same-size file when its `st_mtime_ns` differs from the record and the listed ETag is the recorded one, or the record has no ETag yet. If the ETag differs, another writer replaced the object, and the upload keeps it. The compare reads local time only against local time and an S3 ETag only against an S3 ETag, so it does not depend on the two clocks. It uses no extra request: the scan and the listing return both values. It reads the ETag as an opaque value, which is not always an MD5 (for example, for a multipart upload).

Limits:
- The record lives in the mirror. A new `mirror()` context starts with no record, so its first upload compares sizes only. A same-size change made before a mirror first finds the file is not seen.
- A change that keeps the file's size and `st_mtime_ns` is not seen.
- If another writer replaces the object before the first listing after the upload, the mirror takes that object as its own upload.
- After another writer replaces an object, the mirror keeps it for each later same-size change of the file. A change of size, or a new mirror, ends this.
- `plan_upload` reads the record and does not change it. A download compares sizes only.

### `pos3.sync(remote, local=None, interval=300, delete_local=True, delete_remote=True, sync_on_error=False, exclude=None, profile=None, overwrite=None, upload_exclude=None)`

Bi-directional helper. Performs `download()` then registers `upload()`. Useful for jobs that work on existing files, like when you resume training from a checkpoint.
- `delete_local`: Cleanup local files during download.
- `delete_remote`: Cleanup remote files during upload. carefully consider setting to `False` when resuming jobs to avoid deleting history.
- `overwrite`: Select local files for forced upload using directory-relative paths or a single-file basename. The initial download still compares sizes. Existing same-size local files stay local and can replace remote bytes on upload. Use a fresh local root when the remote contents must be authoritative.
- `upload_exclude`: Override exclusions for uploads only. `None` uses `exclude` for both directions. An empty list clears upload exclusions. The initial download always uses `exclude`. With `delete_remote=True`, remote objects matched by `exclude` but not by `upload_exclude` are deleted unless a local file exists at that path. Use `delete_remote=False` to preserve remote objects when narrowing or clearing upload exclusions.

Use `upload_exclude=[".unfinished"]` with `delete_remote=False` to download existing recording markers while withholding new open markers from periodic uploads. After recording and the first mirror context have stopped, a one-shot `upload` in a new `mirror()` context can include markers that remain. Set `delete=False` on this upload to preserve remote objects absent locally.

```python
with pos3.mirror():
    local = pos3.sync(remote, local, delete_remote=False, upload_exclude=[".unfinished"])
    # Run and stop recording before leaving this context.

with pos3.mirror():
    pos3.upload(remote, local, interval=None, delete=False)
```

**Returns**: `pathlib.Path` to the local directory/file.

### `pos3.ls(prefix, recursive=False)`

Lists files/objects in a directory or S3 prefix.
- `prefix`: S3 URL or local path.
- `recursive`: List subdirectories if `True`.

**Returns**: List of full S3 URLs or local paths.

## CLI

`pos3` ships a small command-line interface for the most common one-shot
operations. After `uv pip install pos3` (or `pip install pos3`), `pos3` is on
your `$PATH`:

```bash
# List objects (one full s3:// URL per line on stdout)
pos3 ls s3://bucket/dataset/
pos3 ls -r s3://bucket/dataset/

# Download an S3 prefix or object into the cache (or a custom --local path).
# Only the resulting local path is written to stdout — progress and logs go
# to stderr — so it's safe to capture in a shell variable:
data_dir=$(pos3 download s3://bucket/dataset/)

# One-shot upload. Source defaults to the same cache path `pos3 download`
# would have produced; --local overrides. Errors if the source doesn't exist.
pos3 upload s3://bucket/results/ --local ./out/

# Preview what download/upload would do, without touching anything.
pos3 download -n s3://bucket/dataset/ --local ./data/ --delete
pos3 upload -n s3://bucket/results/ --local ./out/
```

All three subcommands accept `--profile NAME`. The URL form
`s3://<profile>@bucket/...` takes precedence over `--profile` on conflict
(matching the Python API).

`--delete` defaults to **OFF** for both `download` and `upload`, even though
the Python API defaults to `True`. CLI defaults are conservative for
interactive shell use; pass `--delete` explicitly to mirror file removals.

`-n` / `--dry-run` is accepted on `download` and `upload` (not `ls`). It
prints per-file plan lines to stdout in `aws s3 sync --dryrun` style and
performs no transfers, no deletes, and no local directory creation.

The same plan is available from Python via `pos3.plan_download` and
`pos3.plan_upload`, each returning a `pos3.TransferPlan` with
`to_copy: list[tuple[str, str]]` and `to_delete: list[str]`:

```python
with pos3.mirror():
    plan = pos3.plan_download("s3://bucket/dataset/", local="./data/")
    for src, dst in plan.to_copy:
        print(f"would download {src} → {dst}")
```

`download` and `upload` require an `s3://` URL; non-S3 inputs are rejected
with a non-zero exit. `ls` still accepts both `s3://` prefixes and local
paths, matching the Python API.

The CLI is one-shot only — no background sync, no `pos3 sync` subcommand.
Use the Python `pos3.mirror()` context manager when you need an interval-based
loop or bi-directional sync over a job's lifetime.

## Comparison with Libraries

Why use `pos3` instead of other Python libraries?

| Feature | `pos3` | `boto3` | `s3fs` / `fsspec` |
| :--- | :--- | :--- | :--- |
| **Abstraction Level** | **High** (Context Manager) | **Low** (API Client) | **Medium** (File System) |
| **Sync Logic** | **Built-in** (Differential) | Manual Implementation | `put`/`get` (Recursive) |
| **Lifecycle** | **Automated** (Open/Close) | Manual | Manual |
| **Background Upload** | **Yes** (Non-blocking) | Manual Threading | No (Blocking) |
| **Local I/O Speed** | **Native** (SSD) | Native | Network Bound (Virtual FS) |
| **Use Case** | **ML / Pipelines / 3rd Party Code** | App Development | DataFrames / Interactive |

- **vs `boto3`**: `boto3` is the raw AWS SDK. `pos3` wraps it to provide "mirroring" logic, threading, and diffing out of the box.
- **vs `s3fs`**: `s3fs` treats S3 as a filesystem. `pos3` treats S3 as a persistence layer for your high-speed local storage, ensuring you always get native IO performance.

## Advanced Features

### Profiles

Profiles enable accessing multiple S3-compatible endpoints simultaneously within the same context. This is useful when your workflow combines data from different sources:

```python
import pos3
from pos3 import Profile

# Register profiles for different endpoints
pos3.register_profile('nebius-public',
    endpoint='https://storage.eu-north1.nebius.cloud',
    public=True  # anonymous access, no credentials needed
)
pos3.register_profile('minio-local',
    endpoint='http://localhost:9000',
    region='us-east-1'
)

# Use multiple profiles in the same context
with pos3.mirror():
    # Download public dataset from Nebius
    dataset = pos3.download('s3://public-data/dataset/', profile='nebius-public')

    # Download private config from local MinIO
    config = pos3.download('s3://private/config/', profile='minio-local')

    # Upload results to AWS (default boto3 credentials)
    results = pos3.upload('s3://my-aws-bucket/results/')

    train(dataset, config, results)

# You can also use inline Profile objects without registration
custom = Profile(local_name='custom', endpoint='https://custom.example.com', public=True)
with pos3.mirror():
    data = pos3.download('s3://bucket/path', profile=custom)

# Or set a default profile for the entire context
with pos3.mirror(default_profile='nebius-public'):
    data = pos3.download('s3://bucket/path')  # uses nebius-public
```

Each profile has a `local_name` used in the cache path to keep files from different endpoints separate. When registering profiles, `local_name` defaults to the profile name. The default AWS profile uses `_` as its local name.

#### Explicit profile selection in the URL

For CLI tools where the S3 path is the only thing the user controls, a profile
can be selected directly in the URL using the userinfo slot:

```bash
some-pos3-cli --dataset.path=s3://acme@bucket/dataset/
```

- The scheme stays `s3://`, so the URL still parses with standard tooling.
- pos3 extracts the profile name, resolves it, and strips it before talking to
  boto3 — no changes are needed in consuming tools.
- A profile in the URL **takes precedence** over an explicit `profile=`
  argument.
- An unknown profile is a **hard error** — there is no silent fallback to the
  default credential chain.
- No userinfo means the behavior is unchanged (boto3 default chain or the
  context default profile).

#### Local profile registry

pos3 auto-loads named profiles from `~/.config/pos3/profiles.toml` (override
the location with the `POS3_PROFILES_FILE` environment variable, or use
`XDG_CONFIG_HOME`). This lets a recipient run any pos3-powered CLI against a
custom S3-compatible endpoint with isolated credentials — no env vars, no code,
no collision with their own AWS setup:

```toml
[profiles.acme]
endpoint = "https://s3.example-provider.com"
region   = "us-east-1"
# Optional: secret kept in a separate file (AWS-style INI).
credentials_file = "~/.config/pos3/acme.creds"
```

```ini
# ~/.config/pos3/acme.creds
[acme]
aws_access_key_id = AKIA...
aws_secret_access_key = ...
# aws_session_token = ...   # optional
```

The non-secret config (endpoint/region) is safe to share or commit; the
credentials file is the only secret and lives outside code. Each profile builds
its **own isolated `boto3.Session`**, so it never reads or mutates the user's
ambient AWS configuration in either direction. Programmatically registered
profiles take precedence over registry entries of the same name.
