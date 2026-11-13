"""Quality lookup regression tests without contacting video sites."""
import os
import tempfile
import unittest
from unittest.mock import patch

import fastdl


class QualityLookupTests(unittest.TestCase):
    def test_youtube_qualities_without_playback(self):
        metadata = {"title": "Paused video", "formats": [
            {"format_id": "22", "height": 720, "vcodec": "avc1", "acodec": "aac",
             "ext": "mp4", "protocol": "https"},
            {"format_id": "18", "height": 360, "vcodec": "avc1", "acodec": "aac",
             "ext": "mp4", "protocol": "https"},
        ]}
        with patch('yt_dlp.YoutubeDL') as factory, patch.object(fastdl, 'ytdlp_auth', return_value={}):
            extractor = factory.return_value.__enter__.return_value
            extractor.extract_info.return_value = metadata
            extractor.process_ie_result.side_effect = lambda raw, download=False: raw
            menu = fastdl.formats('https://www.youtube.com/watch?v=example', streams=[])
            self.assertEqual(len(menu['items']), 2)
            self.assertIn('720p', menu['items'][0]['label'])
            options = factory.call_args.args[0]
            self.assertEqual(options['extractor_retries'], 0)
            self.assertEqual(options['retries'], 0)
            self.assertLessEqual(options['socket_timeout'], 8)
            extractor.extract_info.assert_called_once_with(
                'https://www.youtube.com/watch?v=example', download=False, process=False)

    def test_slow_lookup_is_answered_from_cache_when_asked_again(self):
        metadata = {"title": "T", "formats": [{"format_id": "18", "height": 360, "vcodec": "avc1", "acodec": "aac",
                                              "ext": "mp4", "protocol": "https"}]}
        fastdl.FORMATS_CACHE.clear()
        with patch('yt_dlp.YoutubeDL') as factory, patch.object(fastdl, 'ytdlp_auth', return_value={}), \
                patch.object(fastdl, 'FORMATS_CACHE_MIN', 0):
            extractor = factory.return_value.__enter__.return_value
            extractor.extract_info.return_value = metadata
            extractor.process_ie_result.side_effect = lambda raw, download=False: raw
            page = 'https://www.youtube.com/watch?v=cached'
            first = fastdl.formats(page, streams=[])
            # playback chunks come and go while the page plays: they must not make this a different question
            again = fastdl.formats(page, streams=[{'url': 'https://cdn.example/seg42.ts', 'isSegment': True}])
            self.assertIs(first, again)
            extractor.extract_info.assert_called_once()
            fastdl.formats(page, streams=[{'url': 'https://cdn.example/new.m3u8', 'manifest': True}])
            self.assertEqual(extractor.extract_info.call_count, 2, 'a newly found stream is a new question')
        fastdl.FORMATS_CACHE.clear()

    def download_after_lookup(self, fast_side_effect=None):
        """Menu lookup, then the download of the same page, with a stand-in for yt-dlp that counts its extractions."""
        raw = {'id': 'x', 'title': 'Clip', 'ext': 'mp4', 'extractor': 'Fake', 'webpage_url': 'https://video.example/watch/1',
               'formats': [{'format_id': '18', 'height': 360, 'vcodec': 'avc1', 'acodec': 'aac', 'ext': 'mp4',
                            'protocol': 'https', 'url': 'https://cdn.example/v.mp4'}]}
        counts = {'extract': 0, 'process': 0}

        class Fake:
            def __init__(self, options):
                self.params = options
            def __enter__(self):
                return self
            def __exit__(self, *a):
                pass
            def extract_info(self, url, download=True, process=True):
                counts['extract'] += 1
                import copy
                found = copy.deepcopy(raw)
                return found if not process else self.process_ie_result(found, download)
            def process_ie_result(self, info, download=True):
                counts['process'] += 1
                f = info['formats'][0]
                return {**info, 'requested_formats': [f]}
            def prepare_filename(self, info):
                return os.path.join(self.params['paths']['home'], 'Clip.mp4')

        page = 'https://video.example/watch/1'
        fastdl.INFO_CACHE.clear()
        fastdl.FORMATS_CACHE.clear()
        with tempfile.TemporaryDirectory() as folder, patch('yt_dlp.YoutubeDL', Fake), \
                patch.object(fastdl, 'ytdlp_auth', return_value={}), patch.object(fastdl, 'is_video_site', return_value=True), \
                patch.object(fastdl, 'find_tool', return_value='ffmpeg'), patch.object(fastdl.Video, '_check_space'), \
                patch.object(fastdl.Video, '_fast', side_effect=fast_side_effect) as fast:
            menu = fastdl.formats(page, streams=[])
            self.assertEqual(menu['items'][0]['format'], '18')
            self.assertIn(page, fastdl.INFO_CACHE)
            video = fastdl.Video(page, folder)
            video._run()
            return counts, fast

    def test_download_reuses_the_menus_extraction(self):
        counts, fast = self.download_after_lookup()
        self.assertEqual(counts['extract'], 1, 'the download must not extract the page a second time')
        self.assertEqual(counts['process'], 2, 'format selection still runs for the download itself')
        fast.assert_called_once()

    def test_a_refused_link_is_looked_up_again(self):
        counts, fast = self.download_after_lookup(fast_side_effect=[IOError('HTTP Error 403'), None])
        self.assertEqual(counts['extract'], 2, 'kept links are dropped after a 403 and fetched fresh')
        self.assertEqual(fast.call_count, 2)

    def test_youtube_lookup_skips_hls_but_falls_back_when_nothing_direct_is_left(self):
        hls_only = {'title': 'Live', 'formats': [{'format_id': 'h1', 'height': 720, 'vcodec': 'avc1', 'acodec': 'aac',
                                                 'ext': 'mp4', 'protocol': 'm3u8_native', 'url': 'https://x/i.m3u8'}]}
        direct = {'title': 'Clip', 'formats': [{'format_id': '18', 'height': 360, 'vcodec': 'avc1', 'acodec': 'aac',
                                               'ext': 'mp4', 'protocol': 'https', 'url': 'https://x/v.mp4'}]}
        for raw, calls in ((direct, 1), (hls_only, 2)):
            fastdl.FORMATS_CACHE.clear(); fastdl.INFO_CACHE.clear()
            with patch('yt_dlp.YoutubeDL') as factory, patch.object(fastdl, 'ytdlp_auth', return_value={}):
                extractor = factory.return_value.__enter__.return_value
                extractor.extract_info.return_value = raw
                extractor.process_ie_result.side_effect = lambda r, download=False: r
                menu = fastdl.formats('https://www.youtube.com/watch?v=skip', streams=[])
                self.assertTrue(menu['items'][0]['format'], menu)
                self.assertEqual(extractor.extract_info.call_count, calls)
                first = factory.call_args_list[0].args[0]
                self.assertEqual(first['extractor_args'], {'youtube': {'skip': ['hls']}})
                if calls == 2:
                    self.assertNotIn('extractor_args', factory.call_args_list[1].args[0])
        fastdl.FORMATS_CACHE.clear(); fastdl.INFO_CACHE.clear()

    def test_kept_extraction_expires(self):
        fastdl.INFO_CACHE['https://old.example/v'] = (fastdl.time.monotonic() - fastdl.INFO_KEEP - 1, {'formats': [1]})
        self.assertIsNone(fastdl.recall_extraction('https://old.example/v'))
        fastdl.INFO_CACHE.clear()

    def test_failed_lookup_is_not_cached(self):
        fastdl.FORMATS_CACHE.clear()
        with patch('yt_dlp.YoutubeDL') as factory, patch.object(fastdl, 'ytdlp_auth', return_value={}), \
                patch.object(fastdl, 'FORMATS_CACHE_MIN', 0):
            extractor = factory.return_value.__enter__.return_value
            extractor.extract_info.side_effect = TimeoutError('timed out')
            for _ in range(2):
                self.assertTrue(fastdl.formats('https://www.youtube.com/watch?v=failing')['error'])
            self.assertEqual(extractor.extract_info.call_count, 2)
        fastdl.FORMATS_CACHE.clear()

    def test_lookup_error_still_offers_download(self):
        with patch('yt_dlp.YoutubeDL') as factory, patch.object(fastdl, 'ytdlp_auth', return_value={}):
            factory.return_value.__enter__.return_value.extract_info.side_effect = TimeoutError('timed out')
            menu = fastdl.formats('https://www.youtube.com/watch?v=example')
            self.assertTrue(menu['error'])
            self.assertEqual(menu['items'][0]['label'], 'Best quality')


if __name__ == '__main__':
    unittest.main()
