"""Unit tests for fastdl_sync.py (portable settings, secret stripping, history sync, account isolation)."""
import os
import tempfile
import unittest

import fastdl_sync


class FakeAccount:
    def __init__(self, email="user@example.com", allowed=True, rpc_handler=None):
        self.required = True
        self._email = email
        self._allowed = allowed
        self.rpc_handler = rpc_handler
        self.calls = []

    def allowed(self):
        return self._allowed

    def state(self):
        return {"email": self._email, "allowed": self._allowed}

    def device_name(self):
        return "Test-PC"

    def call_rpc(self, path, body):
        self.calls.append((path, body))
        if self.rpc_handler:
            return self.rpc_handler(path, body)
        return None


class SyncTests(unittest.TestCase):
    def test_sanitize_url_strips_credentials_and_rejects_local_paths(self):
        self.assertEqual(
            fastdl_sync.sanitize_url("https://alice:s3cr3t@example.com:8443/file.zip?a=1"),
            "https://example.com:8443/file.zip?a=1",
        )
        self.assertEqual(fastdl_sync.sanitize_url("magnet:?xt=urn:btih:abc123"), "magnet:?xt=urn:btih:abc123")
        self.assertEqual(fastdl_sync.sanitize_url(r"C:\Users\Admin\.fastdl\abc.torrent"), "")
        self.assertEqual(fastdl_sync.sanitize_url("file:///etc/passwd"), "")

    def test_extract_portable_settings_never_includes_secrets_or_local_paths(self):
        opts = {
            "theme": "light", "conns": 16, "max_active": 4, "global_limit": 512000,
            "multilink": True, "ask_browser": False, "skip_smaller_mb": 2.5, "skip_types": "jpg png",
            "close_done": True, "dns_fallback": True, "scan_done": True,
            # Must NEVER leak:
            "folder": r"C:\Users\Secret\Downloads", "default_folder": r"C:\Users\Secret\Downloads",
            "proxy": "http://bob:hunter2@proxy.local:8080",
            "cookies_browser": "firefox", "cookies_file": r"C:\Users\Secret\cookies.txt",
            "autostart": True, "update_url": "https://evil.invalid/u.json",
        }
        raw = {
            "schedule": {"enabled": True, "start": "23:00", "stop": "06:00", "days": [0, 1, 2]},
            "categories": ["Games", "ISOs"],
            "cat_paths": {"Games": r"D:\Games"},
            "recent": [r"D:\Games"],
        }
        shared, win = fastdl_sync.extract_portable_settings(opts, raw)
        blob = str(shared) + str(win)
        for forbidden in ("Secret", "hunter2", "proxy", "cookies", "cat_paths", "recent", "autostart", "update_url", "D:\\"):
            self.assertNotIn(forbidden, blob)
        self.assertEqual(shared, {"theme": "light", "conns": 16, "max_active": 4})
        self.assertEqual(win["global_limit"], 512000)
        self.assertEqual(win["categories"], ["Games", "ISOs"])
        self.assertEqual(win["schedule"]["start"], "23:00")

    def test_validate_incoming_settings_rejects_unsafe_keys_and_clamps(self):
        updates = fastdl_sync.validate_incoming_settings(
            {"theme": "neon", "conns": 999, "max_active": 0, "folder": r"\\evil\share"},
            {"global_limit": -5, "proxy": "http://evil:1", "skip_types": "JPG! png", "scan_done": True},
        )
        self.assertNotIn("theme", updates)
        self.assertNotIn("folder", updates)
        self.assertNotIn("proxy", updates)
        self.assertEqual(updates["conns"], 32)
        self.assertEqual(updates["max_active"], 1)
        self.assertEqual(updates["global_limit"], 0)
        self.assertEqual(updates["skip_types"], "jpg png")
        self.assertTrue(updates["scan_done"])

    def test_pull_applies_newer_cloud_settings_and_merges_remote_history(self):
        tmp = tempfile.mkdtemp()
        applied = {}
        opts = {"theme": "dark", "conns": 8, "max_active": 3, "sync_enabled": True}
        downloads = [
            {"id": "w1", "url": "https://user:pw@files.test/a.iso", "name": "a.iso", "size": 1024, "kind": "download", "status": "done", "added": 1700000000},
            {"id": "w2", "url": r"C:\local\file.torrent", "name": "file.torrent", "size": 100, "kind": "torrent", "status": "done", "added": 1700000001},
        ]

        def rpc(path, body):
            if path.endswith("/sync_pull"):
                return {
                    "settings": {"shared": {"theme": "light", "conns": 12}, "windows": {"scan_done": True}, "android": {"quality": "720"}},
                    "settings_updated_at": "2026-12-10T20:00:00Z",
                    "history": [
                        {"item_id": "a1", "url": "https://youtube.com/watch?v=1", "name": "Clip.mp4", "size": 5000, "kind": "video", "status": "done", "platform": "android", "device_name": "Galaxy S24", "added_at": "2026-12-10T19:50:00Z", "updated_at": "2026-12-10T19:50:00Z", "deleted": False},
                    ],
                    "server_time": "2026-12-10T20:05:00Z",
                }
            if path.endswith("/sync_push"):
                return {"ok": True, "server_time": "2026-12-10T20:05:01Z"}
            return None

        acc = FakeAccount(rpc_handler=rpc)
        sync = fastdl_sync.Sync(tmp, acc, lambda: downloads, lambda: opts, lambda: {}, lambda u: applied.update(u))
        st = sync.sync_now()

        self.assertEqual(applied["theme"], "light")
        self.assertEqual(applied["conns"], 12)
        self.assertTrue(applied["scan_done"])
        # Push should have stripped credentials and skipped the local .torrent path
        push_call = next(b for p, b in acc.calls if p.endswith("/sync_push"))
        self.assertIsNone(push_call["p_shared"])  # remote settings won, so didn't overwrite cloud
        urls = [r["url"] for r in push_call["p_history"]]
        self.assertEqual(urls, ["https://files.test/a.iso"])
        # State merges remote Android item + local Windows item
        ids = {r["item_id"] for r in st["history"]}
        self.assertEqual(ids, {"a1", "w1"})

    def test_tombstone_delete_and_clear_and_account_switch(self):
        tmp = tempfile.mkdtemp()
        opts = {"theme": "dark", "conns": 8, "max_active": 3, "sync_enabled": True}

        def rpc(path, body):
            if path.endswith("/sync_pull"):
                return {"settings": None, "settings_updated_at": None, "history": [], "server_time": "2026-12-10T20:00:00Z"}
            return {"ok": True, "server_time": "2026-12-10T20:00:01Z"}

        acc = FakeAccount(email="one@example.com", rpc_handler=rpc)
        sync = fastdl_sync.Sync(tmp, acc, lambda: [], lambda: opts, lambda: {}, lambda u: None)
        sync.note_deleted("old1")
        sync.sync_now()
        push_call = next(b for p, b in acc.calls if p.endswith("/sync_push"))
        self.assertTrue(any(r["item_id"] == "old1" and r["deleted"] for r in push_call["p_history"]))
        self.assertEqual(sync.s["tombstones"], {})  # flushed after push

        # Seed cache, then switch account -> cache must reset
        sync.s["history"]["x1"] = {"item_id": "x1", "url": "https://a.test/x", "name": "x", "added_at": "2026-12-10T10:00:00Z", "deleted": False}
        acc._email = "two@example.com"
        sync.sync_now()
        self.assertEqual(sync.state()["count"], 0)

        # Clear cloud history
        res = sync.clear_cloud_history()
        self.assertTrue(res["ok"])
        self.assertTrue(any(p.endswith("/sync_clear_history") for p, _ in acc.calls))


if __name__ == "__main__":
    unittest.main()
