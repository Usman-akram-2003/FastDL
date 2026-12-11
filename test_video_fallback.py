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

    def test_embedded_hls_manifest_preserves_stream_referer_origin_and_format(self):
        manifest = {
            'url': 'https://cdn.example/hls/master.m3u8',
            'manifest': True,
            'referer': 'https://player.example/embed/1',
            'origin': 'https://player.example',
        }
        hls_info = {'title': 'Lecture', 'formats': [
            {'format_id': 'hls-720', 'height': 720, 'vcodec': 'avc1', 'acodec': 'aac', 'ext': 'mp4', 'protocol': 'm3u8_native'},
            {'format_id': 'hls-480', 'height': 480, 'vcodec': 'avc1', 'acodec': 'aac', 'ext': 'mp4', 'protocol': 'm3u8_native'},
        ]}
        fastdl.FORMATS_CACHE.clear(); fastdl.INFO_CACHE.clear()
        with patch('yt_dlp.YoutubeDL') as factory, patch.object(fastdl, 'ytdlp_auth', return_value={}), \
                patch.object(fastdl, 'is_video_site', return_value=False):
            ex = factory.return_value.__enter__.return_value
            ex.extract_info.return_value = hls_info
            ex.process_ie_result.side_effect = lambda raw, download=False: raw
            res = fastdl.formats('https://outer.example/watch', headers={'Cookie': 'sid=1', 'Referer': 'https://outer.example/watch'}, streams=[manifest])
            sent_hdrs = factory.call_args.args[0]['http_headers']
            self.assertEqual(sent_hdrs.get('Referer'), 'https://player.example/embed/1')
            self.assertEqual(sent_hdrs.get('Origin'), 'https://player.example')
            self.assertNotIn('Cookie', sent_hdrs)
            item = res['items'][0]
            self.assertEqual(item['url'], manifest['url'])
            self.assertEqual(item['referer'], manifest['referer'])
            self.assertEqual(item['origin'], manifest['origin'])
            spec = fastdl.dialog_spec({'url': 'https://outer.example/watch', 'kind': 'page', 'item': item}, {'Cookie': 'sid=1'}, [manifest])
            self.assertEqual(spec['url'], manifest['url'])
            self.assertEqual(spec['format'], item['format'])
            self.assertEqual(spec['headers'].get('Referer'), 'https://player.example/embed/1')
            self.assertEqual(spec['headers'].get('Origin'), 'https://player.example')
            self.assertNotIn('Cookie', spec['headers'])
            dl = fastdl.make('https://outer.example/watch', headers={'Cookie': 'sid=1'}, kind='page', streams=[manifest])
            self.assertEqual(dl.given.get('Referer'), 'https://player.example/embed/1')
            self.assertEqual(dl.given.get('Origin'), 'https://player.example')
            self.assertNotIn('Cookie', dl.given)
        fastdl.FORMATS_CACHE.clear(); fastdl.INFO_CACHE.clear()


if __name__ == '__main__':
    unittest.main()
