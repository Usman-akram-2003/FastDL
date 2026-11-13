"""Exact and estimated menu sizes without external requests."""
import unittest
from unittest.mock import MagicMock, patch

import fastdl


class QualitySizeTests(unittest.TestCase):
    def test_exact_size_wins(self):
        self.assertEqual(fastdl.format_size({'filesize': 12345, 'filesize_approx': 99999, 'tbr': 100}, {'duration': 60}), (12345, False))

    def test_reported_estimate_is_marked(self):
        self.assertEqual(fastdl.format_size({'filesize_approx': 12345}, {}), (12345, True))

    def test_hls_bitrate_duration_estimate(self):
        info = {'duration': 600, 'formats': [
            {'format_id': 'v', 'height': 720, 'vcodec': 'h264', 'acodec': 'none', 'ext': 'mp4', 'tbr': 800},
            {'format_id': 'a', 'vcodec': 'none', 'acodec': 'aac', 'ext': 'm4a', 'abr': 128},
        ]}
        items = fastdl.quality_items(info)
        self.assertEqual(items[0]['size'], 69_600_000)
        self.assertTrue(items[0]['size_approx'])
        self.assertEqual(items[1]['size'], 9_600_000)

    def test_partial_merged_size_is_not_a_total(self):
        info = {'formats': [
            {'format_id': 'v', 'height': 720, 'vcodec': 'h264', 'acodec': 'none', 'ext': 'mp4'},
            {'format_id': 'a', 'vcodec': 'none', 'acodec': 'aac', 'ext': 'm4a', 'filesize': 1000},
        ]}
        self.assertIsNone(fastdl.quality_items(info)[0]['size'])

    def test_live_and_invalid_metadata_have_no_guessed_total(self):
        self.assertEqual(fastdl.format_size({'tbr': 100}, {'duration': 60, 'is_live': True}), (None, False))
        for value in (None, -1, 'invalid', float('nan'), float('inf')):
            with self.subTest(value=value):
                self.assertEqual(fastdl.format_size({'tbr': value}, {'duration': 60}), (None, False))

    def test_range_probe_uses_total_not_response_length(self):
        response = MagicMock(status=206, headers={'Content-Range': 'bytes 0-0/2345678', 'Content-Length': '1', 'Content-Type': 'video/mp4'})
        response.__enter__.return_value = response
        fmt = {'url': 'https://cdn.example/video.mp4', 'protocol': 'https'}
        with patch.object(fastdl.urllib.request, 'urlopen', return_value=response) as opened:
            fastdl.probe_quality_sizes({'formats': [fmt]})
        self.assertEqual(fmt['filesize'], 2345678)
        self.assertEqual(opened.call_args.args[0].get_header('Range'), 'bytes=0-0')
        response.read.assert_not_called()

    def test_playlist_length_is_not_movie_size(self):
        response = MagicMock(status=200, headers={'Content-Length': '5000', 'Content-Type': 'application/x-mpegURL'})
        response.__enter__.return_value = response
        fmt = {'url': 'https://cdn.example/master', 'protocol': 'https'}
        with patch.object(fastdl.urllib.request, 'urlopen', return_value=response):
            fastdl.probe_quality_sizes({'formats': [fmt]})
        self.assertNotIn('filesize', fmt)

    def test_failed_probe_keeps_qualities_available(self):
        info = {'formats': [{'format_id': 'hd', 'url': 'https://cdn.example/video.mp4', 'protocol': 'https', 'ext': 'mp4'}]}
        with patch.object(fastdl.urllib.request, 'urlopen', side_effect=TimeoutError('slow CDN')):
            items = fastdl.quality_items(info, probe_sizes=True)
        self.assertEqual(items[0]['format'], 'hd')
        self.assertIsNone(items[0]['size'])


if __name__ == '__main__':
    unittest.main()
