import http.client
import io
import zipfile
import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch
from http.server import ThreadingHTTPServer
import server

class AppTests(unittest.TestCase):
    def test_url_security(self):
        valid = 'https://www.instagram.com/reel/ABC123/?utm_source=share'
        self.assertEqual(server.validate_instagram_url(valid), 'https://www.instagram.com/reel/ABC123/')
        for url in ('http://instagram.com/p/a/', 'https://instagram.com.evil.com/p/a/',
                    'https://username:secret@instagram.com/p/a/', 'https://instagram.com:8000/p/a/',
                    'https://instagram.com/../private', 'https://instagram.com/'):
            with self.subTest(url=url), self.assertRaises(ValueError): server.validate_instagram_url(url)

    def test_http_workflow_with_mock_extractor(self):
        instance = ThreadingHTTPServer(('127.0.0.1', 0), server.Handler)
        thread = threading.Thread(target=instance.serve_forever, daemon=True)
        thread.start()
        try:
            def fake_extractor(url, kind, directory):
                path = directory / 'demo.jpg'
                path.write_bytes(b'\xff\xd8\xff\xd9')
                return [path]
            with patch.object(server, 'extract_media', fake_extractor):
                conn = http.client.HTTPConnection('127.0.0.1', instance.server_port)
                conn.request('GET', '/')
                page = conn.getresponse(); html = page.read().decode()
                self.assertEqual(page.status, 200)
                self.assertIn('Instagram content', html)
                self.assertIn("const API_ENDPOINT = '/api/instagram/resolve'", html)
                conn.request('POST', '/api/instagram/resolve', json.dumps({'url':'https://instagram.com/p/abc/', 'type':'photos'}), {'Content-Type':'application/json'})
                response = conn.getresponse(); payload = json.loads(response.read())
                self.assertEqual(response.status, 200)
                self.assertEqual(len(payload['items']), 1)
                self.assertIsNone(payload['zip_url'])
                url = payload['items'][0]['url']
                conn.request('GET', url)
                result = conn.getresponse()
                self.assertEqual(result.status, 200)
                self.assertIn('attachment', result.getheader('Content-Disposition'))
                self.assertEqual(result.read(), b'\xff\xd8\xff\xd9')
                conn.request('POST','/api/instagram/resolve',json.dumps({'url':'https://evil.com/','type':'photos'}),{'Content-Type':'application/json'})
                err = conn.getresponse(); self.assertEqual(err.status, 422); err.read()
                conn.close()
        finally:
            instance.shutdown()
            instance.server_close()

    def test_public_photo_and_carousel_parsing(self):
        cdn = 'https://scontent.example.cdninstagram.com/'
        photo = {'media_type': 1, 'image_versions2': {'candidates': [
            {'url': cdn+'small.jpg', 'width': 200, 'height': 200},
            {'url': cdn+'large.jpg', 'width': 1080, 'height': 1080},
            {'url': 'https://evil.com/big.jpg', 'width': 9000, 'height': 9000}]}}
        video = {'media_type': 2, 'video_versions': [{'url': cdn+'clip.mp4'}], 'display_url': cdn+'cover.jpg'}
        def page(node):
            return '<script type="application/json">'+json.dumps({'data': {'items': [node]}})+'</script>'
        self.assertEqual(server.public_post_sources(page(dict(photo, code='abc')), 'abc'), [('image', cdn+'large.jpg')])
        node = {'code': 'abc', 'media_type': 8, 'carousel_media_count': 3, 'carousel_media': [photo, video, photo]}
        expected = [('image', cdn+'large.jpg'), ('video', cdn+'clip.mp4'), ('image', cdn+'large.jpg')]
        self.assertEqual(server.public_post_sources(page(node), 'abc'), expected)
        legacy = {'shortcode': 'abc', '__typename': 'GraphSidecar', 'edge_sidecar_to_children': {'edges': [
            {'node': {'display_url': cdn+'a.jpg', 'is_video': False}},
            {'node': {'display_url': cdn+'b.jpg', 'is_video': False}}]}}
        wrapped = '<script>window._sharedData = '+json.dumps({'gql_data': json.dumps({'shortcode_media': legacy})})+';</script>'
        self.assertEqual(server.public_post_sources(wrapped, 'abc'), [('image', cdn+'a.jpg'), ('image', cdn+'b.jpg')])
        with self.assertRaises(server.IncompleteCarousel):
            server.public_post_sources(page(dict(node, carousel_media_count=4)), 'abc')
        with self.assertRaises(server.IncompleteCarousel):
            server.public_post_sources(page(dict(node, carousel_media=[photo, {}, photo])), 'abc')
        with self.assertRaises(server.PublicPostRestricted):
            server.public_post_sources(page(dict(node, user={'is_private': True})), 'abc')
        with self.assertRaises(server.PublicPostUnavailable):
            server.public_post_sources(page(dict(photo, code='other')), 'abc')

    def test_photo_extraction_with_mock_public_page_and_cdn(self):
        cdn = 'https://scontent.cdninstagram.com/'
        page = '<script type="application/json">'+json.dumps({'items': [{'code':'abc','media_type':8,'carousel_media': [
            {'media_type':1,'display_url':cdn+'a.jpg'}, {'media_type':1,'display_url':cdn+'b.png'}]}]})+'</script>'
        class Response(io.BytesIO):
            def __init__(self, data, content_type):
                super().__init__(data)
                self.headers = {'Content-Type':content_type}
        def fake_open(url, media=False):
            if not media: return Response(page.encode(), 'text/html')
            if url.endswith('a.jpg'): return Response(b'jpeg bytes', 'image/jpeg')
            return Response(b'png bytes', 'image/png')
        with tempfile.TemporaryDirectory() as tmp, patch.object(server,'open_public',side_effect=fake_open):
            paths = server.extract_media('https://www.instagram.com/p/abc/', 'photos', Path(tmp))
            self.assertEqual([p.name for p in paths], ['image_01.jpg','image_02.png'])
            self.assertEqual([p.read_bytes() for p in paths], [b'jpeg bytes',b'png bytes'])

    def test_carousel_zip_and_individual_downloads(self):
        instance = ThreadingHTTPServer(('127.0.0.1', 0), server.Handler)
        threading.Thread(target=instance.serve_forever, daemon=True).start()
        def fake_extractor(url, kind, directory):
            files = []
            for name, data in [('image_01.jpg', b'first'), ('video_02.mp4', b'second'), ('image_03.png', b'third')]:
                p = directory / name; p.write_bytes(data); files.append(p)
            return files
        try:
            with patch.object(server,'extract_media',fake_extractor):
                conn = http.client.HTTPConnection('127.0.0.1', instance.server_port)
                conn.request('POST','/api/instagram/resolve',json.dumps({'url':'https://instagram.com/p/abc/','type':'photos'}),{'Content-Type':'application/json'})
                response = conn.getresponse(); data = json.loads(response.read()); self.assertEqual(response.status,200)
                self.assertEqual([x['type'] for x in data['items']], ['image','video','image'])
                for item, expected in zip(data['items'], [b'first',b'second',b'third']):
                    conn.request('GET',item['url']); res=conn.getresponse(); self.assertEqual(res.status,200); self.assertEqual(res.read(),expected)
                    conn.request('GET',item['preview']); res=conn.getresponse(); self.assertIn('inline',res.getheader('Content-Disposition')); self.assertEqual(res.read(),expected)
                conn.request('GET',data['zip_url']); res=conn.getresponse(); self.assertEqual(res.status,200)
                self.assertEqual(res.getheader('Content-Type'),'application/zip')
                self.assertIn('attachment',res.getheader('Content-Disposition'))
                with zipfile.ZipFile(io.BytesIO(res.read())) as archive:
                    self.assertEqual(archive.namelist(), ['01_image_01.jpg','02_video_02.mp4','03_image_03.png'])
                    self.assertEqual([archive.read(n) for n in archive.namelist()],[b'first',b'second',b'third'])
                conn.request('GET','/api/media/'+'a'*32+'/all.zip'); res=conn.getresponse(); self.assertEqual(res.status,404); res.read()
                conn.close()
        finally:
            instance.shutdown(); instance.server_close()

if __name__ == '__main__': unittest.main()
