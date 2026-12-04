#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.12"
# dependencies = ["boto3", "python-dotenv", "tqdm"]
# ///

"""
Upload and prune FiberArt installers in Cloudflare R2 (Installers/ prefix).

Usage:
    uv run Scripts/sync_installers.py --version 0.25.5 [--dry-run]
    uv run Scripts/sync_installers.py --version 0.25.5 --prune [--dry-run] --expected-latest-json PATH (--expected-legacy-json PATH | --legacy-retired) --switched-at ISO8601 --prev-max-age SECONDS
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import posixpath
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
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
CUSTOM_HOST = "storage.fiber-art.myshawn.com"
DEFAULT_LATEST_VERSION_URL = "https://fiberart.myshawn.com/latest_version.json"
DEFAULT_LEGACY_VERSION_URL = "https://fiberart.myshawn.com/version.json"
GITHUB_REPO = "xiaodaxia-2008/FiberArtData"
LOCK_OWNER_ENV = "FIBERART_SYNC_LOCK_OWNER"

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
        self._delegated = False

    def __enter__(self) -> "LocalSyncLock":
        owner = os.environ.get(LOCK_OWNER_ENV)
        if owner == "delegated":
            self._delegated = True
            return self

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
        if self._delegated or self._fp is None:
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


def expected_github_download_url(version: str, edition: str) -> str:
    return (
        f"https://github.com/{GITHUB_REPO}/releases/download/"
        f"installer-v{version}/FiberArt-{version}-Windows-AMD64-{edition}.exe"
    )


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


def load_local_installers(
    local_dir: Path,
    version: str,
    expected_sha256_by_edition: dict[str, str] | None = None,
) -> list[LocalInstaller]:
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
        if expected_sha256_by_edition and edition in expected_sha256_by_edition:
            expected_sha = expected_sha256_by_edition[edition].lower()
            if sha256_hex.lower() != expected_sha:
                raise SyncError(
                    f"Local installer '{path}' SHA-256 changed or mismatched expected digest: "
                    f"actual={sha256_hex}, expected={expected_sha}"
                )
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
        if exc.code == 404:
            return exc.code, {k.lower(): v for k, v in exc.headers.items()}, exc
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

    if remote_md5 and remote_md5.lower() != installer.md5.lower():
        raise SyncError(
            f"R2 MD5 conflict for '{installer.s3_key}': "
            f"remote={remote_md5}, local={installer.md5}. Refusing to overwrite."
        )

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
    expected_sha256_by_edition: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Validate, upload (if absent), and verify both installers for `version`."""
    originals = load_local_installers(local_dir, version, expected_sha256_by_edition=expected_sha256_by_edition)
    with tempfile.TemporaryDirectory(prefix="fiberart-r2-") as temp_dir:
        for inst in originals:
            shutil.copyfile(inst.path, Path(temp_dir) / inst.path.name)
        identities = {inst.edition: inst.sha256 for inst in originals}
        return _upload_validated_installers(s3_client, bucket, Path(temp_dir), version, dry_run,
                                            http_get, retries, retry_delay, identities)


def _upload_validated_installers(s3_client, bucket, local_dir, version, dry_run,
                                 http_get, retries, retry_delay, expected_sha256_by_edition):
    installers = load_local_installers(local_dir, version, expected_sha256_by_edition=expected_sha256_by_edition)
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
            try:
                head = s3_client.head_object(Bucket=bucket, Key=inst.s3_key)
            except ClientError as exc:
                raise SyncError(f"Post-upload S3 HEAD failed for '{inst.s3_key}': {exc}") from exc
            if head.get("ContentLength") is not None and int(head["ContentLength"]) != inst.size:
                raise SyncError(
                    f"Post-upload S3 size mismatch for '{inst.s3_key}': "
                    f"{head.get('ContentLength')} != {inst.size}"
                )
            streamed_size, streamed_sha = _stream_s3_sha256(s3_client, bucket, inst.s3_key)
            if (streamed_size, streamed_sha.lower()) != (inst.size, inst.sha256.lower()):
                raise SyncError(f"Post-upload R2 content mismatch for '{inst.s3_key}'")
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


def verify_github_release_and_get_identities(
    version: str,
    expected_identities: dict[str, tuple[int, str]] | None = None,
    gh_checker: Callable[[str], dict[str, Any]] = default_gh_release_view,
    http_get: Callable[..., tuple[int, dict[str, str], Any]] = default_http_get,
) -> dict[str, tuple[int, str]]:
    """
    Ensure GitHub release installer-v<version> is published, assets are uploaded,
    public GitHub download URLs are reachable, and return {edition: (size, sha256)}.
    """
    data = gh_checker(version)
    if data.get("isDraft", True):
        raise SyncError(f"GitHub release installer-v{version} is still a draft")

    assets = {a.get("name"): a for a in data.get("assets", []) if isinstance(a, dict)}
    identities: dict[str, tuple[int, str]] = {}

    for filename in expected_installer_filenames(version):
        edition = "sentinel" if filename.endswith("-sentinel.exe") else "zenlicense"
        asset = assets.get(filename)
        if not asset:
            raise SyncError(
                f"GitHub release installer-v{version} is missing expected asset: {filename}"
            )

        state = asset.get("state")
        if str(state).lower() != "uploaded":
            raise SyncError(
                f"GitHub asset {filename} is not in uploaded state (state={state})"
            )

        asset_size = asset.get("size")
        if asset_size is not None and int(asset_size) <= 0:
            raise SyncError(f"GitHub asset {filename} has invalid size: {asset_size}")

        expected_size = expected_identities[edition][0] if expected_identities else (int(asset_size) if asset_size is not None else None)
        expected_sha = expected_identities[edition][1] if expected_identities else None

        if expected_size is not None and asset_size is not None and int(asset_size) != expected_size:
            raise SyncError(
                f"GitHub asset {filename} size mismatch: remote={asset_size} != expected={expected_size}"
            )

        digest = asset.get("digest") or ""
        asset_sha: str | None = None
        if isinstance(digest, str) and digest.lower().startswith("sha256:"):
            asset_sha = digest.split(":", 1)[1].strip().lower()
            if expected_sha is not None and asset_sha != expected_sha.lower():
                raise SyncError(
                    f"GitHub asset {filename} SHA-256 mismatch: remote={asset_sha} != expected={expected_sha}"
                )

        # Verify public GitHub download URL and stream-verify SHA-256
        public_gh_url = asset.get("url") or expected_github_download_url(version, edition)
        dl_size, dl_sha = verify_public_url(
            public_gh_url,
            expected_size=expected_size,
            expected_sha256=expected_sha or asset_sha,
            http_get=http_get,
        )
        identities[edition] = (dl_size, dl_sha.lower())

    return identities


def _extract_r2_installers_key(url: str) -> str | None:
    """
    Canonicalize URL and return the R2 object key if URL targets CUSTOM_HOST
    (ignoring scheme case, host case, query string, fragment, and percent-encoding).
    """
    if not isinstance(url, str) or not url.strip():
        return None
    parsed = urllib.parse.urlparse(url.strip())
    if parsed.scheme.lower() not in ("http", "https"):
        return None
    if (parsed.hostname or "").lower() != CUSTOM_HOST:
        return None
    unquoted = urllib.parse.unquote(parsed.path).lstrip("/")
    normalized = posixpath.normpath(unquoted) if unquoted else ""
    if normalized == ".":
        return ""
    return normalized


def _collect_string_urls(obj: Any) -> list[str]:
    urls: list[str] = []
    if isinstance(obj, str):
        if obj.lower().startswith(("http://", "https://")):
            urls.append(obj)
    elif isinstance(obj, dict):
        for val in obj.values():
            urls.extend(_collect_string_urls(val))
    elif isinstance(obj, list):
        for item in obj:
            urls.extend(_collect_string_urls(item))
    return urls


def _parse_cache_control_ttl(cache_control: str | None) -> tuple[bool, int | None]:
    """
    Parse Cache-Control header.
    Returns (explicitly_uncacheable, max_ttl_seconds_or_None).
    """
    if not cache_control:
        return False, None
    directives = [d.strip().lower() for d in cache_control.split(",") if d.strip()]
    if "no-store" in directives or "no-cache" in directives:
        return True, 0
    ttls: list[int] = []
    for d in directives:
        for prefix in ("s-maxage=", "max-age="):
            if d.startswith(prefix):
                val_str = d[len(prefix) :].strip().strip('"')
                if val_str.isdigit():
                    ttls.append(int(val_str))
    if not ttls:
        return False, None
    max_ttl = max(ttls)
    return (max_ttl == 0), max_ttl


def _verify_endpoint_cache_safe(
    endpoint_url: str,
    headers: dict[str, str],
    cache_purged: bool = False,
    switched_at: datetime | None = None,
    prev_max_age: int | None = None,
    now: datetime | None = None,
) -> None:
    """
    Prove that any previously cached response for `endpoint_url` has expired or been purged.
    """
    cc = headers.get("cache-control")
    age = headers.get("age", "n/a")
    print(f"[Website Check] {endpoint_url} cache-control={cc or 'n/a'} age={age}")

    # CDN purge cannot invalidate responses already cached by clients.
    if prev_max_age is None or prev_max_age < 0:
        raise SyncError(
            f"Prune blocked: {endpoint_url} requires the verified previous cache lifetime "
            "via --prev-max-age"
        )

    effective_ttl = prev_max_age

    if switched_at is None:
        raise SyncError(
            f"Prune blocked: {endpoint_url} is cacheable (TTL={effective_ttl}s, age={age}); "
            "pass --switched-at <ISO8601> after the verified old cache lifetime elapses"
        )

    current_time = now or datetime.now(timezone.utc)
    elapsed = (current_time - switched_at).total_seconds()
    if elapsed < effective_ttl:
        remaining = int(effective_ttl - elapsed) + 1
        raise SyncError(
            f"Prune blocked: {endpoint_url} old cache window has not expired "
            f"(elapsed={int(elapsed)}s < TTL={effective_ttl}s, wait ~{remaining}s)"
        )


def _validate_channel_urls(
    label: str,
    declared_version: str,
    sentinel_url: Any,
    zen_url: Any,
    target_ver: tuple[int, int, int],
    candidate_delete_keys: set[str],
    http_get: Callable[..., tuple[int, dict[str, str], Any]],
    require_r2: bool = False,
) -> None:
    parse_version(declared_version)
    expected_r2_sentinel = build_download_url(
        f"{REMOTE_PREFIX}FiberArt-{declared_version}-Windows-AMD64-sentinel.exe"
    )
    expected_r2_zen = build_download_url(
        f"{REMOTE_PREFIX}FiberArt-{declared_version}-Windows-AMD64-zenlicense.exe"
    )
    expected_gh_sentinel = expected_github_download_url(declared_version, "sentinel")
    expected_gh_zen = expected_github_download_url(declared_version, "zenlicense")

    for edition, url_val, exp_r2, exp_gh in (
        ("sentinel", sentinel_url, expected_r2_sentinel, expected_gh_sentinel),
        ("zenlicense", zen_url, expected_r2_zen, expected_gh_zen),
    ):
        if not isinstance(url_val, str) or not url_val.strip():
            raise SyncError(
                f"Prune blocked: {label} is missing download_url_{edition}"
            )
        if require_r2:
            if url_val != exp_r2:
                raise SyncError(
                    f"Prune blocked: {label}.download_url_{edition}='{url_val}' != '{exp_r2}'"
                )
        else:
            if url_val not in (exp_r2, exp_gh):
                # Also check if a canonicalized R2 URL points to a deleted or older installer
                r2_key = _extract_r2_installers_key(url_val)
                if r2_key is not None and (
                    r2_key in candidate_delete_keys
                    or (
                        (p := parse_managed_installer_key(r2_key)) is not None
                        and p[0] < target_ver
                    )
                ):
                    raise SyncError(
                        f"Prune blocked: {label}.download_url_{edition} still references "
                        f"older R2 object '{r2_key}'"
                    )
                raise SyncError(
                    f"Prune blocked: {label}.download_url_{edition}='{url_val}' "
                    f"does not match declared v{declared_version} ({exp_r2} or {exp_gh})"
                )

        r2_key = _extract_r2_installers_key(url_val)
        if r2_key is not None:
            if r2_key in candidate_delete_keys:
                raise SyncError(
                    f"Prune blocked: {label}.download_url_{edition} still references '{r2_key}'"
                )
            parsed = parse_managed_installer_key(r2_key)
            if parsed is not None and parsed[0] < target_ver:
                raise SyncError(
                    f"Prune blocked: {label}.download_url_{edition} still references "
                    f"older R2 installer '{r2_key}'"
                )

        # Verify still-active URL is reachable
        verify_public_url(url_val, http_get=http_get)


def verify_live_endpoints_before_prune(
    version: str,
    candidate_delete_keys: set[str],
    latest_version_url: str = DEFAULT_LATEST_VERSION_URL,
    legacy_version_url: str = DEFAULT_LEGACY_VERSION_URL,
    http_get: Callable[..., tuple[int, dict[str, str], Any]] = default_http_get,
    expected_latest_json: dict[str, Any] | None = None,
    expected_legacy_json: dict[str, Any] | None = None,
    cache_purged: bool = False,
    switched_at: datetime | None = None,
    prev_max_age: int | None = None,
    now: datetime | None = None,
    legacy_retired: bool = False,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """
    Verify live website JSON endpoints, cache safety, and contracts before pruning R2.
    """
    target_ver = parse_version(version)

    latest_data, latest_headers = fetch_json_endpoint(latest_version_url, http_get=http_get)
    if expected_latest_json is None:
        raise SyncError("Prune blocked: expected latest_version.json is required")
    if legacy_retired:
        if expected_legacy_json is not None:
            raise SyncError("Prune blocked: retired legacy endpoint cannot have expected JSON")
        status, legacy_headers, stream = http_get(legacy_version_url)
        try:
            if status != 404:
                raise SyncError(f"Prune blocked: retired {legacy_version_url} returned HTTP {status}, expected 404")
        finally:
            stream.close()
        legacy_data = {}
    else:
        if expected_legacy_json is None:
            raise SyncError("Prune blocked: expected version.json is required unless explicitly retired")
        legacy_data, legacy_headers = fetch_json_endpoint(legacy_version_url, http_get=http_get)

    _verify_endpoint_cache_safe(
        latest_version_url,
        latest_headers,
        cache_purged=cache_purged,
        switched_at=switched_at,
        prev_max_age=prev_max_age,
        now=now,
    )
    _verify_endpoint_cache_safe(
        legacy_version_url,
        legacy_headers,
        cache_purged=cache_purged,
        switched_at=switched_at,
        prev_max_age=prev_max_age,
        now=now,
    )

    if expected_latest_json is not None and latest_data != expected_latest_json:
        raise SyncError(
            f"Prune blocked: live {latest_version_url} does not match expected deployed JSON"
        )
    if expected_legacy_json is not None and legacy_data != expected_legacy_json:
        raise SyncError(
            f"Prune blocked: live {legacy_version_url} does not match expected deployed JSON"
        )

    expected_r2_sentinel = build_download_url(
        f"{REMOTE_PREFIX}FiberArt-{version}-Windows-AMD64-sentinel.exe"
    )
    expected_r2_zen = build_download_url(
        f"{REMOTE_PREFIX}FiberArt-{version}-Windows-AMD64-zenlicense.exe"
    )

    matched_r2_channel = False
    for channel_name in ("stable", "beta"):
        channel = latest_data.get(channel_name)
        if not isinstance(channel, dict):
            raise SyncError(
                f"Prune blocked: {latest_version_url} is missing required channel '{channel_name}'"
            )
        ch_ver = str(channel.get("version", ""))
        ch_min = str(channel.get("minimum_supported_version", ""))
        parse_version(ch_min)
        ch_sentinel = channel.get("download_url_sentinel")
        ch_zen = channel.get("download_url_zenlicense")

        is_target_r2 = (
            ch_ver == version
            and ch_sentinel == expected_r2_sentinel
            and ch_zen == expected_r2_zen
        )
        if is_target_r2:
            matched_r2_channel = True

        _validate_channel_urls(
            label=f"latest_version.json:{channel_name}",
            declared_version=ch_ver,
            sentinel_url=ch_sentinel,
            zen_url=ch_zen,
            target_ver=target_ver,
            candidate_delete_keys=candidate_delete_keys,
            http_get=http_get,
            require_r2=False,
        )

    if not matched_r2_channel:
        raise SyncError(
            f"Prune blocked: neither 'stable' nor 'beta' in {latest_version_url} "
            f"is at target v{version} with R2 download URLs"
        )

    # Validate legacy version.json contract strictly (rejects {} or missing fields)
    if not legacy_retired:
        if "is_beta" in legacy_data and not isinstance(legacy_data["is_beta"], bool):
            raise SyncError("Prune blocked: version.json is_beta must be a boolean")
        if "minimum_supported_version" in legacy_data and not isinstance(legacy_data["minimum_supported_version"], str):
            raise SyncError("Prune blocked: version.json minimum_supported_version must be a string")
        legacy_ver = str(legacy_data.get("version", ""))
        if not legacy_ver:
            raise SyncError(f"Prune blocked: {legacy_version_url} is missing 'version'")
        _validate_channel_urls(
            label="version.json", declared_version=legacy_ver,
            sentinel_url=legacy_data.get("download_url_sentinel"),
            zen_url=legacy_data.get("download_url_zenlicense"), target_ver=target_ver,
            candidate_delete_keys=candidate_delete_keys, http_get=http_get, require_r2=False,
        )

    # Scan all remaining URLs in both JSONs (with URL canonicalization)
    for source_name, payload in (
        ("latest_version.json", latest_data),
        ("version.json", legacy_data),
    ):
        for url_val in _collect_string_urls(payload):
            r2_key = _extract_r2_installers_key(url_val)
            if r2_key is None:
                continue
            if r2_key in candidate_delete_keys:
                raise SyncError(
                    f"Prune blocked: {source_name} still references '{r2_key}' via '{url_val}'"
                )
            parsed = parse_managed_installer_key(r2_key)
            if parsed is not None and parsed[0] < target_ver:
                raise SyncError(
                    f"Prune blocked: {source_name} still references older R2 installer '{r2_key}'"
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
    expected_latest_json: dict[str, Any] | None = None,
    expected_legacy_json: dict[str, Any] | None = None,
    cache_purged: bool = False,
    switched_at: datetime | None = None,
    prev_max_age: int | None = None,
    now: datetime | None = None,
    legacy_retired: bool = False,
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

    # Establish trusted (size, sha256) per edition
    trusted_identities: dict[str, tuple[int, str]] = {}
    if local_dir.is_dir() and all(
        (local_dir / fn).is_file() for fn in expected_installer_filenames(version)
    ):
        for inst in load_local_installers(local_dir, version):
            state = check_remote_installer_state(s3_client, bucket, inst)
            if state != "reuse":
                raise SyncError(f"Unexpected R2 state for {inst.s3_key}: {state}")
            verify_public_url(
                inst.public_url,
                expected_size=inst.size,
                expected_sha256=inst.sha256,
                http_get=http_get,
            )
            trusted_identities[inst.edition] = (inst.size, inst.sha256.lower())
    else:
        for s3_key in sorted(expected_keys):
            edition = "sentinel" if s3_key.endswith("-sentinel.exe") else "zenlicense"
            try:
                head = s3_client.head_object(Bucket=bucket, Key=s3_key)
            except ClientError as exc:
                raise SyncError(f"HEAD failed for current R2 key '{s3_key}': {exc}") from exc
            remote_size = head.get("ContentLength")
            metadata = {k.lower(): v for k, v in (head.get("Metadata") or {}).items()}
            remote_sha256 = metadata.get("local-sha256")
            streamed_size, streamed_sha = _stream_s3_sha256(s3_client, bucket, s3_key)
            if remote_size is not None and int(remote_size) != streamed_size:
                raise SyncError(f"R2 size mismatch for '{s3_key}'")
            if remote_sha256 and remote_sha256.lower() != streamed_sha.lower():
                raise SyncError(f"R2 metadata SHA-256 mismatch for '{s3_key}'")
            remote_sha256 = streamed_sha
            remote_size = streamed_size

            dl_size, dl_sha = verify_public_url(
                build_download_url(s3_key),
                expected_size=int(remote_size) if remote_size is not None else None,
                expected_sha256=remote_sha256,
                http_get=http_get,
            )
            trusted_identities[edition] = (dl_size, dl_sha.lower())

    # Verify GitHub release is published and matches the EXACT same (size, sha256) as R2
    verify_github_release_and_get_identities(
        version,
        expected_identities=trusted_identities,
        gh_checker=gh_checker,
        http_get=http_get,
    )

    # Verify live website JSONs, cache expiry, and zero references to candidate_delete_keys
    verify_live_endpoints_before_prune(
        version=version,
        candidate_delete_keys=set(candidate_delete_keys),
        latest_version_url=latest_version_url,
        legacy_version_url=legacy_version_url,
        http_get=http_get,
        expected_latest_json=expected_latest_json,
        expected_legacy_json=expected_legacy_json,
        cache_purged=cache_purged,
        switched_at=switched_at,
        prev_max_age=prev_max_age,
        now=now,
        legacy_retired=legacy_retired,
    )

    print(f"\n[Prune Plan] Target version: v{version}")
    print(f"  Protected endpoint: {latest_version_url}")
    print(f"  Legacy endpoint: {legacy_version_url} ({'confirmed retired: HTTP 404' if legacy_retired else 'active'})")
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


def _parse_iso_datetime(value: str | None) -> datetime | None:
    if not value:
        return None
    dt = datetime.fromisoformat(value)
    if dt.tzinfo is None:
        raise ValueError("--switched-at must include a timezone")
    return dt


def _load_json_file(path: Path | None) -> dict[str, Any] | None:
    if path is None:
        return None
    return json.loads(path.read_text(encoding="utf-8"))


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
    now: datetime | None = None,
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
    parser.add_argument(
        "--local-dir",
        type=Path,
        default=None,
        help="Override local installers directory (e.g., immutable staging directory).",
    )
    parser.add_argument(
        "--expected-sentinel-sha256",
        default=None,
        help="Enforce expected SHA-256 for the Sentinel installer.",
    )
    parser.add_argument(
        "--expected-zenlicense-sha256",
        default=None,
        help="Enforce expected SHA-256 for the ZenLicense installer.",
    )
    parser.add_argument(
        "--expected-latest-json",
        type=Path,
        default=None,
        help="Required for prune: expected deployed latest_version.json.",
    )
    legacy_mode = parser.add_mutually_exclusive_group()
    legacy_mode.add_argument(
        "--expected-legacy-json",
        type=Path,
        default=None,
        help="Expected deployed version.json when the legacy endpoint remains active.",
    )
    legacy_mode.add_argument(
        "--legacy-retired", action="store_true",
        help="Assert legacy version.json is retired; prune requires HTTP 404 and expiry of its old cache.",
    )
    parser.add_argument(
        "--cache-purged",
        action="store_true",
        help="Record CDN purge; the previous client cache lifetime must still elapse.",
    )
    parser.add_argument(
        "--switched-at",
        default=None,
        help="Required for prune: switch completion timestamp in ISO-8601 with timezone.",
    )
    parser.add_argument(
        "--prev-max-age",
        type=int,
        default=None,
        help="Required for prune: verified previous cache lifetime in seconds, including stale windows.",
    )
    args = parser.parse_args(argv)

    try:
        parse_version(args.version)
        if s3_client is None or bucket_name is None:
            s3_client, bucket_name = create_s3_client_from_env()

        effective_local_dir = args.local_dir if args.local_dir is not None else local_dir
        expected_hashes: dict[str, str] = {}
        if args.expected_sentinel_sha256:
            expected_hashes["sentinel"] = args.expected_sentinel_sha256
        if args.expected_zenlicense_sha256:
            expected_hashes["zenlicense"] = args.expected_zenlicense_sha256

        effective_lock = lock_path or (DATA_DIR / ".sync_installers.lock")
        with LocalSyncLock(effective_lock):
            if args.prune:
                prune_old_installers(
                    s3_client=s3_client,
                    bucket=bucket_name,
                    local_dir=effective_local_dir,
                    version=args.version,
                    dry_run=args.dry_run,
                    http_get=http_get,
                    gh_checker=gh_checker,
                    latest_version_url=latest_version_url,
                    legacy_version_url=legacy_version_url,
                    expected_latest_json=_load_json_file(args.expected_latest_json),
                    expected_legacy_json=_load_json_file(args.expected_legacy_json),
                    cache_purged=args.cache_purged,
                    switched_at=_parse_iso_datetime(args.switched_at),
                    prev_max_age=args.prev_max_age,
                    now=now,
                    legacy_retired=args.legacy_retired,
                )
            else:
                upload_release_installers(
                    s3_client=s3_client,
                    bucket=bucket_name,
                    local_dir=effective_local_dir,
                    version=args.version,
                    dry_run=args.dry_run,
                    http_get=http_get,
                    expected_sha256_by_edition=expected_hashes or None,
                )
        return 0
    except (SyncError, ValueError, OSError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1


def main() -> None:
    sys.exit(run_cli())


if __name__ == "__main__":
    main()
