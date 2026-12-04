#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.12"
# dependencies = ["boto3", "python-dotenv", "tqdm"]
# ///

"""
Upload and prune FiberArt installers in Cloudflare R2 (Installers/ prefix).

Usage:
    uv run Scripts/sync_installers.py --version 0.25.5 [--dry-run]
    uv run Scripts/sync_installers.py --version 0.25.5 --prune [--dry-run]
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

import boto3
from botocore.exceptions import ClientError
from dotenv import load_dotenv
from tqdm import tqdm

if os.name == "nt":
    import msvcrt
else:
    import fcntl

DATA_DIR = Path(__file__).resolve().parent.parent
LOCAL_DIR = DATA_DIR / "Installers"
REMOTE_PREFIX = "Installers/"
CUSTOM_DOMAIN = "https://storage.fiber-art.myshawn.com"
DEFAULT_LATEST_VERSION_URL = "https://fiberart.myshawn.com/latest_version.json"
DEFAULT_LEGACY_VERSION_URL = "https://fiberart.myshawn.com/version.json"
GITHUB_REPO = "xiaodaxia-2008/FiberArtData"

VERSION_RE = re.compile(r"^(\d+)\.(\d+)\.(\d+)$")
MANAGED_INSTALLER_RE = re.compile(
    r"^FiberArt-(\d+\.\d+\.\d+)-Windows-AMD64-(sentinel|zenlicense)\.exe$"
)
CHUNK_SIZE = 1024 * 1024


class SyncError(RuntimeError):
    """Raised when validation, upload, verification, or prune fails."""


@dataclass(frozen=True)
class LocalInstaller:
    filename: str
    edition: str
    path: Path
    size: int
    md5: str
    sha256: str

    @property
    def s3_key(self) -> str:
        return f"{REMOTE_PREFIX}{self.filename}"

    @property
    def public_url(self) -> str:
        return build_download_url(self.s3_key)


class LocalSyncLock:
    """Exclusive single-machine file lock to prevent concurrent sync runs."""

    def __init__(self, lock_path: Path):
        self.lock_path = lock_path
        self._fp = None

    def __enter__(self) -> "LocalSyncLock":
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        self._fp = open(self.lock_path, "a+", encoding="utf-8")
        try:
            if os.name == "nt":
                self._fp.seek(0)
                msvcrt.locking(self._fp.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                fcntl.flock(self._fp.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            self._fp.close()
            self._fp = None
            raise SyncError(
                f"Another sync_installers process is already running (lock: {self.lock_path}): {exc}"
            ) from exc
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        if self._fp is None:
            return
        try:
            if os.name == "nt":
                self._fp.seek(0)
                msvcrt.locking(self._fp.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(self._fp.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        finally:
            self._fp.close()
            self._fp = None


def parse_version(version_str: str) -> tuple[int, int, int]:
    """Parse a strict X.Y.Z semantic version into a 3-int tuple."""
    match = VERSION_RE.fullmatch(version_str.strip())
    if not match:
        raise SyncError(
            f"Invalid version '{version_str}': expected three-part numeric version X.Y.Z"
        )
    return (int(match.group(1)), int(match.group(2)), int(match.group(3)))


def expected_installer_filenames(version: str) -> list[str]:
    """Return the two managed installer filenames for a version."""
    parse_version(version)
    return [
        f"FiberArt-{version}-Windows-AMD64-sentinel.exe",
        f"FiberArt-{version}-Windows-AMD64-zenlicense.exe",
    ]


def build_download_url(s3_key: str) -> str:
    return f"{CUSTOM_DOMAIN}/{s3_key}"


def parse_managed_installer_key(
    s3_key: str,
) -> tuple[tuple[int, int, int], str, str] | None:
    """
    If s3_key is a managed FiberArt installer directly under Installers/,
    return (version_tuple, edition, filename). Otherwise return None.
    """
    if not s3_key.startswith(REMOTE_PREFIX):
        return None
    rel = s3_key[len(REMOTE_PREFIX) :]
    if "/" in rel or not rel:
        return None
    match = MANAGED_INSTALLER_RE.fullmatch(rel)
    if not match:
        return None
    return (parse_version(match.group(1)), match.group(2), rel)


class ProgressPercentage:
    def __init__(self, filename: str, size: int):
        self._filename = filename
        self._size = size
        self._seen_so_far = 0
        self._pbar = tqdm(
            total=size,
            unit="B",
            unit_scale=True,
            desc=os.path.basename(filename),
            leave=False,
        )

    def __call__(self, bytes_amount: int) -> None:
        self._seen_so_far += bytes_amount
        self._pbar.update(bytes_amount)
        if self._seen_so_far >= self._size:
            self._pbar.close()


def compute_file_hashes(file_path: Path) -> tuple[int, str, str]:
    """Return (size_bytes, md5_hex, sha256_hex) for a local file."""
    hash_md5 = hashlib.md5()
    hash_sha256 = hashlib.sha256()
    size = 0
    with open(file_path, "rb") as f:
        while chunk := f.read(CHUNK_SIZE):
            size += len(chunk)
            hash_md5.update(chunk)
            hash_sha256.update(chunk)
    return size, hash_md5.hexdigest(), hash_sha256.hexdigest()


def load_local_installers(local_dir: Path, version: str) -> list[LocalInstaller]:
    """Validate and hash the two expected installers for `version`."""
    if not local_dir.is_dir():
        raise SyncError(f"Local installers directory does not exist: {local_dir}")

    installers: list[LocalInstaller] = []
    for filename in expected_installer_filenames(version):
        path = local_dir / filename
        if not path.is_file():
            raise SyncError(f"Expected local installer not found: {path}")
        size, md5_hex, sha256_hex = compute_file_hashes(path)
        if size <= 0:
            raise SyncError(f"Local installer is empty (0 bytes): {path}")
        edition = "sentinel" if filename.endswith("-sentinel.exe") else "zenlicense"
        installers.append(
            LocalInstaller(
                filename=filename,
                edition=edition,
                path=path,
                size=size,
                md5=md5_hex,
                sha256=sha256_hex,
            )
        )
    return installers


def list_remote_keys(s3_client: Any, bucket: str, prefix: str = REMOTE_PREFIX) -> list[str]:
    """List all non-folder object keys under `prefix` using S3 pagination."""
    keys: list[str] = []
    try:
        paginator = s3_client.get_paginator("list_objects_v2")
        for page in paginator.paginate(Bucket=bucket, Prefix=prefix):
            for obj in page.get("Contents", []):
                key = obj["Key"]
                if key.endswith("/"):
                    continue
                keys.append(key)
    except ClientError as exc:
        raise SyncError(f"Failed to list R2 objects under '{prefix}': {exc}") from exc
    return sorted(keys)


def _stream_s3_sha256(s3_client: Any, bucket: str, s3_key: str) -> tuple[int, str]:
    """Stream an S3 object body and return (size_bytes, sha256_hex)."""
    try:
        resp = s3_client.get_object(Bucket=bucket, Key=s3_key)
        body = resp["Body"]
        hash_sha256 = hashlib.sha256()
        total = 0
        while True:
            chunk = body.read(CHUNK_SIZE)
            if not chunk:
                break
            total += len(chunk)
            hash_sha256.update(chunk)
        return total, hash_sha256.hexdigest()
    except ClientError as exc:
        raise SyncError(f"Failed to read R2 object '{s3_key}' for verification: {exc}") from exc


def default_http_get(url: str, timeout: float = 30.0) -> tuple[int, dict[str, str], Any]:
    """
    Perform HTTP GET and return (status_code, lowercased_headers, readable_stream).
    Caller is responsible for closing the stream.
    """
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "FiberArt-Release-Sync/1.0", "Cache-Control": "no-cache"},
    )
    try:
        resp = urllib.request.urlopen(req, timeout=timeout)
        headers = {k.lower(): v for k, v in resp.headers.items()}
        return resp.status, headers, resp
    except urllib.error.HTTPError as exc:
        raise SyncError(f"HTTP {exc.code} fetching {url}: {exc.reason}") from exc
    except urllib.error.URLError as exc:
        raise SyncError(f"Network error fetching {url}: {exc.reason}") from exc


def verify_public_url(
    url: str,
    expected_size: int | None = None,
    expected_sha256: str | None = None,
    http_get: Callable[..., tuple[int, dict[str, str], Any]] = default_http_get,
    retries: int = 3,
    retry_delay: float = 1.0,
) -> tuple[int, str]:
    """Stream-verify public download URL reachability, size, and SHA-256."""
    last_exc: Exception | None = None
    for attempt in range(1, max(1, retries) + 1):
        try:
            status, headers, stream = http_get(url)
            try:
                if status != 200:
                    raise SyncError(f"Unexpected HTTP status {status} for {url}")
                content_length = headers.get("content-length")
                if content_length is not None and expected_size is not None:
                    if int(content_length) != expected_size:
                        raise SyncError(
                            f"Content-Length mismatch for {url}: expected {expected_size}, got {content_length}"
                        )
                hash_sha256 = hashlib.sha256()
                actual_size = 0
                while True:
                    chunk = stream.read(CHUNK_SIZE)
                    if not chunk:
                        break
                    actual_size += len(chunk)
                    hash_sha256.update(chunk)
            finally:
                close_fn = getattr(stream, "close", None)
                if callable(close_fn):
                    close_fn()

            if actual_size <= 0:
                raise SyncError(f"Public URL returned empty content: {url}")
            if expected_size is not None and actual_size != expected_size:
                raise SyncError(
                    f"Downloaded size mismatch for {url}: expected {expected_size}, got {actual_size}"
                )
            actual_sha256 = hash_sha256.hexdigest()
            if expected_sha256 is not None and actual_sha256.lower() != expected_sha256.lower():
                raise SyncError(
                    f"Downloaded SHA-256 mismatch for {url}: expected {expected_sha256}, got {actual_sha256}"
                )
            return actual_size, actual_sha256
        except SyncError as exc:
            # Deterministic size/hash mismatches should not be masked by retries unless transient HTTP error
            if "mismatch" in str(exc) or "empty content" in str(exc):
                raise
            last_exc = exc
        except Exception as exc:
            last_exc = exc

        if attempt < retries:
            time.sleep(retry_delay)

    raise SyncError(f"Failed to verify public URL {url} after {retries} attempt(s): {last_exc}")


def check_remote_installer_state(
    s3_client: Any,
    bucket: str,
    installer: LocalInstaller,
) -> str:
    """
    Check if R2 already has `installer.s3_key`.
    Returns "upload" if 404, "reuse" if verified identical, or raises SyncError on conflict/error.
    """
    try:
        response = s3_client.head_object(Bucket=bucket, Key=installer.s3_key)
    except ClientError as exc:
        error_code = str(exc.response.get("Error", {}).get("Code", ""))
        if error_code in ("404", "NoSuchKey", "NotFound"):
            return "upload"
        raise SyncError(f"Error checking R2 object '{installer.s3_key}': {exc}") from exc

    remote_size = response.get("ContentLength")
    if remote_size is not None and int(remote_size) != installer.size:
        raise SyncError(
            f"R2 size conflict for '{installer.s3_key}': "
            f"remote={remote_size}, local={installer.size}. Refusing to overwrite."
        )

    metadata = {k.lower(): v for k, v in (response.get("Metadata") or {}).items()}
    remote_sha256 = metadata.get("local-sha256")
    remote_md5 = metadata.get("local-md5")

    if remote_sha256:
        if remote_sha256.lower() != installer.sha256.lower():
            raise SyncError(
                f"R2 SHA-256 conflict for '{installer.s3_key}': "
                f"remote={remote_sha256}, local={installer.sha256}. Refusing to overwrite."
            )
        return "reuse"

    if remote_md5 and remote_md5.lower() != installer.md5.lower():
        raise SyncError(
            f"R2 MD5 conflict for '{installer.s3_key}': "
            f"remote={remote_md5}, local={installer.md5}. Refusing to overwrite."
        )

    # Legacy object (local-md5 only or missing sha256 metadata): stream-verify actual SHA-256
    streamed_size, streamed_sha256 = _stream_s3_sha256(s3_client, bucket, installer.s3_key)
    if streamed_size != installer.size or streamed_sha256.lower() != installer.sha256.lower():
        raise SyncError(
            f"R2 content conflict for '{installer.s3_key}': "
            f"streamed sha256={streamed_sha256} != local={installer.sha256}. Refusing to overwrite."
        )
    return "reuse"


def upload_release_installers(
    s3_client: Any,
    bucket: str,
    local_dir: Path,
    version: str,
    dry_run: bool = False,
    http_get: Callable[..., tuple[int, dict[str, str], Any]] = default_http_get,
    retries: int = 3,
    retry_delay: float = 1.0,
) -> dict[str, Any]:
    """Validate, upload (if absent), and verify both installers for `version`."""
    installers = load_local_installers(local_dir, version)
    uploaded: list[str] = []
    reused: list[str] = []

    for inst in installers:
        action = check_remote_installer_state(s3_client, bucket, inst)
        if action == "reuse":
            print(f"[Verified/Reuse] {inst.s3_key} (size={inst.size}, sha256={inst.sha256})")
            print(f"  URL: {inst.public_url}")
            reused.append(inst.s3_key)
            continue

        if dry_run:
            print(f"[Dry-run] Would upload {inst.s3_key} (size={inst.size}, sha256={inst.sha256})")
            print(f"  URL: {inst.public_url}")
            uploaded.append(inst.s3_key)
            continue

        print(f"Uploading {inst.s3_key} ({inst.size} bytes)...")
        extra_args = {
            "Metadata": {
                "local-md5": inst.md5,
                "local-sha256": inst.sha256,
            },
            "ContentType": "application/x-msdownload",
        }
        last_exc: Exception | None = None
        for attempt in range(1, max(1, retries) + 1):
            try:
                progress_callback = ProgressPercentage(str(inst.path), inst.size)
                s3_client.upload_file(
                    str(inst.path),
                    bucket,
                    inst.s3_key,
                    ExtraArgs=extra_args,
                    Callback=progress_callback,
                )
                last_exc = None
                break
            except Exception as exc:
                last_exc = exc
                if attempt < retries:
                    time.sleep(retry_delay)
        if last_exc is not None:
            raise SyncError(f"Failed to upload '{inst.s3_key}': {last_exc}") from last_exc

        print(f"[Success] Uploaded {inst.s3_key}")
        uploaded.append(inst.s3_key)

    if not dry_run:
        for inst in installers:
            # Verify S3 HEAD
            try:
                head = s3_client.head_object(Bucket=bucket, Key=inst.s3_key)
            except ClientError as exc:
                raise SyncError(f"Post-upload S3 HEAD failed for '{inst.s3_key}': {exc}") from exc
            if head.get("ContentLength") is not None and int(head["ContentLength"]) != inst.size:
                raise SyncError(
                    f"Post-upload S3 size mismatch for '{inst.s3_key}': "
                    f"{head.get('ContentLength')} != {inst.size}"
                )
            # Verify public URL reachability, size, and full SHA-256
            verify_public_url(
                inst.public_url,
                expected_size=inst.size,
                expected_sha256=inst.sha256,
                http_get=http_get,
                retries=retries,
                retry_delay=retry_delay,
            )
            print(f"[Verified URL] {inst.public_url} (sha256={inst.sha256})")

    print(
        f"\nUpload and verification complete for v{version}. "
        "Old R2 installers were NOT pruned (run --prune after website JSON is updated and verified)."
    )
    return {"version": version, "uploaded": uploaded, "reused": reused}


def fetch_json_endpoint(
    url: str,
    http_get: Callable[..., tuple[int, dict[str, str], Any]] = default_http_get,
) -> tuple[dict[str, Any], dict[str, str]]:
    """Fetch and parse a JSON endpoint, returning (data, headers)."""
    status, headers, stream = http_get(url)
    try:
        if status != 200:
            raise SyncError(f"Unexpected HTTP status {status} from {url}")
        raw = stream.read()
    finally:
        close_fn = getattr(stream, "close", None)
        if callable(close_fn):
            close_fn()

    try:
        data = json.loads(raw.decode("utf-8"))
    except Exception as exc:
        raise SyncError(f"Invalid JSON returned from {url}: {exc}") from exc

    if not isinstance(data, dict):
        raise SyncError(f"Expected JSON object from {url}, got {type(data).__name__}")
    return data, headers


def default_gh_release_view(version: str) -> dict[str, Any]:
    """Query GitHub Release metadata via `gh` CLI."""
    tag = f"installer-v{version}"
    cmd = [
        "gh",
        "release",
        "view",
        tag,
        "-R",
        GITHUB_REPO,
        "--json",
        "tagName,isDraft,assets",
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    except FileNotFoundError as exc:
        raise SyncError("`gh` CLI not found in PATH") from exc
    if proc.returncode != 0:
        raise SyncError(
            f"GitHub release check failed for {tag}: {proc.stderr.strip() or proc.stdout.strip()}"
        )
    try:
        return json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise SyncError(f"Invalid JSON from gh release view: {exc}") from exc


def verify_github_release_published(
    version: str,
    expected_sizes: dict[str, int] | None = None,
    gh_checker: Callable[[str], dict[str, Any]] = default_gh_release_view,
) -> None:
    """Ensure GitHub release installer-v<version> is published and has both assets."""
    data = gh_checker(version)
    if data.get("isDraft", True):
        raise SyncError(f"GitHub release installer-v{version} is still a draft")

    assets = {a.get("name"): a for a in data.get("assets", []) if isinstance(a, dict)}
    for filename in expected_installer_filenames(version):
        asset = assets.get(filename)
        if not asset:
            raise SyncError(
                f"GitHub release installer-v{version} is missing expected asset: {filename}"
            )
        size = asset.get("size")
        if size is not None and int(size) <= 0:
            raise SyncError(f"GitHub asset {filename} has invalid size: {size}")
        if expected_sizes and filename in expected_sizes and size is not None:
            if int(size) != expected_sizes[filename]:
                raise SyncError(
                    f"GitHub asset {filename} size mismatch: {size} != {expected_sizes[filename]}"
                )


def _extract_r2_installers_key(url: str) -> str | None:
    prefix = f"{CUSTOM_DOMAIN}/"
    if isinstance(url, str) and url.startswith(prefix):
        return url[len(prefix) :]
    return None


def _collect_string_urls(obj: Any) -> list[str]:
    urls: list[str] = []
    if isinstance(obj, str):
        if obj.startswith("http://") or obj.startswith("https://"):
            urls.append(obj)
    elif isinstance(obj, dict):
        for val in obj.values():
            urls.extend(_collect_string_urls(val))
    elif isinstance(obj, list):
        for item in obj:
            urls.extend(_collect_string_urls(item))
    return urls


def verify_live_endpoints_before_prune(
    version: str,
    candidate_delete_keys: set[str],
    latest_version_url: str = DEFAULT_LATEST_VERSION_URL,
    legacy_version_url: str = DEFAULT_LEGACY_VERSION_URL,
    http_get: Callable[..., tuple[int, dict[str, str], Any]] = default_http_get,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """
    Verify live website JSON endpoints before pruning R2:
    - Both latest_version.json and version.json must be reachable and valid JSON.
    - At least one channel in latest_version.json must match `version` and point to
      the exact R2 URLs for `version`.
    - Any channel at `version` must have exact R2 URLs for both editions.
    - No channel in latest_version.json and no field in version.json may reference
      any key in `candidate_delete_keys` (or any managed R2 installer < `version`).
    """
    target_ver = parse_version(version)
    expected_sentinel_url = build_download_url(
        f"{REMOTE_PREFIX}FiberArt-{version}-Windows-AMD64-sentinel.exe"
    )
    expected_zen_url = build_download_url(
        f"{REMOTE_PREFIX}FiberArt-{version}-Windows-AMD64-zenlicense.exe"
    )

    latest_data, latest_headers = fetch_json_endpoint(latest_version_url, http_get=http_get)
    legacy_data, legacy_headers = fetch_json_endpoint(legacy_version_url, http_get=http_get)

    print(
        f"[Website Check] latest_version.json cache-control={latest_headers.get('cache-control', 'n/a')} "
        f"age={latest_headers.get('age', 'n/a')}"
    )
    print(
        f"[Website Check] version.json cache-control={legacy_headers.get('cache-control', 'n/a')} "
        f"age={legacy_headers.get('age', 'n/a')}"
    )

    matched_target_channel = False
    for channel_name in ("stable", "beta"):
        channel = latest_data.get(channel_name)
        if not isinstance(channel, dict):
            continue
        ch_ver = str(channel.get("version", ""))
        ch_sentinel = channel.get("download_url_sentinel", "")
        ch_zen = channel.get("download_url_zenlicense", "")

        if ch_ver == version:
            matched_target_channel = True
            if ch_sentinel != expected_sentinel_url:
                raise SyncError(
                    f"latest_version.json channel '{channel_name}' is at v{version} "
                    f"but download_url_sentinel='{ch_sentinel}' != '{expected_sentinel_url}'"
                )
            if ch_zen != expected_zen_url:
                raise SyncError(
                    f"latest_version.json channel '{channel_name}' is at v{version} "
                    f"but download_url_zenlicense='{ch_zen}' != '{expected_zen_url}'"
                )

        for field_name, url_val in (
            ("download_url_sentinel", ch_sentinel),
            ("download_url_zenlicense", ch_zen),
        ):
            r2_key = _extract_r2_installers_key(url_val)
            if r2_key is None:
                continue
            if r2_key in candidate_delete_keys:
                raise SyncError(
                    f"Prune blocked: latest_version.json '{channel_name}.{field_name}' "
                    f"still references '{r2_key}'"
                )
            parsed = parse_managed_installer_key(r2_key)
            if parsed is not None and parsed[0] < target_ver:
                raise SyncError(
                    f"Prune blocked: latest_version.json '{channel_name}.{field_name}' "
                    f"still references older R2 installer '{r2_key}'"
                )

    if not matched_target_channel:
        raise SyncError(
            f"Prune blocked: neither 'stable' nor 'beta' in {latest_version_url} "
            f"is at target version {version} (possible stale CDN cache or un-synced config)"
        )

    # Check legacy version.json for any references to candidate_delete_keys or older R2 installers
    for url_val in _collect_string_urls(legacy_data):
        r2_key = _extract_r2_installers_key(url_val)
        if r2_key is None:
            continue
        if r2_key in candidate_delete_keys:
            raise SyncError(
                f"Prune blocked: {legacy_version_url} still references '{r2_key}'"
            )
        parsed = parse_managed_installer_key(r2_key)
        if parsed is not None and parsed[0] < target_ver:
            raise SyncError(
                f"Prune blocked: {legacy_version_url} still references older R2 installer '{r2_key}'"
            )

    return latest_data, legacy_data


def prune_old_installers(
    s3_client: Any,
    bucket: str,
    local_dir: Path,
    version: str,
    dry_run: bool = False,
    http_get: Callable[..., tuple[int, dict[str, str], Any]] = default_http_get,
    gh_checker: Callable[[str], dict[str, Any]] = default_gh_release_view,
    latest_version_url: str = DEFAULT_LATEST_VERSION_URL,
    legacy_version_url: str = DEFAULT_LEGACY_VERSION_URL,
) -> dict[str, Any]:
    """Verify live release state and prune strictly older managed installers in R2."""
    target_ver = parse_version(version)
    all_keys = list_remote_keys(s3_client, bucket, REMOTE_PREFIX)

    current_keys: set[str] = set()
    stale_newer_keys: list[str] = []
    candidate_delete_keys: list[str] = []
    protected_keys: list[str] = []

    for key in all_keys:
        parsed = parse_managed_installer_key(key)
        if parsed is None:
            protected_keys.append(key)
            continue
        ver_tuple, _, _ = parsed
        if ver_tuple > target_ver:
            stale_newer_keys.append(key)
        elif ver_tuple == target_ver:
            current_keys.add(key)
        else:
            candidate_delete_keys.append(key)

    if stale_newer_keys:
        raise SyncError(
            f"Stale prune request for v{version}: newer managed installer(s) exist on R2: "
            f"{', '.join(stale_newer_keys)}"
        )

    expected_keys = {f"{REMOTE_PREFIX}{fn}" for fn in expected_installer_filenames(version)}
    missing_current = sorted(expected_keys - current_keys)
    if missing_current:
        raise SyncError(
            f"Prune blocked: current version v{version} is missing on R2: {', '.join(missing_current)}"
        )

    # Verify current version objects (against local if present, and always via R2 HEAD + public URL)
    local_by_key: dict[str, LocalInstaller] = {}
    if local_dir.is_dir():
        all_local_present = all((local_dir / fn).is_file() for fn in expected_installer_filenames(version))
        if all_local_present:
            for inst in load_local_installers(local_dir, version):
                local_by_key[inst.s3_key] = inst

    expected_sizes: dict[str, int] = {}
    for s3_key in sorted(expected_keys):
        filename = s3_key[len(REMOTE_PREFIX) :]
        if s3_key in local_by_key:
            inst = local_by_key[s3_key]
            state = check_remote_installer_state(s3_client, bucket, inst)
            if state != "reuse":
                raise SyncError(f"Unexpected R2 state for {s3_key}: {state}")
            verify_public_url(
                inst.public_url,
                expected_size=inst.size,
                expected_sha256=inst.sha256,
                http_get=http_get,
            )
            expected_sizes[filename] = inst.size
        else:
            try:
                head = s3_client.head_object(Bucket=bucket, Key=s3_key)
            except ClientError as exc:
                raise SyncError(f"HEAD failed for current R2 key '{s3_key}': {exc}") from exc
            remote_size = head.get("ContentLength")
            metadata = {k.lower(): v for k, v in (head.get("Metadata") or {}).items()}
            remote_sha256 = metadata.get("local-sha256")
            verify_public_url(
                build_download_url(s3_key),
                expected_size=int(remote_size) if remote_size is not None else None,
                expected_sha256=remote_sha256,
                http_get=http_get,
            )
            if remote_size is not None:
                expected_sizes[filename] = int(remote_size)

    # Verify GitHub release is published
    verify_github_release_published(version, expected_sizes=expected_sizes, gh_checker=gh_checker)

    # Verify live website JSONs and ensure zero references to candidate_delete_keys
    verify_live_endpoints_before_prune(
        version=version,
        candidate_delete_keys=set(candidate_delete_keys),
        latest_version_url=latest_version_url,
        legacy_version_url=legacy_version_url,
        http_get=http_get,
    )

    print(f"\n[Prune Plan] Target version: v{version}")
    print(f"  Protected endpoints: {latest_version_url}, {legacy_version_url}")
    print(f"  Protected unmanaged objects under {REMOTE_PREFIX}: {len(protected_keys)}")
    for key in protected_keys:
        print(f"    [Protected] {key}")
    print(f"  Current version objects kept: {len(current_keys)}")
    for key in sorted(current_keys):
        print(f"    [Keep] {key}")
    print(f"  Older managed objects to delete: {len(candidate_delete_keys)}")
    for key in sorted(candidate_delete_keys):
        print(f"    [Delete Candidate] {key}")

    if dry_run:
        print("\n[Dry-run] No objects were deleted.")
        return {
            "version": version,
            "kept": sorted(current_keys),
            "protected": protected_keys,
            "would_delete": sorted(candidate_delete_keys),
            "deleted": [],
            "failed": [],
        }

    deleted: list[str] = []
    failed: list[tuple[str, str]] = []
    for key in sorted(candidate_delete_keys):
        try:
            s3_client.delete_object(Bucket=bucket, Key=key)
            print(f"[Deleted] {key}")
            deleted.append(key)
        except ClientError as exc:
            error_code = str(exc.response.get("Error", {}).get("Code", ""))
            if error_code in ("404", "NoSuchKey", "NotFound"):
                print(f"[Already Deleted] {key}")
                deleted.append(key)
            else:
                print(f"[Failed] to delete {key}: {exc}", file=sys.stderr)
                failed.append((key, str(exc)))

    # Re-list R2 to verify final state
    remaining_keys = set(list_remote_keys(s3_client, bucket, REMOTE_PREFIX))
    missing_after = sorted(expected_keys - remaining_keys)
    if missing_after:
        raise SyncError(
            f"Post-prune verification failed: target version key(s) missing: {', '.join(missing_after)}"
        )
    still_present_deleted = sorted(set(deleted) & remaining_keys)
    if still_present_deleted:
        raise SyncError(
            f"Post-prune verification failed: deleted key(s) still present: {', '.join(still_present_deleted)}"
        )

    if failed:
        failed_desc = ", ".join(f"{k} ({err})" for k, err in failed)
        raise SyncError(
            f"Partial prune failure: deleted={len(deleted)} ({', '.join(deleted)}), "
            f"remaining_failed={len(failed)} ({failed_desc}). Re-run --prune to retry remaining keys."
        )

    print(f"\nPrune complete for v{version}. Deleted {len(deleted)} old installer(s).")
    return {
        "version": version,
        "kept": sorted(current_keys),
        "protected": protected_keys,
        "deleted": deleted,
        "failed": [],
    }


def create_s3_client_from_env() -> tuple[Any, str]:
    load_dotenv(DATA_DIR / ".env")
    endpoint_url = os.environ.get("CloudFlareAPI_FiberArt_S3_API")
    access_key = os.environ.get("CloudFlareAPI_FiberArt_S3_ID")
    secret_key = os.environ.get("CloudFlareAPI_FiberArt_S3_SECRET")
    bucket_name = os.environ.get("R2_BUCKET_NAME", "fiber-art")

    if not all([endpoint_url, access_key, secret_key, bucket_name]):
        raise SyncError(
            "Missing R2 credentials in environment variables "
            "(CloudFlareAPI_FiberArt_S3_API, CloudFlareAPI_FiberArt_S3_ID, "
            "CloudFlareAPI_FiberArt_S3_SECRET, R2_BUCKET_NAME)."
        )

    s3 = boto3.client(
        "s3",
        endpoint_url=endpoint_url,
        aws_access_key_id=access_key,
        aws_secret_access_key=secret_key,
        region_name="auto",
    )
    return s3, bucket_name


def run_cli(
    argv: list[str] | None = None,
    s3_client: Any = None,
    bucket_name: str | None = None,
    local_dir: Path = LOCAL_DIR,
    http_get: Callable[..., tuple[int, dict[str, str], Any]] = default_http_get,
    gh_checker: Callable[[str], dict[str, Any]] = default_gh_release_view,
    latest_version_url: str = DEFAULT_LATEST_VERSION_URL,
    legacy_version_url: str = DEFAULT_LEGACY_VERSION_URL,
    lock_path: Path | None = None,
) -> int:
    parser = argparse.ArgumentParser(
        description="Upload or prune versioned FiberArt installers in R2 Installers/."
    )
    parser.add_argument(
        "--version",
        required=True,
        help="Target three-part numeric version (e.g. 0.25.5).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview upload or prune actions without modifying R2.",
    )
    parser.add_argument(
        "--prune",
        action="store_true",
        help="Verify live website/GitHub/R2 state and delete older managed installers from R2.",
    )
    args = parser.parse_args(argv)

    try:
        parse_version(args.version)
        if s3_client is None or bucket_name is None:
            s3_client, bucket_name = create_s3_client_from_env()

        effective_lock = lock_path or (DATA_DIR / ".sync_installers.lock")
        with LocalSyncLock(effective_lock):
            if args.prune:
                prune_old_installers(
                    s3_client=s3_client,
                    bucket=bucket_name,
                    local_dir=local_dir,
                    version=args.version,
                    dry_run=args.dry_run,
                    http_get=http_get,
                    gh_checker=gh_checker,
                    latest_version_url=latest_version_url,
                    legacy_version_url=legacy_version_url,
                )
            else:
                upload_release_installers(
                    s3_client=s3_client,
                    bucket=bucket_name,
                    local_dir=local_dir,
                    version=args.version,
                    dry_run=args.dry_run,
                    http_get=http_get,
                )
        return 0
    except SyncError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1


def main() -> None:
    sys.exit(run_cli())


if __name__ == "__main__":
    main()
