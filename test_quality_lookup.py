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

    def test_extension_cookie_header_skips_locked_browser_db_and_recovers_on_lock(self):
        with patch.object(fastdl, 'settings', return_value={'cookies_browser': 'chrome', 'cookies_file': ''}):
            self.assertEqual(fastdl.ytdlp_auth(), {'cookiesfrombrowser': ('chrome',)})
            self.assertEqual(fastdl.ytdlp_auth({'Cookie': 'SAPISID=123'}), {}, 'extension Cookie must bypass locked Chrome DB')
        # When cookiesfrombrowser fails with Chrome DB lock, formats() retries once without it
        good = {'title': 'Clip', 'formats': [{'format_id': '18', 'height': 360, 'vcodec': 'avc1', 'acodec': 'aac',
                                              'ext': 'mp4', 'protocol': 'https'}]}
        seen_opts = []
        class FakeYDL:
            def __init__(self, opts):
                seen_opts.append(opts)
                self.opts = opts
            def __enter__(self):
                return self
            def __exit__(self, *a):
                pass
            def extract_info(self, url, download=False, process=False):
                if self.opts.get('cookiesfrombrowser'):
                    raise RuntimeError('ERROR: Could not copy Chrome cookie database')
                return good
            def process_ie_result(self, raw, download=False):
                return raw
        fastdl.FORMATS_CACHE.clear(); fastdl.INFO_CACHE.clear()
        with patch('yt_dlp.YoutubeDL', FakeYDL), patch.object(fastdl, 'ytdlp_auth', return_value={'cookiesfrombrowser': ('chrome',)}):
            menu = fastdl.formats('https://www.youtube.com/watch?v=lockeddb', streams=[])
            self.assertFalse(menu.get('error'), menu)
            self.assertEqual(len(menu['items']), 1)
            self.assertIn('cookiesfrombrowser', seen_opts[0])
            self.assertNotIn('cookiesfrombrowser', seen_opts[-1])
        fastdl.FORMATS_CACHE.clear(); fastdl.INFO_CACHE.clear()

    def test_ytdlp_js_runtimes_discovers_deno_and_node(self):
        with patch.object(fastdl, 'find_tool', side_effect=lambda n: f'C:/tools/{n}.exe' if n in ('deno', 'node') else None):
            rt = fastdl.ytdlp_js_runtimes()
            self.assertEqual(rt, {'js_runtimes': {'deno': {'path': 'C:/tools/deno.exe'}, 'node': {'path': 'C:/tools/node.exe'}}})

    def test_concurrent_formats_lookups_deduplicate_into_one_extraction(self):
        import threading, time as _t
        calls = [0]
        def slow_extract(url, download=False, process=False):
            calls[0] += 1
            _t.sleep(0.15)
            return {'title': 'Dedup', 'formats': [{'format_id': '18', 'height': 360, 'vcodec': 'avc1', 'acodec': 'aac',
                                                   'ext': 'mp4', 'protocol': 'https'}]}
        fastdl.FORMATS_CACHE.clear(); fastdl.INFO_CACHE.clear()
        with patch('yt_dlp.YoutubeDL') as factory, patch.object(fastdl, 'ytdlp_auth', return_value={}):
            ex = factory.return_value.__enter__.return_value
            ex.extract_info.side_effect = slow_extract
            ex.process_ie_result.side_effect = lambda r, download=False: r
            out = []
            def worker():
                out.append(fastdl.formats('https://www.youtube.com/watch?v=dedup99', streams=[]))
            t1 = threading.Thread(target=worker); t2 = threading.Thread(target=worker)
            t1.start(); _t.sleep(0.03); t2.start()
            t1.join(); t2.join()
            self.assertEqual(len(out), 2)
            self.assertEqual(calls[0], 1, 'concurrent hover + click must share one yt-dlp extraction')
            self.assertIs(out[0], out[1])
        fastdl.FORMATS_CACHE.clear(); fastdl.INFO_CACHE.clear()

    def test_direct_file_url_skips_loading_all_ytdlp_extractors(self):
        old = fastdl._extractors
        fastdl._extractors = None
        try:
            with patch('yt_dlp.extractor.gen_extractor_classes', side_effect=AssertionError('must not load 1800 extractors')):
                self.assertFalse(fastdl.is_video_site('https://cdn.example.org/files/ubuntu.iso'))
                self.assertFalse(fastdl.is_video_site('https://cdn.example.org/files/archive.zip'))
                self.assertTrue(fastdl.is_video_site('https://www.youtube.com/watch?v=abc'))
        finally:
            fastdl._extractors = old


if __name__ == '__main__':
    unittest.main()
