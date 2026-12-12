"""Local Instagram public-media downloader, using yt-dlp with no web framework.

Run `python server.py`; see README.md for platform limitations and setup.
"""
from __future__ import annotations

import html
import json
import mimetypes
import os
import re
import secrets
import shutil
import sys
import tempfile
import threading
import time
import zipfile
from html.parser import HTMLParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse, unquote
from urllib.request import HTTPRedirectHandler, Request, build_opener, urlopen

ROOT = Path(__file__).resolve().parent
CACHE = Path(tempfile.gettempdir()) / 'indown_local_media'
CACHE.mkdir(exist_ok=True)
HOST = os.environ.get('HOST', '127.0.0.1')
PORT = int(os.environ.get('PORT', '8000'))
MAX_BODY = 8192
MAX_FILE_SIZE = 150 * 1024 * 1024
TTL = 60 * 60
MAX_ITEMS = 20
ALLOWED_EXT = {'.mp4', '.webm', '.mov', '.m4v', '.jpg', '.jpeg', '.png', '.webp'}
SESSIONS: dict[str, dict] = {}
LOCK = threading.RLock()


def validate_instagram_url(value: str, kind: str = '') -> str:
    """Reject non-HTTPS, off-domain, embedded credentials and unexpected URL paths."""
    if not isinstance(value, str) or len(value) > 2000:
        raise ValueError('Please enter a valid Instagram URL.')
    try:
        parsed = urlparse(value.strip())
        hostname = (parsed.hostname or '').lower()
        if parsed.scheme != 'https' or hostname not in {'instagram.com', 'www.instagram.com', 'm.instagram.com'}:
            raise ValueError('Only HTTPS instagram.com links are supported.')
        if parsed.username or parsed.password or parsed.port not in (None, 443):
            raise ValueError('Invalid Instagram URL.')
        path = unquote(parsed.path)
        if not path.startswith('/') or '\\' in path or '//' in path or any(x in path for x in ('..','\x00')):
            raise ValueError('Invalid Instagram link path.')
        if parsed.query and len(parsed.query) > 1000:
            raise ValueError('Instagram URL is too long.')
        segments = [s for s in path.split('/') if s]
        if len(segments) == 0:
            raise ValueError('Please paste a link to an Instagram post, reel, or profile.')
        if segments[0] in ('p', 'reel', 'tv', 'stories', 's'):
            if len(segments) < 2:
                raise ValueError('This Instagram content URL is incomplete.')
        elif not re.fullmatch(r'[A-Za-z0-9._]{1,30}', segments[0]):
            raise ValueError('Unsupported Instagram URL format.')
        if kind == 'dp' and segments[0] in ('p', 'reel', 'tv', 'stories'):
            raise ValueError('Profile picture: paste an Instagram profile URL, not a post link.')
        return 'https://www.instagram.com/' + '/'.join(segments) + '/'
    except ValueError:
        raise
    except Exception:
        raise ValueError('Please enter a valid Instagram URL.')


def clean_cache():
    now = time.time()
    with LOCK:
        for token, session in list(SESSIONS.items()):
            if now - session['created'] > TTL:
                shutil.rmtree(session['directory'], ignore_errors=True)
                del SESSIONS[token]


def extract_profile_picture(url: str, directory: Path) -> list[Path]:
    """Best effort for publicly exposed OG images; never bypass profile privacy."""
    req = Request(url, headers={'User-Agent': 'Mozilla/5.0 (compatible; InDownLocal/1.0)', 'Accept': 'text/html'})
    try:
        with urlopen(req, timeout=15) as res:
            page = res.read(1_000_000).decode('utf-8', errors='replace')
    except (HTTPError, URLError, TimeoutError) as exc:
        raise ValueError('Instagram did not expose this public profile. Try a public post or reel.') from exc
    match = re.search(r'<meta\s+[^>]*property=["\']og:image["\'][^>]*content=["\']([^"\']+)', page, re.I)
    if not match:
        match = re.search(r'<meta\s+[^>]*content=["\']([^"\']+)["\'][^>]*property=["\']og:image', page, re.I)
    if not match:
        raise ValueError('Instagram did not provide a publicly accessible profile picture.')
    remote = html.unescape(match.group(1))
    host = (urlparse(remote).hostname or '').lower()
    if not (host == 'cdninstagram.com' or host.endswith('.cdninstagram.com') or host == 'fbcdn.net' or host.endswith('.fbcdn.net') or host.endswith('.fna.fbcdn.net') or host.endswith('.instagram.com')):
        raise ValueError('Instagram did not return a trusted image host.')
    req = Request(remote, headers={'User-Agent': 'Mozilla/5.0'})
    with urlopen(req, timeout=20) as res:
        content_type = res.headers.get('Content-Type', '')
        if not content_type.lower().startswith('image/'):
            raise ValueError('Instagram did not return a profile image.')
        data = res.read(MAX_FILE_SIZE + 1)
        if len(data) > MAX_FILE_SIZE:
            raise ValueError('Image exceeds size limit.')
    suffix = '.png' if 'png' in content_type else '.webp' if 'webp' in content_type else '.jpg'
    dest = directory / ('profile' + suffix)
    dest.write_bytes(data)
    return [dest]


class PublicPostUnavailable(ValueError):
    """The public page did not expose complete post media."""


class IncompleteCarousel(PublicPostUnavailable):
    """A carousel was identified but not all its children were exposed."""


class PublicPostRestricted(ValueError):
    """The page explicitly identifies this content as private."""


POST_HOSTS = {'instagram.com', 'www.instagram.com', 'm.instagram.com'}
MAX_PAGE_SIZE = 12 * 1024 * 1024
IMAGE_TYPES = {'image/jpeg': '.jpg', 'image/jpg': '.jpg', 'image/png': '.png', 'image/webp': '.webp'}
VIDEO_TYPES = {'video/mp4': '.mp4', 'video/webm': '.webm', 'video/quicktime': '.mov', 'video/x-m4v': '.m4v'}


def trusted_url(url, media=False):
    try:
        parsed = urlparse(url)
        host = (parsed.hostname or '').lower()
        allowed = (host in {'cdninstagram.com', 'fbcdn.net'} or
                   host.endswith(('.cdninstagram.com', '.fbcdn.net'))) if media else host in POST_HOSTS
        return parsed.scheme == 'https' and allowed and not parsed.username and not parsed.password and parsed.port in (None, 443)
    except (ValueError, TypeError, AttributeError):
        return False


class SafeRedirect(HTTPRedirectHandler):
    def __init__(self, media):
        self.media = media

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not trusted_url(newurl, self.media):
            raise PublicPostUnavailable('Instagram redirected to an unsupported host.')
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def open_public(url, media=False):
    if not trusted_url(url, media):
        raise PublicPostUnavailable('Instagram did not return a trusted public URL.')
    headers = {'User-Agent': 'Mozilla/5.0', 'Accept': '*/*' if media else 'text/html'}
    if media:
        headers['Referer'] = 'https://www.instagram.com/'
    return build_opener(SafeRedirect(media)).open(Request(url, headers=headers), timeout=20)


class PostScripts(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=False)
        self.in_script = False
        self.scripts = []

    def handle_starttag(self, tag, attrs):
        if tag == 'script':
            self.in_script = True

    def handle_endtag(self, tag):
        if tag == 'script':
            self.in_script = False

    def handle_data(self, data):
        if self.in_script:
            self.scripts.append(data)


def post_documents(page):
    """Parse JSON, legacy assignments and embedded GraphQL data without executing JS."""
    parser = PostScripts()
    parser.feed(page)
    decoder = json.JSONDecoder()
    for script in parser.scripts:
        script = script.strip()
        if not script:
            continue
        try:
            yield json.loads(script)
            continue
        except (ValueError, RecursionError):
            pass
        # Some public embeds wrap their data in a JavaScript assignment/call.
        patterns = (r'window\._sharedData\s*=\s*',
                    r'window\.__additionalDataLoaded\s*\(\s*["\'][^"\']*["\']\s*,\s*',
                    r'"(?:gql_data|xdt_shortcode_media|shortcode_media|media|items)"\s*:\s*')
        for pattern in patterns:
            for match in re.finditer(pattern, script):
                try:
                    value, _ = decoder.raw_decode(script, match.end())
                    yield value
                except (ValueError, RecursionError):
                    continue


def post_nodes(document):
    stack = [document]
    while stack:
        node = stack.pop()
        if isinstance(node, dict):
            yield node
            stack.extend(reversed(list(node.values())))
        elif isinstance(node, list):
            stack.extend(reversed(node))
        elif isinstance(node, str) and node.lstrip().startswith(('{', '[')):
            try:
                stack.append(json.loads(node))
            except (ValueError, RecursionError):
                pass


def best_candidate(candidates, key='url'):
    if not isinstance(candidates, list):
        return None
    valid = [c for c in candidates if isinstance(c, dict) and trusted_url(c.get(key), True)]
    def area(c):
        try:
            return int(c.get('width') or c.get('config_width') or 0) * int(c.get('height') or c.get('config_height') or 0)
        except (ValueError, TypeError):
            return 0
    return max(valid, key=area).get(key) if valid else None


def media_source(node):
    if not isinstance(node, dict):
        raise PublicPostUnavailable('Instagram returned incomplete carousel media.')
    kind = node.get('media_type')
    typename = str(node.get('__typename', ''))
    is_video = kind in (2, '2') or node.get('is_video') is True or typename.endswith('Video') or bool(node.get('video_url') or node.get('video_versions'))
    if is_video:
        url = best_candidate(node.get('video_versions')) or node.get('video_url')
    else:
        images = node.get('image_versions2')
        url = (best_candidate(images.get('candidates')) if isinstance(images, dict) else None)
        url = url or best_candidate(node.get('display_resources'), 'src') or node.get('display_url') or node.get('display_src')
    if not trusted_url(url, True):
        raise PublicPostUnavailable('Instagram did not expose the full original media for this post.')
    return ('video' if is_video else 'image', url)


def public_post_sources(page, shortcode):
    candidates = []
    for doc in post_documents(page):
        for node in post_nodes(doc):
            if shortcode not in (node.get('shortcode'), node.get('code')):
                continue
            owner = node.get('owner') or node.get('user') or {}
            if node.get('is_private') is True or (isinstance(owner, dict) and owner.get('is_private') is True):
                raise PublicPostRestricted('Private Instagram posts are not supported.')
            sidecar = node.get('edge_sidecar_to_children')
            carousel = node.get('carousel_media')
            is_carousel = (isinstance(sidecar, dict) or carousel is not None or
                           node.get('media_type') in (8, '8') or str(node.get('__typename', '')).endswith('Sidecar'))
            if is_carousel:
                if isinstance(sidecar, dict):
                    edges = sidecar.get('edges')
                    children = [e.get('node') if isinstance(e, dict) else None for e in edges] if isinstance(edges, list) else []
                    count = sidecar.get('count')
                else:
                    children = carousel if isinstance(carousel, list) else []
                    count = node.get('carousel_media_count')
                candidates.append((True, children, count))
            elif any(k in node for k in ('display_url', 'display_src', 'image_versions2', 'video_url', 'video_versions', 'display_resources')):
                candidates.append((False, [node], None))
    # Never mistake a carousel's cover for a complete single-image post.
    if any(c[0] for c in candidates):
        candidates = [c for c in candidates if c[0]]
    for is_carousel, children, count in sorted(candidates, key=lambda c: len(c[1]), reverse=True):
        if not children or (is_carousel and count is not None and str(count) != str(len(children))):
            continue
        if len(children) > MAX_ITEMS:
            raise ValueError(f'This post contains more than {MAX_ITEMS} media items.')
        try:
            return [media_source(child) for child in children]
        except PublicPostUnavailable:
            continue
    if any(c[0] for c in candidates):
        raise IncompleteCarousel('Instagram did not expose every item in this carousel.')
    raise PublicPostUnavailable('Instagram did not expose complete public photo or carousel data.')


def download_post_sources(sources, directory):
    paths = []
    for index, (kind, url) in enumerate(sources, 1):
        with open_public(url, media=True) as res:
            content_type = res.headers.get('Content-Type', '').split(';')[0].strip().lower()
            types = VIDEO_TYPES if kind == 'video' else IMAGE_TYPES
            if content_type not in types:
                raise PublicPostUnavailable('Instagram did not return a valid media file.')
            dest = directory / f'{kind}_{index:02d}{types[content_type]}'
            total = 0
            with dest.open('wb') as output:
                while chunk := res.read(1024 * 1024):
                    total += len(chunk)
                    if total > MAX_FILE_SIZE:
                        raise ValueError('One of the files is too large to download.')
                    output.write(chunk)
            if not total:
                raise PublicPostUnavailable('Instagram returned an empty media file.')
            paths.append(dest)
    return paths


def extract_public_post(url, directory):
    shortcode = urlparse(url).path.split('/')[2]
    if not re.fullmatch(r'[A-Za-z0-9_-]+', shortcode):
        raise ValueError('Invalid Instagram post shortcode.')
    # Both are ordinary public web pages; no login, cookies, or private API.
    base = f'https://www.instagram.com/p/{shortcode}/'
    pages = (base, base + 'embed/')
    last_error = None
    incomplete = False
    for page_url in pages:
        try:
            with open_public(page_url) as res:
                raw = res.read(MAX_PAGE_SIZE + 1)
            if len(raw) > MAX_PAGE_SIZE:
                raise PublicPostUnavailable('Instagram response exceeded the page size limit.')
            sources = public_post_sources(raw.decode('utf-8', errors='replace'), shortcode)
        except (PublicPostUnavailable, HTTPError, URLError, TimeoutError, OSError) as exc:
            last_error = exc
            incomplete = incomplete or isinstance(exc, IncompleteCarousel)
            continue
        if incomplete and len(sources) < 2:
            continue
        try:
            return download_post_sources(sources, directory)
        except (PublicPostUnavailable, HTTPError, URLError, TimeoutError, OSError) as exc:
            # Do not return a partial carousel or silently substitute thumbnails.
            raise ValueError('Instagram exposed the post, but not all of its media could be downloaded. Please retry.') from exc
    if incomplete:
        raise IncompleteCarousel('Instagram did not expose every item in this carousel. Please retry.') from last_error
    raise PublicPostUnavailable('Instagram did not expose complete public photo or carousel data. It may require login or be temporarily unavailable.') from last_error


def extract_media(url: str, kind: str, directory: Path) -> list[Path]:
    if kind == 'dp':
        return extract_profile_picture(url, directory)
    if urlparse(url).path.startswith('/p/'):
        try:
            return extract_public_post(url, directory)
        except IncompleteCarousel:
            raise
        except PublicPostUnavailable:
            if kind == 'photos':
                raise
            # Preserve the existing video extractor for posts without public JSON.
    try:
        import yt_dlp
    except ImportError as exc:
        raise RuntimeError('yt-dlp is not installed. Run: python -m pip install -r requirements.txt') from exc
    options = {
        'outtmpl': str(directory / '%(id).80s_%(playlist_index|0)s.%(ext)s'),
        'format': 'best[ext=mp4]/best',
        'noplaylist': False,
        'playlistend': MAX_ITEMS,
        'max_filesize': MAX_FILE_SIZE,
        'ignoreerrors': False,
        'no_warnings': True,
        'quiet': True,
        'socket_timeout': 20,
        'retries': 1,
        'fragment_retries': 1,
        'restrictfilenames': True,
        'overwrites': False,
        'writethumbnail': False,
    }
    try:
        with yt_dlp.YoutubeDL(options) as ydl:
            ydl.download([url])
    except Exception as exc:
        msg = str(exc).lower()
        if 'login' in msg or 'private' in msg or 'cookies' in msg or 'authentication' in msg:
            raise ValueError('Instagram requires sign-in or restricts this content. Private and login-required posts are not supported.') from exc
        if 'unsupported url' in msg or 'no video formats' in msg:
            raise ValueError('This type of Instagram link is not supported by the media extractor.') from exc
        raise ValueError('Unable to retrieve this Instagram media. It may be unavailable, rate-limited, or blocked by Instagram.') from exc
    paths = sorted((p for p in directory.iterdir() if p.is_file() and p.suffix.lower() in ALLOWED_EXT), key=lambda p: p.name)
    if len(paths) > MAX_ITEMS:
        paths = paths[:MAX_ITEMS]
    if not paths:
        raise ValueError('No downloadable media was found. Instagram may require authentication for this link.')
    for p in paths:
        if p.stat().st_size > MAX_FILE_SIZE:
            raise ValueError('One of the files is too large to download.')
    return paths


def build_response(url: str, kind: str) -> dict:
    clean_cache()
    safe_url = validate_instagram_url(url, kind)
    token = secrets.token_urlsafe(24)
    directory = CACHE / token
    directory.mkdir(mode=0o700)
    try:
        paths = extract_media(safe_url, kind, directory)
        items = []
        for i, p in enumerate(paths):
            ext = p.suffix.lower()
            is_video = ext in {'.mp4', '.webm', '.mov', '.m4v'}
            base = f'/api/media/{token}/{i}'
            items.append({'type': 'video' if is_video else 'image',
                          'url': base, 'preview': base + '?inline=1',
                          'label': f'Download {"video" if is_video else "image"} {i+1}',
                          'filename': p.name, 'size': p.stat().st_size})
        with LOCK:
            SESSIONS[token] = {'directory': directory, 'files': paths, 'created': time.time()}
        return {'items': items, 'expires_in': TTL,
                'zip_url': f'/api/media/{token}/all.zip' if len(items) > 1 else None}
    except Exception:
        shutil.rmtree(directory, ignore_errors=True)
        raise


class Handler(BaseHTTPRequestHandler):
    def _write(self, code, data, content_type='application/json; charset=utf-8', extra=None):
        self.send_response(code)
        self.send_header('Content-Type', content_type)
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Cache-Control', 'no-store')
        self.send_header('Content-Security-Policy', "default-src 'self'; img-src 'self' data:; media-src 'self'; style-src 'self' 'unsafe-inline'; script-src 'self' 'unsafe-inline'; base-uri 'none'; object-src 'none'; frame-ancestors 'none'")
        if extra:
            for key, value in extra.items(): self.send_header(key, value)
        self.send_header('Content-Length', str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        parsed = urlparse(self.path)
        if parsed.path in ('/', '/index.html'):
            self._write(200, (ROOT/'index.html').read_bytes(), 'text/html; charset=utf-8')
            return
        if parsed.path == '/api/health':
            try:
                import yt_dlp
                status = True
            except ImportError:
                status = False
            self._write(200, json.dumps({'ok': True, 'extractor_installed': status}).encode())
            return
        zip_match = re.fullmatch(r'/api/media/([A-Za-z0-9_-]{24,64})/all\.zip', parsed.path)
        if zip_match:
            clean_cache()
            # Build on disk rather than loading an entire carousel into RAM.
            with tempfile.TemporaryFile() as archive:
                with LOCK:
                    sess = SESSIONS.get(zip_match.group(1))
                    paths = sess['files'] if sess else []
                    if len(paths) < 2 or not all(p.is_file() for p in paths):
                        self._write(404, b'{"error":"Media expired or not found. Please try the URL again."}')
                        return
                    with zipfile.ZipFile(archive, 'w', compression=zipfile.ZIP_STORED, allowZip64=True) as bundle:
                        for index, path in enumerate(paths, 1):
                            # Numeric prefix preserves carousel order and avoids name collisions.
                            name = re.sub(r'[^A-Za-z0-9._-]', '_', path.name)
                            bundle.write(path, f'{index:02d}_{name}')
                size = archive.tell()
                archive.seek(0)
                self.send_response(200)
                self.send_header('Content-Type', 'application/zip')
                self.send_header('Content-Disposition', 'attachment; filename="instagram-media.zip"')
                self.send_header('Content-Length', str(size))
                self.send_header('Cache-Control', 'no-store')
                self.send_header('X-Content-Type-Options', 'nosniff')
                self.end_headers()
                try:
                    shutil.copyfileobj(archive, self.wfile, length=1024 * 1024)
                except (BrokenPipeError, ConnectionResetError):
                    pass
            return
        match = re.fullmatch(r'/api/media/([A-Za-z0-9_-]{24,64})/(\d{1,2})', parsed.path)
        if match:
            clean_cache()
            token, index = match.group(1), int(match.group(2))
            with LOCK:
                sess = SESSIONS.get(token)
                path = sess['files'][index] if sess and index < len(sess['files']) else None
            if not path or not path.is_file():
                self._write(404, b'{"error":"Media expired or not found. Please try the URL again."}')
                return
            mime = mimetypes.guess_type(path.name)[0] or 'application/octet-stream'
            mode = 'inline' if parsed.query == 'inline=1' else 'attachment'
            # No arbitrary paths; all downloads are indexed in a private session.
            safe_name = re.sub(r'[^A-Za-z0-9._-]', '_', path.name)
            self._write(200, path.read_bytes(), mime, {'Content-Disposition': f'{mode}; filename="{safe_name}"'})
            return
        self._write(404, b'{"error":"Not found"}')

    def do_POST(self):
        if self.path != '/api/instagram/resolve':
            self._write(404, b'{"error":"Not found"}')
            return
        try:
            length = int(self.headers.get('Content-Length', '0'))
            if not 0 < length <= MAX_BODY:
                raise ValueError('Invalid request size.')
            body = json.loads(self.rfile.read(length))
            if not isinstance(body, dict):
                raise ValueError('Invalid request format.')
            url = body.get('url')
            kind = body.get('type', 'video')
            if kind not in {'video', 'reels', 'photos', 'stories', 'highlights', 'dp'}:
                raise ValueError('Unsupported media type.')
            response = build_response(url, kind)
            self._write(200, json.dumps(response).encode())
        except (ValueError, json.JSONDecodeError) as exc:
            self._write(422, json.dumps({'error': str(exc)}).encode())
        except RuntimeError as exc:
            self._write(503, json.dumps({'error': str(exc)}).encode())
        except Exception:
            self._write(500, b'{"error":"Unexpected server error. Check the server console."}')

    def log_message(self, fmt, *args):
        print(f'[{self.log_date_time_string()}] {fmt % args}', file=sys.stderr)


if __name__ == '__main__':
    print(f'InDown local server: http://{HOST}:{PORT}')
    print('Public media only; Instagram may block or require login for some links.')
    ThreadingHTTPServer((HOST, PORT), Handler).serve_forever()
