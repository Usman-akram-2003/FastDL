"""OK.ru metadata and detected-stream handoff regressions; no external sites."""
import html
import json
import tempfile
import threading
import unittest
from pathlib import Path
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

import fastdl


class VideoFallbackTests(unittest.TestCase):
    def test_detected_file_download_completes_without_page_extraction(self):
        payload = b'fixture-video-bytes' * 1000
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.send_header('Content-Length', str(len(payload)))
                self.end_headers()
                try:
                    self.wfile.write(payload)
                except OSError:
                    pass
            def log_message(self, *args):
                pass
        server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            target = f'http://127.0.0.1:{server.server_port}/video.mp4'
            spec = fastdl.dialog_spec({'url': 'https://ok.ru/video/12345', 'kind': 'page',
                                      'item': {'url': target, 'manifest': False}}, {}, [])
            with tempfile.TemporaryDirectory() as folder, patch('yt_dlp.YoutubeDL') as extractor:
                download = fastdl.make(spec['url'], folder, spec['headers'], kind=spec['kind'])
                download.run()
                self.assertEqual(download.status, 'done', download.error)
                self.assertEqual(Path(download.dest).read_bytes(), payload)
                extractor.assert_not_called()
        finally:
            server.shutdown()
            server.server_close()

    def test_okru_already_decoded_metadata(self):
        import yt_dlp
        metadata = {'provider': 'UPLOADED_ODKL', 'movie': {'id': '12345', 'title': 'Fixture video', 'duration': '12'},
                    'videos': [{'name': 'hd', 'url': 'https://cdn.example/type=3/video.mp4'},
                               {'name': 'sd', 'url': 'https://cdn.example/type=2/video.mp4'}]}
        player = {'flashvars': {'videoId': '12345', 'metadata': metadata}}
        page = '<div data-options="' + html.escape(json.dumps(player), quote=True) + '"></div>'
        with yt_dlp.YoutubeDL({'quiet': True}) as ydl:
            extractor = ydl.get_info_extractor('Odnoklassniki')
            with patch.object(extractor, '_download_webpage', return_value=page):
                info = extractor._real_extract('https://ok.ru/video/12345')
        self.assertEqual(info['title'], 'Fixture video')
        self.assertEqual({f['format_id'] for f in info['formats']}, {'hd', 'sd'})

    def test_failed_page_extraction_offers_actual_stream_url(self):
        stream = {'url': 'https://cdn.example/file.mp4', 'manifest': False}
        with patch('yt_dlp.YoutubeDL') as factory, patch.object(fastdl, 'ytdlp_auth', return_value={}):
            factory.return_value.__enter__.return_value.extract_info.side_effect = TypeError('metadata changed')
            result = fastdl.formats('https://ok.ru/video/12345', streams=[stream])
        self.assertEqual(result['items'][0]['url'], stream['url'])
        self.assertFalse(result['items'][0]['manifest'])

    def test_selected_stream_avoids_page_extractor_and_page_cookies(self):
        page = 'https://ok.ru/video/12345'
        stream = 'https://cdn.example/file.mp4'
        item = {'url': stream, 'manifest': False, 'ext': 'mp4', 'format': None}
        headers = {'Cookie': 'private=page', 'Referer': page}
        spec = fastdl.dialog_spec({'url': page, 'kind': 'page', 'item': item, 'title': 'Video'}, headers, [])
        self.assertEqual(spec['url'], stream)
        self.assertEqual(spec['kind'], 'file')
        self.assertNotIn('Cookie', spec['headers'])
        self.assertEqual(spec['headers']['Referer'], page)
        self.assertIs(type(fastdl.make(spec['url'], headers=spec['headers'], kind=spec['kind'])), fastdl.Download)

    def test_selected_manifest_uses_manifest_extraction(self):
        stream = 'https://cdn.example/master.m3u8'
        spec = fastdl.dialog_spec({'url': 'https://ok.ru/video/12345', 'kind': 'page',
                                   'item': {'url': stream, 'manifest': True}}, {}, [])
        self.assertEqual(spec['url'], stream)
        self.assertEqual(spec['kind'], 'video')

    def test_segment_only_capture_is_not_offered_as_a_complete_movie(self):
        with patch('yt_dlp.YoutubeDL') as factory, patch.object(fastdl, 'ytdlp_auth', return_value={}):
            factory.return_value.__enter__.return_value.extract_info.side_effect = TimeoutError('timed out')
            result = fastdl.formats('https://ok.ru/video/12345', streams=[
                {'url': 'https://cdn.example/segment.ts', 'manifest': False, 'isSegment': True}])
        self.assertNotIn('url', result['items'][0])
        self.assertEqual(result['items'][0]['label'], 'Best quality')

    def test_heightless_site_formats_are_listed_individually(self):
        info = {'formats': [
            {'format_id': 'sd', 'url': 'https://cdn.example/sd.mp4', 'ext': 'mp4'},
            {'format_id': 'hd', 'url': 'https://cdn.example/hd.mp4', 'ext': 'mp4'},
        ]}
        self.assertEqual({i['format'] for i in fastdl.quality_items(info)}, {'sd', 'hd'})


if __name__ == '__main__':
    unittest.main()
