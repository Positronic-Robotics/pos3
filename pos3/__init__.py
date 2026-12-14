"""Global S3 mirror API with dynamic registration."""

from __future__ import annotations

import logging
import shutil
import threading
import time
from collections.abc import Callable, Iterable, Iterator
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass, field
from functools import wraps
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import urlparse

from botocore.exceptions import ClientError
from tqdm import tqdm

from .profiles import _PROFILES as _PROFILES  # re-exported for tests/back-compat
from .profiles import (
    Profile,
    _create_s3_client,
    _resolve_profile,
    _url_profile,
    register_profile,
)
from .rate_limit import ByteRateLimiter

logger = logging.getLogger(__name__)


class _NullTqdm(nullcontext):
    def update(self, *_args: Any, **_kwargs: Any) -> None:  # pragma: no cover - trivial
        pass

    def __enter__(self) -> _NullTqdm:
        return self


def _parse_s3_url(s3_url: str) -> tuple[str, str]:
    parsed = urlparse(s3_url)
    if parsed.scheme != "s3":
        raise ValueError(f"Not an S3 URL: {s3_url}")
    netloc = parsed.netloc
    if "@" in netloc:
        # Drop the explicit profile selector from the userinfo slot; it is a
        # routing hint, not part of the bucket identity.
        netloc = netloc.rsplit("@", 1)[1]
    return netloc, parsed.path.lstrip("/")


def _normalize_s3_url(s3_url: str) -> str:
    bucket, key = _parse_s3_url(s3_url)
    key = key.strip("/")
    return f"s3://{bucket}/{key}" if key else f"s3://{bucket}"


def _is_s3_path(path: str) -> bool:
    return path.startswith("s3://")


def _s3_paths_conflict(left: str, right: str) -> bool:
    left_norm = left.rstrip("/")
    right_norm = right.rstrip("/")
    if left_norm == right_norm:
        return True
    return left_norm.startswith(right_norm + "/") or right_norm.startswith(left_norm + "/")


def _make_s3_key(prefix: str, info: FileInfo) -> str:
    """Build the canonical S3 key from a prefix and FileInfo, including trailing '/' for directories."""
    if info.relative_path:
        key = prefix + "/" + info.relative_path if prefix else info.relative_path
    else:
        key = prefix
    if info.is_dir and not key.endswith("/"):
        key += "/"
    return key


class TransferError(Exception):
    """Raised when one or more S3 transfer or delete workers failed.

    ``failures`` carries the per-worker exceptions; the message names the
    operation (Download / Upload / Delete) and the failure count.
    """

    def __init__(self, operation: str, failures: list[BaseException]):
        super().__init__(f"{operation}: {len(failures)} worker(s) failed: {failures[0]}")
        self.operation = operation
        self.failures = failures


@dataclass(frozen=True)
class TransferPlan:
    """The set of operations a download/upload *would* perform, if executed.

    Returned by :meth:`_Mirror.plan_download` and :meth:`_Mirror.plan_upload`.

    ``to_copy`` is a list of ``(source, destination)`` pairs as strings —
    each pair is one ``s3://bucket/key`` URL and one local filesystem path,
    direction depending on whether the plan is for download or upload.
    ``to_delete`` is a list of destination URLs / paths that ``delete=True``
    on the corresponding call would remove. Directory-only entries from
    the underlying scan are filtered out so the plan only reflects file
    operations.
    """

    to_copy: list[tuple[str, str]]
    to_delete: list[str]


def _process_futures(futures, operation: str) -> None:
    """Drain ``futures`` and raise :class:`TransferError` if any worker failed.

    Drains all futures before raising, so a 1-of-N failure does not cancel
    the rest of the batch (preserves best-effort completion). Callers that
    need to keep going across failures wrap this in ``try / except`` — the
    only such caller today is :meth:`_Mirror._background_worker`, which
    treats interval syncs as retry-next-tick.
    """
    failures: list[BaseException] = []
    for future in futures:
        try:
            future.result()
        except Exception as exc:
            logger.error("%s failed: %s", operation, exc)
            failures.append(exc)
    if failures:
        raise TransferError(operation, failures)


@dataclass(frozen=True)
class FileInfo:
    """Represents a file or directory with metadata for sync operations."""

    relative_path: str  # Relative path from root (empty string for root file/dir)
    size: int  # File size in bytes, 0 for directories
    is_dir: bool  # True if this represents a directory
    mtime_ns: int | None = None  # st_mtime_ns of a local file; None for an S3 object or a directory
    etag: str | None = None  # ETag of an S3 object, where the store lists one; None for a local file or a directory


def _scan_local(path: Path) -> Iterator[FileInfo]:
    if not path.exists():
        return

    base = path
    stack = [path]
    # path => relative
    while stack:
        p = stack.pop()
        if p.is_symlink():
            continue

        relative = p.relative_to(base).as_posix() if p != base else ""
        if p.is_dir():
            # Always yield directories, including the root (relative_path='')
            yield FileInfo(relative_path=relative, size=0, is_dir=True)
            stack.extend(p.iterdir())
        else:
            stat = p.stat()
            yield FileInfo(relative_path=relative, size=stat.st_size, is_dir=False, mtime_ns=stat.st_mtime_ns)


def _filter_fileinfo(fileinfo_iter: Iterator[FileInfo], exclude: list[str] | None) -> Iterator[FileInfo]:
    """
    Filter FileInfo objects based on glob patterns.

    Args:
        fileinfo_iter: Iterator of FileInfo objects to filter
        exclude: List of glob patterns to exclude (supports *, **, ?, [...])

    Yields:
        FileInfo objects that don't match any exclude patterns
    """
    if not exclude:
        yield from fileinfo_iter
        return
    excluded_dirs: set[str] = set()

    for info in fileinfo_iter:
        # Skip if any parent directory was excluded
        if any(info.relative_path == ed or info.relative_path.startswith(ed + "/") for ed in excluded_dirs):
            continue

        # Check if this path matches any exclude pattern
        path = PurePosixPath(info.relative_path) if info.relative_path else PurePosixPath(".")
        if any(path.match(pattern) for pattern in exclude):
            if info.is_dir:
                excluded_dirs.add(info.relative_path)
        else:
            yield info


def _compute_sync_diff(
    source: Iterator[FileInfo],
    target: Iterator[FileInfo],
    overwrite: list[str] | None = None,
    *,
    source_name: str = ".",
    rewritten: Callable[[FileInfo, FileInfo], bool] | None = None,
) -> tuple[list[FileInfo], list[FileInfo]]:
    """A same-size source file is copied where `overwrite` selects it or `rewritten(source, target)` holds."""
    source_map: dict[str, FileInfo] = {info.relative_path: info for info in source}
    target_map: dict[str, FileInfo] = {info.relative_path: info for info in target}

    to_copy, to_delete = [], []

    for relative_path, source_info in source_map.items():
        target_info = target_map.get(relative_path)

        if target_info is None:
            to_copy.append(source_info)
        elif source_info.is_dir != target_info.is_dir:
            to_delete.append(target_info)
            to_copy.append(source_info)
        elif not source_info.is_dir and (
            source_info.size != target_info.size
            or any(PurePosixPath(relative_path or source_name).match(pattern) for pattern in overwrite or [])
            or (rewritten is not None and rewritten(source_info, target_info))
        ):
            to_copy.append(source_info)

    for relative_path, target_info in target_map.items():
        if relative_path not in source_map:
            to_delete.append(target_info)

    return to_copy, to_delete


@dataclass(frozen=True)
class _InSync:
    """A local file and its S3 object as they were when the mirror last took them to hold the same bytes."""

    mtime_ns: int  # st_mtime_ns of the file
    etag: str | None  # ETag of the object; None until a listing after the upload shows it, or where S3 lists none
    uploaded_ns: int | None = None  # time.monotonic_ns() at the end of the upload; None for a pair found in sync

    def awaits_etag_from(self, listing_started_ns: int) -> bool:
        """Whether this upload has no ETag yet and ended before the listing that started at `listing_started_ns`.

        A listing that started before the upload ended can show the object that the upload replaced.
        """
        return self.etag is None and self.uploaded_ns is not None and self.uploaded_ns < listing_started_ns


@dataclass
class _Options:
    cache_root: str = "~/.cache/positronic/s3/"
    show_progress: bool = True
    max_workers: int = 10
    default_profile: Profile | None = None
    max_upload_bytes_per_second: float | None = None

    def cache_path_for(self, remote: str, profile: Profile | None = None) -> Path:
        bucket, key = _parse_s3_url(remote)
        cache_root = Path(self.cache_root).expanduser().resolve()
        local_name = profile.local_name if profile else "_"
        return cache_root / local_name / bucket / key


@dataclass
class _DownloadRegistration:
    remote: str
    local_path: Path
    delete: bool
    exclude: list[str] | None
    profile: Profile | None = None
    ready: threading.Event = field(default_factory=threading.Event)
    error: Exception | None = None

    def __eq__(self, other):
        if not isinstance(other, _DownloadRegistration):
            return False
        return (
            self.remote == other.remote
            and self.local_path == other.local_path
            and self.delete == other.delete
            and self.exclude == other.exclude
            and self.profile == other.profile
        )


@dataclass
class _UploadRegistration:
    remote: str  # normalized form — used as the registration / dedup key
    local_path: Path
    interval: int | None
    delete: bool
    sync_on_error: bool
    exclude: list[str] | None
    profile: Profile | None = None
    overwrite: list[str] | None = None
    last_sync: float = 0.0
    # The user's original URL, preserving trailing-slash intent. _sync_uploads
    # parses it raw so `s3://bucket/data/` skips head_object('data') in
    # _list_s3_objects and scans the directory as the user meant. NOT
    # compared in __eq__ — only the normalized form determines identity.
    raw_remote: str = ""

    def __eq__(self, other):
        if not isinstance(other, _UploadRegistration):
            return False
        return (
            self.remote == other.remote
            and self.local_path == other.local_path
            and self.interval == other.interval
            and self.delete == other.delete
            and self.sync_on_error == other.sync_on_error
            and self.exclude == other.exclude
            and self.profile == other.profile
            and self.overwrite == other.overwrite
        )


_ACTIVE_MIRROR: ContextVar[_Mirror | None] = ContextVar("_ACTIVE_MIRROR", default=None)
_GLOBAL_MIRROR_LOCK = threading.RLock()
_GLOBAL_ACTIVE_MIRROR: _Mirror | None = None


class _Mirror:
    def __init__(self, options: _Options):
        self.options = options
        # cache_root is resolved eagerly but NOT created — the per-file
        # workers (_put_locally) mkdir the leaf directory on demand. Keeping
        # the constructor side-effect free lets dry-run / planning paths
        # construct a Mirror without mutating the filesystem.
        self.cache_root = Path(self.options.cache_root).expanduser().resolve()

        self._default_profile = options.default_profile
        self._clients: dict[Profile | None, Any] = {}

        self._downloads: dict[tuple[str, Profile | None], _DownloadRegistration] = {}
        self._uploads: dict[tuple[str, Profile | None], _UploadRegistration] = {}
        self._lock = threading.RLock()
        # By (local file, profile, bucket, key): the pair as it was when the mirror last took it to match.
        self._in_sync: dict[tuple[Path, Profile | None, str, str], _InSync] = {}
        self._in_sync_lock = threading.Lock()
        # One upload sync at a time: the stop's 60 s join can return while a capped background sync still runs.
        self._sync_lock = threading.Lock()
        self._upload_limiter = (
            ByteRateLimiter(options.max_upload_bytes_per_second)
            if options.max_upload_bytes_per_second is not None
            else None
        )

        self._stop_event: threading.Event | None = None
        self._sync_thread: threading.Thread | None = None

    def _effective_profile(self, profile: str | Profile | None, remote: str | None = None) -> Profile | None:
        """Resolve the effective profile for an operation.

        An explicit profile in the S3 URL userinfo slot
        (`s3://<profile>@bucket/key`) takes precedence over the `profile=`
        argument. Falls back to the context default when nothing is specified.
        """
        if remote is not None and _is_s3_path(remote):
            url_profile = _url_profile(remote)
            if url_profile is not None:
                profile = url_profile
        resolved = _resolve_profile(profile)
        return resolved if resolved is not None else self._default_profile

    def _get_client(self, profile: Profile | None = None) -> Any:
        """Get or create S3 client for the given profile."""
        effective_profile = profile if profile is not None else self._default_profile
        if effective_profile not in self._clients:
            self._clients[effective_profile] = _create_s3_client(effective_profile)
        return self._clients[effective_profile]

    @property
    def running(self) -> bool:
        return self._stop_event is not None

    def start(self) -> None:
        if not self.running:
            self._stop_event = threading.Event()

    def stop(self, had_error: bool = False) -> None:
        if self.running:
            self._stop_event.set()

            if self._sync_thread:
                self._sync_thread.join(timeout=60)
                self._sync_thread = None
            self._final_sync(had_error=had_error)
            self._stop_event = None

    def download(
        self,
        remote: str,
        local: str | Path | None,
        delete: bool,
        exclude: list[str] | None = None,
        profile: str | Profile | None = None,
    ) -> Path:
        """
        Register (and perform if needed) a download from a remote S3 bucket path to a local directory or file.

        Args:
            remote (str): Source S3 URL (e.g., "s3://bucket/key/prefix") or local path.
                If a local path is provided, it is validated and returned directly.
            local (str | Path | None): Local directory or file destination. If None, uses cache path from options.
            delete (bool): If True, deletes local files not present in S3.
            exclude (list[str] | None): List of glob patterns to exclude from download.
            profile: S3 profile name or Profile config for custom endpoints.

        Returns:
            Path: The canonical local path associated with this download registration.

        Raises:
            FileNotFoundError: If remote is a local path that does not exist.
            ValueError: If download registration conflicts with an existing download or upload or parameters differ.
            TransferError: If any object failed to download (was previously logged and swallowed).
        """
        effective_profile = self._effective_profile(profile, remote)

        if not _is_s3_path(remote):
            path = Path(remote).expanduser().resolve()
            return path

        normalized = _normalize_s3_url(remote)
        local_path = (
            self.options.cache_path_for(remote, effective_profile)
            if local is None
            else Path(local).expanduser().resolve()
        )
        new_registration = _DownloadRegistration(
            remote=normalized, local_path=local_path, delete=delete, exclude=exclude, profile=effective_profile
        )

        with self._lock:
            reg_key = (normalized, effective_profile)
            existing = self._downloads.get(reg_key)
            if existing:
                if existing != new_registration:
                    raise ValueError(f"Download for '{normalized}' already registered with different parameters")
                registration = existing
                need_download = False
            else:
                self._check_download_conflicts(normalized, effective_profile)
                self._downloads[reg_key] = new_registration
                registration = new_registration
                need_download = True

        if need_download:
            try:
                # Pass the raw URL — _perform_download preserves trailing
                # slashes for scanning while normalizing for output keys.
                self._perform_download(remote, local_path, delete, exclude, effective_profile)
            except Exception as exc:
                registration.error = exc
                registration.ready.set()
                with self._lock:
                    self._downloads.pop(reg_key, None)
                raise
            else:
                registration.ready.set()
        else:
            registration.ready.wait()
            if registration.error is not None:
                raise registration.error

        return local_path

    def upload(
        self,
        remote,
        local,
        interval,
        delete,
        sync_on_error,
        exclude: list[str] | None = None,
        profile: str | Profile | None = None,
        overwrite: list[str] | None = None,
    ) -> Path:
        """
        Register (and perform if needed) an upload from a local directory or file to a remote S3 bucket path.

        Args:
            remote (str): Destination S3 URL (e.g., "s3://bucket/key/prefix")
            local (str | Path | None): Local directory or file to upload. If None, determines default from options.
            interval (int | None): If set, enables periodic background uploads (seconds between syncs).
            delete (bool): If True, deletes remote files not present locally.
            sync_on_error (bool): If True, attempts to sync files even when encountering errors.
            exclude (list[str] | None): List of glob patterns to exclude from upload.
            profile: S3 profile name or Profile config for custom endpoints.

        Returns:
            Path: The canonical local path associated with this upload registration.

        Raises:
            ValueError: If upload registration conflicts with an existing download or upload or parameters differ.
            TransferError: Raised from the mirror context exit (or background sync) if any object failed to upload
                or delete (was previously logged and swallowed).
        """
        effective_profile = self._effective_profile(profile, remote)

        if not _is_s3_path(remote):
            path = Path(remote).expanduser().resolve()
            path.mkdir(parents=True, exist_ok=True)
            return path

        normalized = _normalize_s3_url(remote)
        local_path = (
            self.options.cache_path_for(remote, effective_profile)
            if local is None
            else Path(local).expanduser().resolve()
        )

        new_registration = _UploadRegistration(
            remote=normalized,
            local_path=local_path,
            interval=interval,
            delete=delete,
            sync_on_error=sync_on_error,
            exclude=exclude,
            profile=effective_profile,
            last_sync=0,
            raw_remote=remote,
            overwrite=None if overwrite is None else list(overwrite),
        )

        with self._lock:
            reg_key = (normalized, effective_profile)
            existing = self._uploads.get(reg_key)
            if existing:
                if existing != new_registration:
                    raise ValueError(f"Upload for '{normalized}' already registered with different parameters")
                return existing.local_path

            self._check_upload_conflicts(new_registration)
            self._uploads[reg_key] = new_registration
            if interval is not None:
                self._ensure_background_thread_unlocked()

        return local_path

    def plan_download(
        self,
        remote: str,
        local: str | Path | None = None,
        exclude: list[str] | None = None,
        profile: str | Profile | None = None,
    ) -> TransferPlan:
        """Compute the :class:`TransferPlan` ``download()`` would execute.

        Reads from S3 and the local filesystem but performs no transfers,
        no deletes, and no directory creation. Raises ``ValueError`` if
        ``remote`` is not an ``s3://`` URL.
        """
        if not _is_s3_path(remote):
            raise ValueError(f"plan_download requires an s3:// URL, got: {remote}")
        effective_profile = self._effective_profile(profile, remote)
        local_path = (
            self.options.cache_path_for(remote, effective_profile)
            if local is None
            else Path(local).expanduser().resolve()
        )
        # Two prefixes on purpose: the raw one preserves the user's
        # trailing-slash intent so _list_s3_objects skips its exact-key
        # head_object probe (matters when both `data` and `data/...` exist);
        # the normalized one feeds _make_s3_key so reconstructed output keys
        # don't get a double slash. _scan_s3 strips len(scan_prefix) then
        # lstrip("/"), so the same FileInfo.relative_path drops out either
        # way.
        scan_bucket, scan_prefix = _parse_s3_url(remote)
        bucket, out_prefix = _parse_s3_url(_normalize_s3_url(remote))
        to_copy, to_delete = _compute_sync_diff(
            _filter_fileinfo(self._scan_s3(scan_bucket, scan_prefix, effective_profile), exclude),
            _filter_fileinfo(_scan_local(local_path), exclude),
        )
        copies: list[tuple[str, str]] = []
        for info in to_copy:
            if info.is_dir:
                continue
            s3_key = _make_s3_key(out_prefix, info)
            dst = local_path / info.relative_path if info.relative_path else local_path
            copies.append((f"s3://{bucket}/{s3_key}", str(dst)))
        deletes: list[str] = []
        for info in to_delete:
            if info.is_dir:
                continue
            target = local_path / info.relative_path if info.relative_path else local_path
            deletes.append(str(target))
        return TransferPlan(to_copy=copies, to_delete=deletes)

    def plan_upload(
        self,
        remote: str,
        local: str | Path | None = None,
        exclude: list[str] | None = None,
        profile: str | Profile | None = None,
        overwrite: list[str] | None = None,
    ) -> TransferPlan:
        """Compute the :class:`TransferPlan` ``upload()`` would execute.

        Reads from S3 and the local filesystem but performs no transfers,
        no deletes, and no directory creation. Raises ``ValueError`` if
        ``remote`` is not an ``s3://`` URL. A missing local source yields
        an empty ``to_copy``.
        """
        if not _is_s3_path(remote):
            raise ValueError(f"plan_upload requires an s3:// URL, got: {remote}")
        effective_profile = self._effective_profile(profile, remote)
        source = (
            self.options.cache_path_for(remote, effective_profile)
            if local is None
            else Path(local).expanduser().resolve()
        )
        # Mirror real upload() behavior: _sync_uploads skips any registration
        # whose local_path does not exist (does nothing — not even deletes).
        # Without this short-circuit, _scan_local yields nothing while
        # _scan_s3 yields remote objects, so _compute_sync_diff would
        # falsely report every remote object as "would delete" — a plan the
        # real call would never execute.
        if not source.exists():
            return TransferPlan(to_copy=[], to_delete=[])
        # Two prefixes on purpose — see plan_download for the rationale. The
        # raw prefix preserves trailing-slash intent for the S3 scan; the
        # normalized one builds collision-free output keys.
        scan_bucket, scan_prefix = _parse_s3_url(remote)
        bucket, out_prefix = _parse_s3_url(_normalize_s3_url(remote))
        to_copy, to_delete = _compute_sync_diff(
            _filter_fileinfo(_scan_local(source), exclude),
            _filter_fileinfo(self._scan_s3(scan_bucket, scan_prefix, effective_profile), exclude),
            overwrite=overwrite,
            source_name=source.name,
            rewritten=self._rewritten(source, effective_profile, bucket, out_prefix, listing_started_ns=None),
        )
        copies: list[tuple[str, str]] = []
        for info in to_copy:
            if info.is_dir:
                continue
            s3_key = _make_s3_key(out_prefix, info)
            src = source / info.relative_path if info.relative_path else source
            copies.append((str(src), f"s3://{bucket}/{s3_key}"))
        deletes: list[str] = []
        for info in to_delete:
            if info.is_dir:
                continue
            s3_key = _make_s3_key(out_prefix, info)
            deletes.append(f"s3://{bucket}/{s3_key}")
        return TransferPlan(to_copy=copies, to_delete=deletes)

    def sync(
        self,
        remote: str,
        local: str | Path | None,
        interval: int | None,
        delete_local: bool,
        delete_remote: bool,
        sync_on_error: bool,
        exclude: list[str] | None = None,
        profile: str | Profile | None = None,
        overwrite: list[str] | None = None,
        upload_exclude: list[str] | None = None,
    ) -> Path:
        # Let download() and upload() handle profile resolution and normalization
        local_path = self.download(remote, local, delete_local, exclude, profile)
        if not _is_s3_path(remote):
            return local_path

        normalized = _normalize_s3_url(remote)
        effective_profile = self._effective_profile(profile, remote)
        # Unregister the download to allow upload registration for the same remote
        self._downloads.pop((normalized, effective_profile), None)
        return self.upload(
            remote,
            local_path,
            interval,
            delete_remote,
            sync_on_error,
            exclude if upload_exclude is None else upload_exclude,
            profile,
            overwrite,
        )

    def ls(self, prefix: str, recursive: bool = False, profile: str | Profile | None = None) -> list[str]:
        """Lists objects under the given prefix, working for both local directories and S3 prefixes."""
        effective_profile = self._effective_profile(profile, prefix)

        if _is_s3_path(prefix):
            # Use _parse_s3_url directly, NOT _normalize_s3_url: the latter
            # strips trailing slashes, but `s3://bucket/data/` vs
            # `s3://bucket/data` carries user intent here — the trailing
            # slash means "treat as a directory prefix". _list_s3_objects
            # respects that ("if key and not key.endswith('/')") so we
            # preserve it. Otherwise a key collision (an exact object named
            # `data` plus a `data/` directory) would silently hide the
            # directory contents.
            bucket, key = _parse_s3_url(prefix)
            # Don't force a trailing "/" here. _list_s3_objects probes the
            # key as an exact object first (via head_object) and only falls
            # back to directory listing with a trailing "/" on 404. Forcing
            # the slash here suppresses the exact-key probe, so
            # `pos3 ls s3://bucket/results.json` would return nothing for an
            # existing object. The "droid/recovery" vs "droid/recovery_towels"
            # spurious-prefix case is already covered there.
            items = []
            for info in self._scan_s3(bucket, key, effective_profile):
                if not info.relative_path:
                    # Empty relative_path means either the root directory
                    # marker (skip) or that ``key`` was the exact object key
                    # — yield the input URL as a single-line result.
                    if not info.is_dir:
                        items.append(f"s3://{bucket}/{key}")
                    continue
                # Skip nested items if not recursive
                if not recursive and "/" in info.relative_path:
                    continue
                # Reconstruct the full S3 key
                if key:
                    s3_key = key.rstrip("/") + "/" + info.relative_path
                else:
                    s3_key = info.relative_path
                items.append(f"s3://{bucket}/{s3_key}")
            return items
        else:
            display_path = Path(prefix).expanduser()
            scan_path = display_path.resolve()
            items = []
            for info in _scan_local(scan_path):
                if info.relative_path:
                    # Skip nested items if not recursive
                    if not recursive and "/" in info.relative_path:
                        continue
                    items.append(str(display_path.joinpath(Path(info.relative_path))))
            return items

    def _check_download_conflicts(self, candidate: str, profile: Profile | None) -> None:
        for (upload_remote, upload_profile), _reg in self._uploads.items():
            if upload_profile == profile and _s3_paths_conflict(candidate, upload_remote):
                raise ValueError(f"Conflict: download '{candidate}' overlaps with upload '{upload_remote}'")

    def _check_upload_conflicts(self, new_registration) -> None:
        candidate = new_registration.remote
        candidate_profile = new_registration.profile
        for (download_remote, download_profile), _reg in self._downloads.items():
            if download_profile == candidate_profile and _s3_paths_conflict(candidate, download_remote):
                raise ValueError(f"Conflict: upload '{candidate}' overlaps with download '{download_remote}'")
        for (upload_remote, upload_profile), reg in self._uploads.items():
            if upload_profile == candidate_profile and _s3_paths_conflict(candidate, upload_remote):
                same_remote = candidate == upload_remote
                if not same_remote or reg != new_registration:
                    raise ValueError(f"Conflict: upload '{candidate}' overlaps with upload '{upload_remote}'")

    def _ensure_background_thread_unlocked(self) -> None:
        assert self.running, "The mirror must be started before performing any uploads"
        if not self._sync_thread or not self._sync_thread.is_alive():
            thread = threading.Thread(target=self._background_worker, name="positronic-s3-sync", daemon=True)
            thread.start()
            self._sync_thread = thread

    def _background_worker(self) -> None:
        while not self._stop_event.wait(1):
            now = time.monotonic()
            due: list[_UploadRegistration] = []
            with self._lock:
                for registration in self._uploads.values():
                    if registration.interval is not None and now - registration.last_sync >= registration.interval:
                        registration.last_sync = now
                        due.append(registration)

            try:
                with self._sync_lock:
                    self._sync_uploads(due)
            except Exception as exc:
                # Background interval syncs are best-effort: a TransferError
                # (or anything else) here must not kill the daemon thread —
                # the next tick will retry. _final_sync still propagates on
                # context exit so one-shot callers see definitive failures.
                logger.error("Background sync iteration failed: %s", exc)

    def _final_sync(self, had_error: bool = False) -> None:
        with self._lock:
            uploads = list(self._uploads.values())
        if had_error:
            # The mirror() context is already unwinding with the caller's
            # exception. Anything that goes wrong in cleanup must be
            # logged and swallowed so the original exception stays the
            # visible cause. The exception type can be:
            #   - TransferError (worker put/delete failure, after
            #     _sync_uploads built futures)
            #   - ClientError / BotoCoreError (_scan_s3 → head_object /
            #     paginate, BEFORE any worker future exists)
            #   - OSError on the local fs, etc.
            # Catching broad Exception here is the right call: the
            # `had_error=True` path is fundamentally "best-effort, do no
            # more harm." The clean-exit path (had_error=False) still
            # propagates so one-shot callers see definitive failures.
            uploads = [u for u in uploads if u.sync_on_error]
            if not uploads:
                return
            try:
                with self._sync_lock:
                    self._sync_uploads(uploads)
            except Exception as exc:
                logger.error(
                    "Cleanup sync after error failed; original exception preserved: %s: %s",
                    type(exc).__name__,
                    exc,
                )
        else:
            with self._sync_lock:
                self._sync_uploads(uploads)

    def _sync_uploads(self, registrations: Iterable[_UploadRegistration]) -> None:
        tasks: list[tuple[str, Path, bool, list[str] | None, Profile | None, list[str] | None]] = []
        for registration in registrations:
            if registration.local_path.exists():
                tasks.append(
                    (
                        # raw_remote preserves the user's trailing slash so
                        # _list_s3_objects skips its exact-key head_object
                        # probe; out-key building below normalizes to avoid
                        # double slashes.
                        registration.raw_remote or registration.remote,
                        registration.local_path,
                        registration.delete,
                        registration.exclude,
                        registration.profile,
                        registration.overwrite,
                    )
                )

        if not tasks:
            return

        to_put: list[tuple[FileInfo, Path, str, str, Profile | None]] = []
        to_remove: list[tuple[str, str, Profile | None]] = []
        total_bytes = 0

        for remote, local_path, delete, exclude, profile, overwrite in tasks:
            logger.debug("Syncing upload: %s from %s (delete=%s)", remote, local_path, delete)
            scan_bucket, scan_prefix = _parse_s3_url(remote)
            bucket, out_prefix = _parse_s3_url(_normalize_s3_url(remote))
            listing_started_ns = time.monotonic_ns()
            to_copy, to_delete = _compute_sync_diff(
                _filter_fileinfo(_scan_local(local_path), exclude),
                _filter_fileinfo(self._scan_s3(scan_bucket, scan_prefix, profile), exclude),
                overwrite=overwrite,
                source_name=local_path.name,
                rewritten=self._rewritten(
                    local_path, profile, bucket, out_prefix, listing_started_ns=listing_started_ns
                ),
            )

            for info in to_copy:
                s3_key = _make_s3_key(out_prefix, info)
                to_put.append((info, local_path, bucket, s3_key, profile))
                total_bytes += info.size

            for info in to_delete if delete else []:
                s3_key = _make_s3_key(out_prefix, info)
                to_remove.append((bucket, s3_key, profile))

        if to_put:
            with (
                self._progress_bar(total_bytes, f"Uploading {remote}") as pbar,
                ThreadPoolExecutor(max_workers=self.options.max_workers) as executor,
            ):
                futures = [
                    executor.submit(self._put_to_s3, info, local_path, bucket, key, pbar, profile)
                    for info, local_path, bucket, key, profile in to_put
                ]
                _process_futures(as_completed(futures), "Upload")

        if to_remove:
            to_remove_sorted = sorted(to_remove, key=lambda x: x[1].count("/"), reverse=True)
            with ThreadPoolExecutor(max_workers=self.options.max_workers) as executor:
                futures = [
                    executor.submit(self._remove_from_s3, bucket, key, profile)
                    for bucket, key, profile in to_remove_sorted
                ]
                iterator = as_completed(futures)
                if self.options.show_progress:
                    iterator = tqdm(
                        iterator,
                        total=len(to_remove_sorted),
                        desc=f"Deleting in {remote}",
                    )
                _process_futures(iterator, "Delete")

    def _rewritten(
        self, source: Path, profile: Profile | None, bucket: str, out_prefix: str, *, listing_started_ns: int | None
    ) -> Callable[[FileInfo, FileInfo], bool]:
        """Whether a same-size file under `source` changed since the mirror last took it to match its object.

        It compares the file's mtime with the recorded mtime and the object's ETag with the recorded ETag, so it
        never reads the local clock against the S3 clock. A pair with no record matches, as the size compare takes
        it. With `listing_started_ns`, the monotonic time before the S3 listing of this compare, it records each pair it
        takes to match, and the ETag of each upload that ended before that listing.
        """

        def rewritten(local: FileInfo, remote: FileInfo) -> bool:
            file = source / local.relative_path if local.relative_path else source
            pair = (file, profile, bucket, _make_s3_key(out_prefix, local))
            with self._in_sync_lock:  # one keyed read and write
                known = self._in_sync.get(pair)
                if known is not None and known.mtime_ns != local.mtime_ns:
                    # Another ETag is another writer's object, which stays: no clock orders it and the local write.
                    return known.etag is None or known.etag == remote.etag
                if listing_started_ns is not None and (known is None or known.awaits_etag_from(listing_started_ns)):
                    self._in_sync[pair] = _InSync(local.mtime_ns, remote.etag)
            return False

        return rewritten

    def _perform_download(
        self,
        remote: str,
        local_path: Path,
        delete: bool,
        exclude: list[str] | None,
        profile: Profile | None = None,
    ) -> None:
        # Dual-prefix: raw remote preserves the user's trailing slash so
        # _list_s3_objects skips its exact-key head_object probe (matters
        # when both `data` and `data/` exist); normalized remote feeds
        # _make_s3_key so output keys don't get double slashes.
        scan_bucket, scan_prefix = _parse_s3_url(remote)
        bucket, out_prefix = _parse_s3_url(_normalize_s3_url(remote))
        logger.debug(
            "Performing download: s3://%s/%s to %s (delete=%s)",
            scan_bucket,
            scan_prefix,
            local_path,
            delete,
        )
        to_copy, to_delete = _compute_sync_diff(
            _filter_fileinfo(self._scan_s3(scan_bucket, scan_prefix, profile), exclude),
            _filter_fileinfo(_scan_local(local_path), exclude),
        )

        to_put: list[tuple[FileInfo, str, str, Path]] = []
        to_remove: list[Path] = []
        total_bytes = 0

        for info in to_copy:
            s3_key = _make_s3_key(out_prefix, info)
            to_put.append((info, bucket, s3_key, local_path))
            total_bytes += info.size

        if delete:
            logger.debug("Will delete %d local items not in S3", len(to_delete))
        for info in to_delete if delete else []:
            target = local_path / info.relative_path if info.relative_path else local_path
            logger.debug("Marking for local deletion: %s", target)
            to_remove.append(target)

        if to_put:
            with (
                self._progress_bar(total_bytes, f"Downloading {remote}") as pbar,
                ThreadPoolExecutor(max_workers=self.options.max_workers) as executor,
            ):
                futures = [executor.submit(self._put_locally, *args, pbar, profile) for args in to_put]
                _process_futures(as_completed(futures), "Download")

        if to_remove:
            to_remove_sorted = sorted(to_remove, key=lambda x: len(x.parts), reverse=True)
            iterator = to_remove_sorted
            if self.options.show_progress:
                iterator = tqdm(iterator, desc=f"Deleting in {remote}")
            for path in iterator:
                self._remove_locally(path)

    def _list_s3_objects(self, bucket: str, key: str, profile: Profile | None = None) -> Iterator[dict]:
        logger.debug("Listing S3 objects: bucket=%s, key=%s", bucket, key)
        client = self._get_client(profile)

        # Determine the listing prefix - ensure it ends with "/" for directory-like operations
        # This prevents "droid/recovery" from matching "droid/recovery_towels"
        list_prefix = key

        # If key doesn't end with "/", try to fetch it as a single object first
        if key and not key.endswith("/"):
            try:
                obj = client.head_object(Bucket=bucket, Key=key)
            except ClientError as exc:
                error_code = exc.response["Error"]["Code"]
                if error_code != "404":
                    raise
                # Not a single file - treat as directory by adding "/"
                list_prefix = key + "/"
            else:
                # Found single object
                logger.debug("Found single object via head_object: %s", key)
                if "ContentLength" in obj and "Size" not in obj:
                    obj["Size"] = obj["ContentLength"]
                yield {**obj, "Key": key}
                return
        # If key already ends with "/", skip head_object - it's clearly a directory prefix

        # List with the directory prefix (guaranteed to end with "/")
        paginator = client.get_paginator("list_objects_v2")
        for page in paginator.paginate(Bucket=bucket, Prefix=list_prefix):
            objects = page.get("Contents", [])
            logger.debug("Listed %d objects with prefix %s", len(objects), list_prefix)
            yield from objects

    def _scan_s3(self, bucket: str, prefix: str, profile: Profile | None = None) -> Iterator[FileInfo]:
        logger.debug("Scanning S3: s3://%s/%s", bucket, prefix)
        seen_dirs: set[str] = set()
        has_content = False
        # When the prefix matches an exact object (head_object hit in
        # _list_s3_objects), we emit a file FileInfo with relative_path="".
        # In that case the root-dir marker below would collide with it in
        # _compute_sync_diff's dict-by-relative_path and silently win,
        # causing download() to mkdir the local path instead of fetching
        # the object. Track this to suppress the redundant marker.
        has_root_file = False

        for obj in self._list_s3_objects(bucket, prefix, profile):
            has_content = True
            key = obj["Key"]
            relative = key[len(prefix) :].lstrip("/")

            if key.endswith("/"):
                relative = relative.rstrip("/")
                if relative:
                    yield FileInfo(relative_path=relative, size=0, is_dir=True)
                    seen_dirs.add(relative)
            else:
                if relative == "":
                    has_root_file = True
                yield FileInfo(relative_path=relative, size=obj["Size"], is_dir=False, etag=obj.get("ETag"))

                if "/" in relative:
                    parts = relative.split("/")
                    for i in range(len(parts) - 1):
                        dir_path = "/".join(parts[: i + 1])
                        if dir_path and dir_path not in seen_dirs:
                            yield FileInfo(relative_path=dir_path, size=0, is_dir=True)
                            seen_dirs.add(dir_path)

        if has_content and not has_root_file:
            yield FileInfo(
                relative_path="", size=0, is_dir=True
            )  # Yield root directory marker for symmetry with _scan_local

    def _progress_bar(self, total_bytes: int, desc: str):
        if not self.options.show_progress:
            return _NullTqdm()
        return tqdm(total=total_bytes, unit="B", unit_scale=True, unit_divisor=1024, desc=desc)

    def _put_to_s3(
        self, info: FileInfo, local_path: Path, bucket: str, key: str, pbar, profile: Profile | None = None
    ) -> None:
        try:
            client = self._get_client(profile)
            if info.is_dir:
                client.put_object(Bucket=bucket, Key=key, Body=b"")
            else:
                file_path = local_path / info.relative_path if info.relative_path else local_path
                client.upload_file(str(file_path), bucket, key, Callback=self._upload_callback(pbar))
                # The mtime that the scan read before the upload, so a write during the upload counts as a change.
                uploaded = _InSync(info.mtime_ns, etag=None, uploaded_ns=time.monotonic_ns())
                with self._in_sync_lock:  # one keyed write
                    self._in_sync[file_path, profile, bucket, key] = uploaded
        except Exception as exc:
            logger.error("Failed to put %s to %s/%s: %s", local_path, bucket, key, exc)
            raise

    def _upload_callback(self, pbar) -> Callable[[int], None]:
        limiter = self._upload_limiter
        if limiter is None:
            return pbar.update

        # s3transfer calls this in the thread that sends the part, after each read of the file and
        # before the bytes go out, so a block here holds back that part's send.
        def paced(n_bytes: int) -> None:
            limiter.consume(n_bytes)
            pbar.update(n_bytes)

        return paced

    def _remove_from_s3(self, bucket: str, key: str, profile: Profile | None = None) -> None:
        try:
            client = self._get_client(profile)
            client.delete_object(Bucket=bucket, Key=key)
        except Exception as exc:
            logger.error("Failed to remove %s/%s: %s", bucket, key, exc)
            raise

    def _put_locally(
        self, info: FileInfo, bucket: str, key: str, local_path: Path, pbar, profile: Profile | None = None
    ) -> None:
        try:
            target = local_path / info.relative_path if info.relative_path else local_path
            if info.is_dir:
                target.mkdir(parents=True, exist_ok=True)
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                client = self._get_client(profile)
                client.download_file(bucket, key, str(target), Callback=pbar.update)
        except Exception as exc:
            logger.error("Failed to put %s locally: %s", key, exc)
            raise

    def _remove_locally(self, path: Path) -> None:
        try:
            if path.is_dir():
                shutil.rmtree(path)
            else:
                path.unlink()
        except Exception as exc:
            logger.error("Failed to remove %s: %s", path, exc)
            raise


@contextmanager
def mirror(
    cache_root: str = "~/.cache/positronic/s3/",
    show_progress: bool = True,
    max_workers: int = 10,
    default_profile: str | Profile | None = None,
    max_upload_bytes_per_second: float | None = None,
):
    """
    Context manager that activates the sync environment.

    Args:
        cache_root: Base directory for caching downloaded files.
        show_progress: Display tqdm progress bars.
        max_workers: Threads for parallel S3 operations.
        default_profile: Default S3 profile for all operations in this context.
        max_upload_bytes_per_second: The total rate of every upload in this context, across all file
            workers, multipart parts and profiles. None uploads at full speed. Downloads are not capped.
    """
    global _GLOBAL_ACTIVE_MIRROR
    resolved_default_profile = _resolve_profile(default_profile)
    options = _Options(
        cache_root=cache_root,
        show_progress=show_progress,
        max_workers=max_workers,
        default_profile=resolved_default_profile,
        max_upload_bytes_per_second=max_upload_bytes_per_second,
    )

    with _GLOBAL_MIRROR_LOCK:
        if _GLOBAL_ACTIVE_MIRROR is not None:
            raise RuntimeError("Mirror already active")

        mirror_obj = _Mirror(options)
        mirror_obj.start()
        _GLOBAL_ACTIVE_MIRROR = mirror_obj

    token = _ACTIVE_MIRROR.set(mirror_obj)
    had_error = False
    try:
        yield
    except Exception:
        had_error = True
        raise
    finally:
        try:
            mirror_obj.stop(had_error=had_error)
        finally:
            with _GLOBAL_MIRROR_LOCK:
                _GLOBAL_ACTIVE_MIRROR = None
            _ACTIVE_MIRROR.reset(token)


def with_mirror(
    cache_root: str = "~/.cache/positronic/s3/",
    show_progress: bool = True,
    max_workers: int = 10,
    default_profile: str | Profile | None = None,
    max_upload_bytes_per_second: float | None = None,
):
    """
    Decorator equivalent of mirror() for wrapping functions.
    See mirror() for argument details.
    """

    def decorator(func):
        @wraps(func)
        def wrapper(*args, **kwargs):
            # Resolve profile at call time, not decoration time
            with mirror(
                cache_root=cache_root,
                show_progress=show_progress,
                max_workers=max_workers,
                default_profile=default_profile,
                max_upload_bytes_per_second=max_upload_bytes_per_second,
            ):
                return func(*args, **kwargs)

        return wrapper

    return decorator


def _require_active_mirror() -> _Mirror:
    mirror_obj = _ACTIVE_MIRROR.get()
    if mirror_obj is not None:
        return mirror_obj

    global _GLOBAL_ACTIVE_MIRROR
    if _GLOBAL_ACTIVE_MIRROR is not None:
        return _GLOBAL_ACTIVE_MIRROR

    raise RuntimeError("No active mirror context")


def download(
    remote: str,
    local: str | Path | None = None,
    delete: bool = True,
    exclude: list[str] | None = None,
    profile: str | Profile | None = None,
) -> Path:
    """
    Register a path for download. Ensures local copy matches S3 immediately.

    Args:
        remote: S3 URL or local path.
        local: Explicit local destination. Defaults to standard cache path.
        delete: If True (default), deletes local files NOT in S3 ("mirror" behavior).
        exclude: List of glob patterns to skip.
        profile: S3 profile name or Profile config for custom endpoints.

    Returns:
        Path to the local directory/file.
    """
    mirror_obj = _require_active_mirror()
    return mirror_obj.download(remote, local, delete, exclude, profile)


def upload(
    remote: str,
    local: str | Path | None = None,
    interval: int | None = 300,
    delete: bool = True,
    sync_on_error: bool = False,
    exclude: list[str] | None = None,
    profile: str | Profile | None = None,
    overwrite: list[str] | None = None,
) -> Path:
    """
    Register a local path for upload. Uploads on exit and optionally in background.

    Args:
        remote: Destination S3 URL.
        local: Local source path. Auto-resolved from cache path if None.
        interval: Seconds between background syncs. None for exit-only.
        delete: If True (default), deletes S3 files NOT present locally.
        sync_on_error: If True, syncs even if the context exits with an exception.
        profile: S3 profile name or Profile config for custom endpoints.
        overwrite: Relative-path or single-file basename patterns copied even when sizes match.

    Returns:
        Path to the local directory/file.
    """
    mirror_obj = _require_active_mirror()
    return mirror_obj.upload(remote, local, interval, delete, sync_on_error, exclude, profile, overwrite)


def sync(
    remote: str,
    local: str | Path | None = None,
    interval: int | None = 300,
    delete_local: bool = True,
    delete_remote: bool = True,
    sync_on_error: bool = False,
    exclude: list[str] | None = None,
    profile: str | Profile | None = None,
    overwrite: list[str] | None = None,
    upload_exclude: list[str] | None = None,
) -> Path:
    """
    Bi-directional helper. Performs download() then registers upload().

    Args:
        delete_local: Cleanup local files during download.
        delete_remote: Cleanup remote files during upload.
        overwrite: Relative-path or single-file basename patterns copied even when sizes match.
        upload_exclude: Upload-only exclusions. None inherits exclude; an empty list clears upload exclusions.
        profile: S3 profile name or Profile config for custom endpoints.

    Returns:
        Path to the local directory/file.
    """
    mirror_obj = _require_active_mirror()
    return mirror_obj.sync(
        remote, local, interval, delete_local, delete_remote, sync_on_error, exclude, profile, overwrite, upload_exclude
    )


def ls(prefix: str, recursive: bool = False, profile: str | Profile | None = None) -> list[str]:
    """
    Lists files/objects in a directory or S3 prefix.

    Args:
        prefix: S3 URL or local path.
        recursive: List subdirectories if True.
        profile: S3 profile name or Profile config for custom endpoints.

    Returns:
        List of full S3 URLs or local paths.
    """
    mirror_obj = _require_active_mirror()
    return mirror_obj.ls(prefix, recursive, profile)


def plan_download(
    remote: str,
    local: str | Path | None = None,
    exclude: list[str] | None = None,
    profile: str | Profile | None = None,
) -> TransferPlan:
    """Return the :class:`TransferPlan` ``download()`` would execute.

    Side-effect free: reads from S3 and the local filesystem but performs
    no transfers, deletes, or directory creation. Raises ``ValueError`` if
    ``remote`` is not an ``s3://`` URL.
    """
    mirror_obj = _require_active_mirror()
    return mirror_obj.plan_download(remote, local, exclude, profile)


def plan_upload(
    remote: str,
    local: str | Path | None = None,
    exclude: list[str] | None = None,
    profile: str | Profile | None = None,
    overwrite: list[str] | None = None,
) -> TransferPlan:
    """Return the :class:`TransferPlan` ``upload()`` would execute.

    Side-effect free: reads from S3 and the local filesystem but performs
    no transfers, deletes, or directory creation. Raises ``ValueError`` if
    ``remote`` is not an ``s3://`` URL. Returns an empty plan when the
    local source does not exist (matches real upload() behavior, which
    skips registrations with a missing local_path).
    """
    mirror_obj = _require_active_mirror()
    return mirror_obj.plan_upload(remote, local, exclude, profile, overwrite)


__all__ = [
    "mirror",
    "with_mirror",
    "download",
    "upload",
    "sync",
    "ls",
    "plan_download",
    "plan_upload",
    "register_profile",
    "Profile",
    "TransferError",
    "TransferPlan",
    "_parse_s3_url",
]
