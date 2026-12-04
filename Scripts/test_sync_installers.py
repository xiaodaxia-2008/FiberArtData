#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.12"
# dependencies = ["boto3", "python-dotenv", "tqdm"]
# ///

from __future__ import annotations

import hashlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path

from botocore.exceptions import ClientError

sys.path.insert(0, str(Path(__file__).resolve().parent))
import sync_installers as si  # noqa: E402


def _client_error(code: str, message: str = "error") -> ClientError:
    return ClientError({"Error": {"Code": code, "Message": message}}, "S3Op")


class FakePaginator:
    def __init__(self, s3: "FakeS3Client", page_size: int = 2):
        self.s3 = s3
        self.page_size = page_size

    def paginate(self, Bucket: str, Prefix: str = ""):
        self.s3.list_calls += 1
        matching = sorted(k for k in self.s3.objects if k.startswith(Prefix))
        if not matching:
            yield {"Contents": []}
            return
        for i in range(0, len(matching), self.page_size):
            batch = matching[i : i + self.page_size]
            yield {"Contents": [{"Key": k} for k in batch]}


class FakeS3Client:
    def __init__(self, page_size: int = 2):
        self.objects: dict[str, dict] = {}
        self.page_size = page_size
        self.upload_calls: list[str] = []
        self.delete_calls: list[str] = []
        self.list_calls = 0
        self.head_error_on: dict[str, ClientError] = {}
        self.upload_error_on: dict[str, Exception] = {}
        self.delete_error_on: dict[str, ClientError] = {}

    def put_fake_object(
        self,
        key: str,
        data: bytes,
        metadata: dict[str, str] | None = None,
    ) -> None:
        self.objects[key] = {
            "Body": data,
            "ContentLength": len(data),
            "Metadata": dict(metadata or {}),
        }

    def get_paginator(self, name: str):
        assert name == "list_objects_v2"
        return FakePaginator(self, page_size=self.page_size)

    def head_object(self, Bucket: str, Key: str):
        if Key in self.head_error_on:
            raise self.head_error_on[Key]
        if Key not in self.objects:
            raise _client_error("404", "Not Found")
        obj = self.objects[Key]
        return {
            "ContentLength": obj["ContentLength"],
            "Metadata": dict(obj["Metadata"]),
        }

    def get_object(self, Bucket: str, Key: str):
        if Key not in self.objects:
            raise _client_error("NoSuchKey", "NoSuchKey")
        return {"Body": io.BytesIO(self.objects[Key]["Body"])}

    def upload_file(self, Filename: str, Bucket: str, Key: str, ExtraArgs=None, Callback=None):
        self.upload_calls.append(Key)
        if Key in self.upload_error_on:
            raise self.upload_error_on[Key]
        data = Path(Filename).read_bytes()
        if Callback:
            Callback(len(data))
        self.objects[Key] = {
            "Body": data,
            "ContentLength": len(data),
            "Metadata": dict((ExtraArgs or {}).get("Metadata", {})),
        }

    def delete_object(self, Bucket: str, Key: str):
        self.delete_calls.append(Key)
        if Key in self.delete_error_on:
            raise self.delete_error_on[Key]
        self.objects.pop(Key, None)


class FakeHttpRouter:
    def __init__(self, s3: FakeS3Client | None = None):
        self.s3 = s3
        self.routes: dict[str, tuple[int, dict[str, str], bytes]] = {}
        self.errors: dict[str, Exception] = {}

    def set_json(
        self,
        url: str,
        payload: dict,
        headers: dict[str, str] | None = None,
        status: int = 200,
    ) -> None:
        self.routes[url] = (
            status,
            headers or {"cache-control": "max-age=60"},
            json.dumps(payload).encode("utf-8"),
        )

    def set_bytes(self, url: str, data: bytes, status: int = 200) -> None:
        self.routes[url] = (
            status,
            {"content-length": str(len(data))},
            data,
        )

    def __call__(self, url: str):
        if url in self.errors:
            raise self.errors[url]
        if url in self.routes:
            status, headers, body = self.routes[url]
            return status, dict(headers), io.BytesIO(body)
        if self.s3 and url.startswith(f"{si.CUSTOM_DOMAIN}/"):
            key = url[len(f"{si.CUSTOM_DOMAIN}/") :]
            if key in self.s3.objects:
                body = self.s3.objects[key]["Body"]
                return 200, {"content-length": str(len(body))}, io.BytesIO(body)
            raise si.SyncError(f"HTTP 404 fetching {url}: Not Found")
        raise si.SyncError(f"HTTP 404 fetching {url}: Not Found")


def _make_installers(local_dir: Path, version: str, sentinel_bytes=b"SENTINEL", zen_bytes=b"ZEN") -> tuple[Path, Path]:
    local_dir.mkdir(parents=True, exist_ok=True)
    s_path = local_dir / f"FiberArt-{version}-Windows-AMD64-sentinel.exe"
    z_path = local_dir / f"FiberArt-{version}-Windows-AMD64-zenlicense.exe"
    s_path.write_bytes(sentinel_bytes)
    z_path.write_bytes(zen_bytes)
    return s_path, z_path


def _gh_published(version: str) -> dict:
    return {
        "tagName": f"installer-v{version}",
        "isDraft": False,
        "assets": [
            {"name": f"FiberArt-{version}-Windows-AMD64-sentinel.exe", "size": 8},
            {"name": f"FiberArt-{version}-Windows-AMD64-zenlicense.exe", "size": 3},
        ],
    }


class TestSyncInstallers(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.tmp.name)
        self.local_dir = self.tmp_path / "Installers"
        self.lock_path = self.tmp_path / ".sync.lock"
        self.s3 = FakeS3Client(page_size=2)
        self.http = FakeHttpRouter(self.s3)

    def tearDown(self):
        self.tmp.cleanup()

    def test_upload_success_and_reuse(self):
        _make_installers(self.local_dir, "0.25.5")
        rc = si.run_cli(
            ["--version", "0.25.5"],
            s3_client=self.s3,
            bucket_name="fiber-art",
            local_dir=self.local_dir,
            http_get=self.http,
            lock_path=self.lock_path,
        )
        self.assertEqual(rc, 0)
        self.assertEqual(len(self.s3.upload_calls), 2)
        self.assertEqual(len(self.s3.delete_calls), 0)

        # Second run reuses existing objects with 0 uploads
        self.s3.upload_calls.clear()
        rc2 = si.run_cli(
            ["--version", "0.25.5"],
            s3_client=self.s3,
            bucket_name="fiber-art",
            local_dir=self.local_dir,
            http_get=self.http,
            lock_path=self.lock_path,
        )
        self.assertEqual(rc2, 0)
        self.assertEqual(len(self.s3.upload_calls), 0)

    def test_upload_reuses_legacy_local_md5_object_via_stream_sha256(self):
        s_path, z_path = _make_installers(self.local_dir, "0.25.5")
        s_md5 = hashlib.md5(s_path.read_bytes()).hexdigest()
        self.s3.put_fake_object(
            "Installers/FiberArt-0.25.5-Windows-AMD64-sentinel.exe",
            s_path.read_bytes(),
            metadata={"local-md5": s_md5},
        )
        rc = si.run_cli(
            ["--version", "0.25.5"],
            s3_client=self.s3,
            bucket_name="fiber-art",
            local_dir=self.local_dir,
            http_get=self.http,
            lock_path=self.lock_path,
        )
        self.assertEqual(rc, 0)
        self.assertEqual(
            self.s3.upload_calls,
            ["Installers/FiberArt-0.25.5-Windows-AMD64-zenlicense.exe"],
        )

    def test_upload_fails_on_missing_or_empty_file(self):
        _make_installers(self.local_dir, "0.25.5", sentinel_bytes=b"", zen_bytes=b"ZEN")
        rc = si.run_cli(
            ["--version", "0.25.5"],
            s3_client=self.s3,
            bucket_name="fiber-art",
            local_dir=self.local_dir,
            http_get=self.http,
            lock_path=self.lock_path,
        )
        self.assertNotEqual(rc, 0)
        self.assertEqual(self.s3.upload_calls, [])
        self.assertEqual(self.s3.delete_calls, [])

    def test_upload_fails_on_head_permission_error_and_conflict(self):
        _make_installers(self.local_dir, "0.25.5")
        self.s3.head_error_on["Installers/FiberArt-0.25.5-Windows-AMD64-sentinel.exe"] = _client_error("403", "Forbidden")
        rc = si.run_cli(
            ["--version", "0.25.5"],
            s3_client=self.s3,
            bucket_name="fiber-art",
            local_dir=self.local_dir,
            http_get=self.http,
            lock_path=self.lock_path,
        )
        self.assertNotEqual(rc, 0)
        self.assertEqual(self.s3.upload_calls, [])

        # Same size, different SHA-256 conflict
        self.s3.head_error_on.clear()
        self.s3.put_fake_object(
            "Installers/FiberArt-0.25.5-Windows-AMD64-sentinel.exe",
            b"XXXXXXXX",  # 8 bytes, same length as b"SENTINEL"
            metadata={"local-sha256": hashlib.sha256(b"XXXXXXXX").hexdigest()},
        )
        rc2 = si.run_cli(
            ["--version", "0.25.5"],
            s3_client=self.s3,
            bucket_name="fiber-art",
            local_dir=self.local_dir,
            http_get=self.http,
            lock_path=self.lock_path,
        )
        self.assertNotEqual(rc2, 0)
        self.assertEqual(self.s3.upload_calls, [])

    def test_upload_fails_when_second_upload_or_public_url_fails(self):
        _make_installers(self.local_dir, "0.25.5")
        self.s3.upload_error_on["Installers/FiberArt-0.25.5-Windows-AMD64-zenlicense.exe"] = RuntimeError("timeout")
        rc = si.run_cli(
            ["--version", "0.25.5"],
            s3_client=self.s3,
            bucket_name="fiber-art",
            local_dir=self.local_dir,
            http_get=self.http,
            lock_path=self.lock_path,
        )
        self.assertNotEqual(rc, 0)
        self.assertEqual(self.s3.delete_calls, [])

        # Public URL returns wrong content (same size, different SHA-256)
        self.s3.upload_error_on.clear()
        self.http.set_bytes(
            f"{si.CUSTOM_DOMAIN}/Installers/FiberArt-0.25.5-Windows-AMD64-sentinel.exe",
            b"BADBYTES",
        )
        rc2 = si.run_cli(
            ["--version", "0.25.5"],
            s3_client=self.s3,
            bucket_name="fiber-art",
            local_dir=self.local_dir,
            http_get=self.http,
            lock_path=self.lock_path,
        )
        self.assertNotEqual(rc2, 0)
        self.assertEqual(self.s3.delete_calls, [])

    def _setup_r2_for_prune(self, current_ver: str = "0.25.5"):
        _make_installers(self.local_dir, current_ver)
        self.s3.put_fake_object(
            f"Installers/FiberArt-{current_ver}-Windows-AMD64-sentinel.exe",
            b"SENTINEL",
            {"local-sha256": hashlib.sha256(b"SENTINEL").hexdigest()},
        )
        self.s3.put_fake_object(
            f"Installers/FiberArt-{current_ver}-Windows-AMD64-zenlicense.exe",
            b"ZEN",
            {"local-sha256": hashlib.sha256(b"ZEN").hexdigest()},
        )
        # Older managed installers (not present locally)
        self.s3.put_fake_object("Installers/FiberArt-0.25.4-Windows-AMD64-sentinel.exe", b"OLD1")
        self.s3.put_fake_object("Installers/FiberArt-0.25.4-Windows-AMD64-zenlicense.exe", b"OLD2")
        self.s3.put_fake_object("Installers/FiberArt-0.21.5-Windows-AMD64-sentinel.exe", b"OLD3")
        # Protected keys that must NEVER be deleted
        self.s3.put_fake_object("installers/FiberArt-0.25.4-Windows-AMD64-sentinel.exe", b"CASE")
        self.s3.put_fake_object("Installers2/FiberArt-0.25.4-Windows-AMD64-sentinel.exe", b"PREF")
        self.s3.put_fake_object("Installers/sub/FiberArt-0.25.4-Windows-AMD64-sentinel.exe", b"NEST")
        self.s3.put_fake_object("Installers/README.md", b"DOC")
        self.s3.put_fake_object("Installers/OtherApp-0.25.4-Windows-AMD64-sentinel.exe", b"OTHER")

    def test_prune_dry_run_and_execute_with_protected_keys(self):
        self._setup_r2_for_prune("0.25.5")
        self.http.set_json(
            si.DEFAULT_LATEST_VERSION_URL,
            {
                "beta": {
                    "version": "0.25.5",
                    "download_url_sentinel": f"{si.CUSTOM_DOMAIN}/Installers/FiberArt-0.25.5-Windows-AMD64-sentinel.exe",
                    "download_url_zenlicense": f"{si.CUSTOM_DOMAIN}/Installers/FiberArt-0.25.5-Windows-AMD64-zenlicense.exe",
                },
                "stable": {
                    "version": "0.25.4",
                    "download_url_sentinel": "https://github.com/xiaodaxia-2008/FiberArtData/releases/download/installer-v0.25.4/FiberArt-0.25.4-Windows-AMD64-sentinel.exe",
                    "download_url_zenlicense": "https://github.com/xiaodaxia-2008/FiberArtData/releases/download/installer-v0.25.4/FiberArt-0.25.4-Windows-AMD64-zenlicense.exe",
                },
            },
        )
        self.http.set_json(
            si.DEFAULT_LEGACY_VERSION_URL,
            {
                "version": "0.21.5",
                "download_url_sentinel": "https://github.com/xiaodaxia-2008/FiberArtData/releases/download/installer-v0.21.5/FiberArt-0.21.5-Windows-AMD64-sentinel.exe",
                "download_url_zenlicense": "https://github.com/xiaodaxia-2008/FiberArtData/releases/download/installer-v0.21.5/FiberArt-0.21.5-Windows-AMD64-zenlicense.exe",
            },
        )

        # Dry run performs 0 deletes
        rc_dry = si.run_cli(
            ["--version", "0.25.5", "--prune", "--dry-run"],
            s3_client=self.s3,
            bucket_name="fiber-art",
            local_dir=self.local_dir,
            http_get=self.http,
            gh_checker=_gh_published,
            lock_path=self.lock_path,
        )
        self.assertEqual(rc_dry, 0)
        self.assertEqual(self.s3.delete_calls, [])
        self.assertGreater(self.s3.list_calls, 0)

        # Real prune deletes only the 3 older managed keys
        rc = si.run_cli(
            ["--version", "0.25.5", "--prune"],
            s3_client=self.s3,
            bucket_name="fiber-art",
            local_dir=self.local_dir,
            http_get=self.http,
            gh_checker=_gh_published,
            lock_path=self.lock_path,
        )
        self.assertEqual(rc, 0)
        self.assertEqual(
            set(self.s3.delete_calls),
            {
                "Installers/FiberArt-0.21.5-Windows-AMD64-sentinel.exe",
                "Installers/FiberArt-0.25.4-Windows-AMD64-sentinel.exe",
                "Installers/FiberArt-0.25.4-Windows-AMD64-zenlicense.exe",
            },
        )
        # Protected keys and current version keys remain
        self.assertIn("Installers/FiberArt-0.25.5-Windows-AMD64-sentinel.exe", self.s3.objects)
        self.assertIn("Installers/FiberArt-0.25.5-Windows-AMD64-zenlicense.exe", self.s3.objects)
        self.assertIn("installers/FiberArt-0.25.4-Windows-AMD64-sentinel.exe", self.s3.objects)
        self.assertIn("Installers2/FiberArt-0.25.4-Windows-AMD64-sentinel.exe", self.s3.objects)
        self.assertIn("Installers/sub/FiberArt-0.25.4-Windows-AMD64-sentinel.exe", self.s3.objects)
        self.assertIn("Installers/README.md", self.s3.objects)
        self.assertIn("Installers/OtherApp-0.25.4-Windows-AMD64-sentinel.exe", self.s3.objects)

    def test_prune_blocked_when_other_channel_or_legacy_references_old_r2(self):
        self._setup_r2_for_prune("0.25.5")
        # stable at 0.25.5 R2, beta still referencing 0.25.4 R2
        self.http.set_json(
            si.DEFAULT_LATEST_VERSION_URL,
            {
                "stable": {
                    "version": "0.25.5",
                    "download_url_sentinel": f"{si.CUSTOM_DOMAIN}/Installers/FiberArt-0.25.5-Windows-AMD64-sentinel.exe",
                    "download_url_zenlicense": f"{si.CUSTOM_DOMAIN}/Installers/FiberArt-0.25.5-Windows-AMD64-zenlicense.exe",
                },
                "beta": {
                    "version": "0.25.4",
                    "download_url_sentinel": f"{si.CUSTOM_DOMAIN}/Installers/FiberArt-0.25.4-Windows-AMD64-sentinel.exe",
                    "download_url_zenlicense": f"{si.CUSTOM_DOMAIN}/Installers/FiberArt-0.25.4-Windows-AMD64-zenlicense.exe",
                },
            },
        )
        self.http.set_json(si.DEFAULT_LEGACY_VERSION_URL, {"version": "0.21.5"})
        rc = si.run_cli(
            ["--version", "0.25.5", "--prune"],
            s3_client=self.s3,
            bucket_name="fiber-art",
            local_dir=self.local_dir,
            http_get=self.http,
            gh_checker=_gh_published,
            lock_path=self.lock_path,
        )
        self.assertNotEqual(rc, 0)
        self.assertEqual(self.s3.delete_calls, [])

        # Now both channels switched to 0.25.5 R2, but version.json references 0.21.5 R2
        self.http.set_json(
            si.DEFAULT_LATEST_VERSION_URL,
            {
                "stable": {
                    "version": "0.25.5",
                    "download_url_sentinel": f"{si.CUSTOM_DOMAIN}/Installers/FiberArt-0.25.5-Windows-AMD64-sentinel.exe",
                    "download_url_zenlicense": f"{si.CUSTOM_DOMAIN}/Installers/FiberArt-0.25.5-Windows-AMD64-zenlicense.exe",
                },
                "beta": {
                    "version": "0.25.5",
                    "download_url_sentinel": f"{si.CUSTOM_DOMAIN}/Installers/FiberArt-0.25.5-Windows-AMD64-sentinel.exe",
                    "download_url_zenlicense": f"{si.CUSTOM_DOMAIN}/Installers/FiberArt-0.25.5-Windows-AMD64-zenlicense.exe",
                },
            },
        )
        self.http.set_json(
            si.DEFAULT_LEGACY_VERSION_URL,
            {
                "version": "0.21.5",
                "download_url_sentinel": f"{si.CUSTOM_DOMAIN}/Installers/FiberArt-0.21.5-Windows-AMD64-sentinel.exe",
            },
        )
        rc2 = si.run_cli(
            ["--version", "0.25.5", "--prune"],
            s3_client=self.s3,
            bucket_name="fiber-art",
            local_dir=self.local_dir,
            http_get=self.http,
            gh_checker=_gh_published,
            lock_path=self.lock_path,
        )
        self.assertNotEqual(rc2, 0)
        self.assertEqual(self.s3.delete_calls, [])

    def test_prune_blocked_on_stale_version_0_25_10_vs_0_25_9(self):
        self._setup_r2_for_prune("0.25.9")
        self.s3.put_fake_object("Installers/FiberArt-0.25.10-Windows-AMD64-sentinel.exe", b"NEWER")
        rc = si.run_cli(
            ["--version", "0.25.9", "--prune"],
            s3_client=self.s3,
            bucket_name="fiber-art",
            local_dir=self.local_dir,
            http_get=self.http,
            gh_checker=_gh_published,
            lock_path=self.lock_path,
        )
        self.assertNotEqual(rc, 0)
        self.assertEqual(self.s3.delete_calls, [])

    def test_prune_blocked_on_cache_mismatch_or_network_error(self):
        self._setup_r2_for_prune("0.25.5")
        # Stale CDN cache still returning 0.25.4
        self.http.set_json(
            si.DEFAULT_LATEST_VERSION_URL,
            {
                "stable": {
                    "version": "0.25.4",
                    "download_url_sentinel": "https://github.com/...",
                    "download_url_zenlicense": "https://github.com/...",
                }
            },
        )
        self.http.set_json(si.DEFAULT_LEGACY_VERSION_URL, {"version": "0.21.5"})
        rc = si.run_cli(
            ["--version", "0.25.5", "--prune"],
            s3_client=self.s3,
            bucket_name="fiber-art",
            local_dir=self.local_dir,
            http_get=self.http,
            gh_checker=_gh_published,
            lock_path=self.lock_path,
        )
        self.assertNotEqual(rc, 0)
        self.assertEqual(self.s3.delete_calls, [])

        # Network error reading website JSON
        self.http.errors[si.DEFAULT_LATEST_VERSION_URL] = si.SyncError("HTTP 403 Forbidden")
        rc2 = si.run_cli(
            ["--version", "0.25.5", "--prune"],
            s3_client=self.s3,
            bucket_name="fiber-art",
            local_dir=self.local_dir,
            http_get=self.http,
            gh_checker=_gh_published,
            lock_path=self.lock_path,
        )
        self.assertNotEqual(rc2, 0)
        self.assertEqual(self.s3.delete_calls, [])

    def test_prune_partial_delete_failure_and_idempotent_retry(self):
        self._setup_r2_for_prune("0.25.5")
        self.http.set_json(
            si.DEFAULT_LATEST_VERSION_URL,
            {
                "stable": {
                    "version": "0.25.5",
                    "download_url_sentinel": f"{si.CUSTOM_DOMAIN}/Installers/FiberArt-0.25.5-Windows-AMD64-sentinel.exe",
                    "download_url_zenlicense": f"{si.CUSTOM_DOMAIN}/Installers/FiberArt-0.25.5-Windows-AMD64-zenlicense.exe",
                }
            },
        )
        self.http.set_json(si.DEFAULT_LEGACY_VERSION_URL, {"version": "0.21.5"})
        self.s3.delete_error_on["Installers/FiberArt-0.25.4-Windows-AMD64-zenlicense.exe"] = _client_error("500", "Internal")

        rc1 = si.run_cli(
            ["--version", "0.25.5", "--prune"],
            s3_client=self.s3,
            bucket_name="fiber-art",
            local_dir=self.local_dir,
            http_get=self.http,
            gh_checker=_gh_published,
            lock_path=self.lock_path,
        )
        self.assertNotEqual(rc1, 0)
        self.assertNotIn("Installers/FiberArt-0.25.4-Windows-AMD64-sentinel.exe", self.s3.objects)
        self.assertIn("Installers/FiberArt-0.25.4-Windows-AMD64-zenlicense.exe", self.s3.objects)

        # Retry succeeds
        self.s3.delete_error_on.clear()
        rc2 = si.run_cli(
            ["--version", "0.25.5", "--prune"],
            s3_client=self.s3,
            bucket_name="fiber-art",
            local_dir=self.local_dir,
            http_get=self.http,
            gh_checker=_gh_published,
            lock_path=self.lock_path,
        )
        self.assertEqual(rc2, 0)
        self.assertNotIn("Installers/FiberArt-0.25.4-Windows-AMD64-zenlicense.exe", self.s3.objects)

    def test_concurrent_lock_blocks_second_instance(self):
        with si.LocalSyncLock(self.lock_path):
            with self.assertRaises(si.SyncError):
                with si.LocalSyncLock(self.lock_path):
                    pass


if __name__ == "__main__":
    unittest.main(verbosity=2)
