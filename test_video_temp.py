"""Stream working folders, completion cleanup, and pause/resume preservation."""
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import fastdl


class VideoTempTests(unittest.TestCase):
    def run_stream(self, download, mode='finish'):
        observed = {}
        class Extractor:
            def __init__(self, options):
                self.params = options
            def __enter__(self):
                return self
            def __exit__(self, *args):
                pass
            def prepare_filename(self, info):
                return os.path.join(self.params['paths']['home'], 'fixture.mp4')
            def extract_info(self, *args, **kwargs):
                return {'id': 'fixture', 'title': 'Fixture', 'ext': 'mp4', 'protocol': 'm3u8_native'}
            def process_ie_result(self, info, download=True):
                import yt_dlp
                work = Path(self.params['paths']['temp'])
                work.mkdir(parents=True, exist_ok=True)
                part = work / 'fixture.mp4.part'
                observed.update(work=work, previous=part.read_bytes() if part.exists() else None)
                part.write_bytes(b'partial bytes')
                (work / 'fixture.mp4.part-Frag1').write_bytes(b'fragment')
                (work / 'fixture.mp4.ytdl').write_text('{}')
                if mode == 'pause':
                    owner.stop.set()
                    raise yt_dlp.utils.DownloadCancelled()
                if mode == 'error':
                    raise IOError('server unavailable')
                output = Path(self.prepare_filename(info))
                output.write_bytes(b'completed video')
                for callback in self.params['post_hooks']:
                    callback(str(output))
        owner = download
        with patch('yt_dlp.YoutubeDL', Extractor), patch.object(fastdl, 'find_tool', return_value='ffmpeg'), patch.object(fastdl, 'ytdlp_auth', return_value={}):
            download.run()
        return observed

    def test_finished_video_keeps_only_final_output_and_preserves_sibling_job(self):
        with tempfile.TemporaryDirectory() as folder:
            download = fastdl.Video('https://example.test/master.m3u8', folder)
            sibling = fastdl.Video('https://example.test/other.m3u8', folder)
            keep = Path(sibling._stream_temp_folder()) / 'keep.part'
            keep.write_bytes(b'unrelated job')
            observed = self.run_stream(download)
            self.assertEqual(download.status, 'done', download.error)
            self.assertEqual(Path(download.dest).read_bytes(), b'completed video')
            self.assertFalse(observed['work'].exists())
            self.assertEqual(keep.read_bytes(), b'unrelated job')
            self.assertEqual({p.name for p in Path(folder).iterdir()}, {'.fastdl', 'fixture.mp4'})

    def test_paused_download_reuses_work_after_restart(self):
        with tempfile.TemporaryDirectory() as folder:
            download = fastdl.Video('https://example.test/master.m3u8', folder)
            before = self.run_stream(download, 'pause')
            self.assertEqual(download.status, 'paused')
            self.assertTrue((before['work'] / 'fixture.mp4.ytdl').exists())
            resumed = fastdl.Video(download.url, folder)
            resumed.id = download.id  # persisted download identity on restart
            after = self.run_stream(resumed)
            self.assertEqual(after['work'], before['work'])
            self.assertEqual(after['previous'], b'partial bytes')
            self.assertEqual(resumed.status, 'done', resumed.error)

    def test_error_preserves_resume_files(self):
        with tempfile.TemporaryDirectory() as folder:
            download = fastdl.Video('https://example.test/master.m3u8', folder)
            observed = self.run_stream(download, 'error')
            self.assertEqual(download.status, 'error')
            self.assertTrue((observed['work'] / 'fixture.mp4.part').exists())

    def test_old_parts_are_resumed_in_the_original_folder(self):
        with tempfile.TemporaryDirectory() as folder:
            output = Path(folder) / 'Movie [123].mp4'
            part = Path(str(output) + '.part-Frag10')
            part.write_bytes(b'old resume data')
            download = fastdl.Video('https://example.test/master.m3u8', folder)
            self.assertEqual(download._stream_temp_folder(str(output)), folder)
            self.assertEqual(part.read_bytes(), b'old resume data')

    def test_delete_with_files_cleans_work_before_final_filename_is_known(self):
        with tempfile.TemporaryDirectory() as folder:
            download = fastdl.Video('https://example.test/master.m3u8', folder)
            work = Path(download._stream_temp_folder())
            (work / 'fragment.part').write_bytes(b'partial')
            download.status = 'paused'
            fastdl.Manager._delete_files(download)
            self.assertIsNone(download.dest)
            self.assertFalse(work.exists())


if __name__ == '__main__':
    unittest.main()
