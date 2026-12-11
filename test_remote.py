"""Unit tests for fastdl_remote.py: snapshot sanitization, remote command execution, and RPC calls."""
import threading
import unittest

import fastdl_remote


class FakeAccount:
    def __init__(self, device="a" * 32, allowed=True):
        self.required = True
        self._allowed = allowed
        self.lock = threading.RLock()
        self.s = {"device": device}
        self.calls = []
        self.responses = {}

    def allowed(self):
        return self._allowed

    def call_rpc(self, name, body=None):
        self.calls.append((name, body))
        handler = self.responses.get(name)
        if callable(handler):
            return handler(body)
        return handler


class RemoteTests(unittest.TestCase):
    def test_snapshot_strips_paths_and_credentials_and_computes_eta(self):
        items = [
            {
                "id": "dl1", "name": "ubuntu.iso", "url": "https://user:secret@releases.ubuntu.com/ubuntu.iso",
                "dest": r"C:\Users\Secret\Downloads\ubuntu.iso", "cookie": "sid=123",
                "size": 1000, "done": 400, "speed": 200, "status": "downloading", "kind": "download", "active": 8,
            },
            {
                "id": "dl2", "name": "local.bin", "url": "file:///C:/secret.txt",
                "size": 50, "done": 50, "speed": 0, "status": "done", "kind": "download", "active": 0,
            },
        ]
        snaps, speed, active = fastdl_remote.build_snapshot(items)
        self.assertEqual(speed, 200)
        self.assertEqual(active, 1)
        self.assertEqual(len(snaps), 2)
        self.assertEqual(snaps[0]["url"], "https://releases.ubuntu.com/ubuntu.iso")
        self.assertEqual(snaps[0]["eta"], 3)
        self.assertEqual(snaps[0]["conns"], 8)
        self.assertNotIn("dest", snaps[0])
        self.assertNotIn("cookie", snaps[0])
        self.assertEqual(snaps[1]["url"], "")

    def test_heartbeat_claims_and_executes_commands_and_acks(self):
        acc = FakeAccount()
        events = []
        hb_count = {"n": 0}

        def on_hb(body):
            hb_count["n"] += 1
            if hb_count["n"] == 1:
                return {
                    "ok": True,
                    "commands": [
                        {"id": "cmd-1", "from_device_name": "Galaxy A34", "action": "add", "url": "https://example.com/file.zip"},
                        {"id": "cmd-2", "from_device_name": "Galaxy A34", "action": "pause", "download_id": "dl1"},
                        {"id": "cmd-3", "from_device_name": "Galaxy A34", "action": "cancel", "download_id": "missing"},
                        {"id": "cmd-4", "from_device_name": "Galaxy A34", "action": "pause_all"},
                    ],
                }
            return {"ok": True, "commands": []}

        acc.responses["/rest/v1/rpc/remote_heartbeat"] = on_hb
        acc.responses["/rest/v1/rpc/remote_ack_command"] = {"ok": True}

        r = fastdl_remote.Remote(
            acc,
            get_downloads=lambda: [],
            add_url=lambda u, src: events.append(("add", u, src)),
            pause_dl=lambda did: events.append(("pause", did)) or True,
            resume_dl=lambda did: True,
            cancel_dl=lambda did: did == "dl1",
            pause_all=lambda: events.append(("pause_all",)),
            notify=lambda t, m: events.append(("notify", t)),
        )
        r.heartbeat()

        self.assertIn(("add", "https://example.com/file.zip", "Galaxy A34"), events)
        self.assertIn(("pause", "dl1"), events)
        self.assertIn(("pause_all",), events)
        acks = [b for name, b in acc.calls if name == "/rest/v1/rpc/remote_ack_command"]
        self.assertEqual(len(acks), 4)
        by_id = {a["p_command_id"]: a["p_status"] for a in acks}
        self.assertEqual(by_id["cmd-1"], "done")
        self.assertEqual(by_id["cmd-2"], "done")
        self.assertEqual(by_id["cmd-3"], "failed")
        self.assertEqual(by_id["cmd-4"], "done")
        # Follow-up snapshot push happens automatically after commands execute
        self.assertEqual(hb_count["n"], 2)

    def test_send_command_validation_and_sanitization(self):
        acc = FakeAccount()
        acc.responses["/rest/v1/rpc/remote_send_command"] = {"ok": True, "id": "u1", "status": "pending"}
        r = fastdl_remote.Remote(acc, lambda: [], lambda u, s: None, lambda d: True, lambda d: True, lambda d: True, lambda: None)

        with self.assertRaises(ValueError):
            r.send_command("short", "add", url="https://example.com/a.zip")
        with self.assertRaises(ValueError):
            r.send_command("b" * 32, "add", url="file:///C:/secret.txt")
        with self.assertRaises(ValueError):
            r.send_command("b" * 32, "pause", download_id="")

        res = r.send_command("b" * 32, "add", url="https://user:pw@example.com/a.zip")
        self.assertTrue(res["ok"])
        name, body = acc.calls[-1]
        self.assertEqual(name, "/rest/v1/rpc/remote_send_command")
        self.assertEqual(body["p_url"], "https://example.com/a.zip")
        self.assertEqual(body["p_action"], "add")


if __name__ == "__main__":
    unittest.main()
