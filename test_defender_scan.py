"""python -m unittest test_defender_scan - Options > scan finished downloads (Windows Defender), Defender simulated."""
import os, subprocess, tempfile, types, unittest
from unittest import mock

import fastdl

fastdl.SETTINGS_FILE = os.path.join(tempfile.mkdtemp(), "settings.json")  # never the user's real settings


class DefenderScan(unittest.TestCase):
    def setUp(self):
        self.file = tempfile.NamedTemporaryFile(delete=False, suffix=".zip")
        self.file.close()
        self.addCleanup(os.remove, self.file.name)

    def scan(self, code=None, error=None):
        def run(cmd, **kw):
            self.cmd = cmd
            if error:
                raise error
            return types.SimpleNamespace(returncode=code)
        with mock.patch.object(fastdl, "os") as os_mock, mock.patch.object(fastdl.subprocess, "run", run):
            os_mock.name, os_mock.path = "nt", os.path  # as on Windows, with Defender present
            with mock.patch.object(fastdl.os.path, "isfile", lambda p: True):
                return fastdl.defender_scan(self.file.name)

    def test_threat_is_reported(self):
        self.assertFalse(self.scan(code=2))
        self.assertEqual(self.cmd[1:6], ["-Scan", "-ScanType", "3", "-File", os.path.abspath(self.file.name)])

    def test_clean_failed_or_slow_scans_keep_the_download(self):
        self.assertTrue(self.scan(code=0))
        self.assertTrue(self.scan(code=1))  # Defender switched off / another antivirus: not a threat
        self.assertTrue(self.scan(error=subprocess.TimeoutExpired("MpCmdRun", 900)))
        self.assertTrue(self.scan(error=OSError("not found")))

    def test_flagged_download_is_marked_and_never_opened(self):
        d = types.SimpleNamespace(status="done", dest=self.file.name, name="x.zip", url="u", error=None, on_done="open")
        d.run = lambda: None
        m = fastdl.Manager.__new__(fastdl.Manager)
        m.kick = m.power_check = lambda: None
        opened = []
        m.finished = lambda d: opened.append(d)
        fastdl.settings(scan_done=True)
        self.addCleanup(fastdl.settings, scan_done=False)
        with mock.patch.object(fastdl, "verify", lambda d: None), mock.patch.object(fastdl, "notify", lambda *a: None), \
                mock.patch.object(fastdl, "defender_scan", lambda p: False):
            m._go(d)
        self.assertEqual((d.status, opened), ("error", []))
        self.assertIn("Windows Defender", d.error)
        d.status = "done"
        with mock.patch.object(fastdl, "verify", lambda d: None), mock.patch.object(fastdl, "defender_scan", lambda p: True):
            m._go(d)
        self.assertEqual((d.status, opened), ("done", [d]))


if __name__ == "__main__":
    unittest.main()
