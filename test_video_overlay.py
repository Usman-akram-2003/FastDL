"""A stale downloaded yt-dlp must not shadow a fixed bundled copy."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import fastdl


class VideoOverlayTests(unittest.TestCase):
    def check_version(self, external):
        with tempfile.TemporaryDirectory() as directory:
            package = Path(directory) / 'yt_dlp'
            package.mkdir()
            (package / 'version.py').write_text(f'__version__ = {external!r}\n', encoding='utf-8')
            with patch('importlib.metadata.version', return_value='2026.10.26'):
                return fastdl.newer_video_overlay(directory)

    def test_older_helper_does_not_downgrade(self):
        self.assertFalse(self.check_version('2026.08.19'))

    def test_equal_version_uses_bundle(self):
        self.assertFalse(self.check_version('2026.10.26'))

    def test_newer_helper_is_accepted(self):
        self.assertTrue(self.check_version('2026.11.01'))

    def test_missing_helper_uses_bundle(self):
        with tempfile.TemporaryDirectory() as directory:
            self.assertFalse(fastdl.newer_video_overlay(directory))

    def test_version_inspection_does_not_execute_overlay(self):
        with tempfile.TemporaryDirectory() as directory:
            package = Path(directory) / 'yt_dlp'
            package.mkdir()
            marker = Path(directory) / 'executed'
            code = f'__version__ = __import__("pathlib").Path({str(marker)!r}).touch()\n'
            (package / 'version.py').write_text(code, encoding='utf-8')
            with patch('importlib.metadata.version', return_value='2026.10.26'):
                self.assertFalse(fastdl.newer_video_overlay(directory))
            self.assertFalse(marker.exists())


if __name__ == '__main__':
    unittest.main()
