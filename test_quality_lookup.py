"""Quality lookup regression tests without contacting video sites."""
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
            menu = fastdl.formats('https://www.youtube.com/watch?v=example', streams=[])
            self.assertEqual(len(menu['items']), 2)
            self.assertIn('720p', menu['items'][0]['label'])
            options = factory.call_args.args[0]
            self.assertEqual(options['extractor_retries'], 0)
            self.assertEqual(options['retries'], 0)
            self.assertLessEqual(options['socket_timeout'], 8)
            extractor.extract_info.assert_called_once_with(
                'https://www.youtube.com/watch?v=example', download=False)

    def test_slow_lookup_is_answered_from_cache_when_asked_again(self):
        metadata = {"title": "T", "formats": [{"format_id": "18", "height": 360, "vcodec": "avc1", "acodec": "aac",
                                              "ext": "mp4", "protocol": "https"}]}
        fastdl.FORMATS_CACHE.clear()
        with patch('yt_dlp.YoutubeDL') as factory, patch.object(fastdl, 'ytdlp_auth', return_value={}), \
                patch.object(fastdl, 'FORMATS_CACHE_MIN', 0):
            extractor = factory.return_value.__enter__.return_value
            extractor.extract_info.return_value = metadata
            page = 'https://www.youtube.com/watch?v=cached'
            first = fastdl.formats(page, streams=[])
            # playback chunks come and go while the page plays: they must not make this a different question
            again = fastdl.formats(page, streams=[{'url': 'https://cdn.example/seg42.ts', 'isSegment': True}])
            self.assertIs(first, again)
            extractor.extract_info.assert_called_once()
            fastdl.formats(page, streams=[{'url': 'https://cdn.example/new.m3u8', 'manifest': True}])
            self.assertEqual(extractor.extract_info.call_count, 2, 'a newly found stream is a new question')
        fastdl.FORMATS_CACHE.clear()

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
