# InDown — functional local Instagram downloader

A redesigned HTML/CSS/JavaScript interface **connected to a Python backend**, using [yt-dlp](https://github.com/yt-dlp/yt-dlp) for publicly accessible Instagram media. The original HTML snapshot did not contain the other website's backend; this implementation is independent of it.

## Windows setup

1. Install **Python 3.10 or newer** from python.org. Enable **Add Python to PATH**.
2. Extract this ZIP and double-click **start.bat**. The script installs `yt-dlp` and opens `http://127.0.0.1:8000`.
3. Paste an Instagram Reel or post URL and select **Find media**. For photo posts, select the **Photos** tab.
4. Preview the resulting media, then select **Download**. For posts with multiple items, each item has its own preview and download button; **Download all as ZIP** saves all items in one archive, in post order. The server downloads to a temporary folder and serves the saved files directly.

If `py` isn't recognized, install Python Launcher or run `python -m pip install -r requirements.txt` followed by `python server.py` in this folder.

## macOS / Linux setup

```sh
python3 -m pip install -r requirements.txt
python3 server.py
```

Open `http://127.0.0.1:8000`. **Do not open `index.html` directly**, as it requires the server.

## Supported and limited cases

- **Public posts and Reels / videos:** yt-dlp handles supported links, when Instagram allows access. It may refuse access due to blocks, login requirements, rate limits, or media-format changes.
- **Public photos/carousels:** a dedicated extractor reads structured media data from public Instagram post and embed pages, selects the largest exposed image candidate, and saves images and mixed photo/video carousels in order. No login or cookies are used. If Instagram does not expose complete media data, downloads may be unavailable; the Photos tab does not substitute a video thumbnail or incomplete carousel.
- **Stories and Highlights:** often require a signed-in session; this application intentionally does **not** access login-restricted content.
- **Profile photos:** a best-effort fallback reads a publicly exposed `og:image` metadata tag. Instagram may return a login page, a generic image, or nothing.
- **Private media:** not supported. This app does not bypass private accounts or authentication.
- **No guarantees:** Instagram frequently changes public-media delivery; a working application cannot guarantee that every link downloads successfully. Respect creators' rights and Instagram terms.

## Technical details

- HTML/CSS/JS responsive frontend, built-in Python HTTP server, and yt-dlp dependency.
- `POST /api/instagram/resolve`: `{ "url": "https://www.instagram.com/reel/.../", "type": "reels" }` returns download links.
- `GET /api/media/{token}/{index}`: serves an actual saved file (`Content-Disposition: attachment`). `?inline=1` previews media.
- `GET /api/media/{token}/all.zip`: downloads all resolved files in one ZIP when the result has multiple items. The resolver returns `zip_url` for these results.
- `GET /api/health`: reports if extractor is installed.
- Media is stored in an OS temp directory and expires after **60 minutes** (cleanup runs at the next request).
- Default listener is **127.0.0.1:8000**, local-only. Do not deploy this starter publicly without additional request rate limits, authentication, reverse-proxy safeguards, disk quotas, queue management, secure caching and monitoring.
- Individual file size capped at 150 MB, with a maximum of 20 retrieved items per operation. Large download streams can still use substantial memory; for production use a streamed file response.

## Automated tests

`python -m unittest -v test_server.py` checks URL validation, UI delivery, public photo and carousel parsing, simulated public-page/CDN retrieval, individual file serving, ZIP contents/order, and invalid URLs. Live Instagram retrieval must be tested on a networked machine after installing yt-dlp.
