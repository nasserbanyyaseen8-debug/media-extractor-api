import asyncio
import hashlib
import hmac
import json
import os
import shutil
import tempfile
import time
from collections import defaultdict, deque
from typing import Literal
from urllib.parse import parse_qs, urlencode, urlparse

import yt_dlp
from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from starlette.background import BackgroundTask

import safe_proxy

API_KEY = os.environ.get("API_KEY", "")
LINK_TTL = int(os.environ.get("LINK_TTL_SECONDS", 3600))
MAX_FILE_MB = int(os.environ.get("MAX_FILE_MB", 500))
MAX_DURATION = int(os.environ.get("MAX_DURATION_SECONDS", 3 * 3600))
download_slots = asyncio.Semaphore(int(os.environ.get("MAX_CONCURRENT_DOWNLOADS", 3)))
extract_slots = asyncio.Semaphore(8)
RATE_LIMIT_WINDOW = int(os.environ.get("RATE_LIMIT_WINDOW_SECONDS", 60))
RATE_LIMIT_MAX = int(os.environ.get("RATE_LIMIT_MAX_REQUESTS", 6))
request_times: dict[str, deque[float]] = defaultdict(deque)
PROXY = safe_proxy.start()

app = FastAPI(title="Media Extractor API")
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["GET", "POST"], allow_headers=["X-API-Key", "Content-Type"])


ERROR_CODES = {
    "login_required": (
        "sign in to confirm", "log in to confirm", "sign in required", "login required",
        "authentication required", "members-only", "members only", "private video",
        "this video is private", "video is private", "not authorized to access",
    ),
    "geo_blocked": ("in your country", "geo restrict", "geo-restrict"),
    "content_unavailable": ("unavailable", "not available", "removed", "not found", "no video formats"),
    "unsupported_url": ("no suitable extractor", "unsupported url", "must start with http"),
}


@app.exception_handler(HTTPException)
async def error_response(request: Request, e: HTTPException):
    text = str(e.detail).lower()
    code = "unauthorized" if e.status_code == 401 else next(
        (code for code, words in ERROR_CODES.items() if any(w in text for w in words)), "extraction_failed")
    return JSONResponse(
        {"ok": False, "error": {"code": code, "message": str(e.detail)[:280]}, "detail": e.detail},
        status_code=e.status_code,
    )


def require_key(x_api_key: str = Header("")):
    if not API_KEY:
        raise HTTPException(503, "API_KEY is not configured on the server")
    if not hmac.compare_digest(x_api_key.encode(), API_KEY.encode()):
        raise HTTPException(401, "Missing or wrong X-API-Key header")


def enforce_rate_limit(request: Request):
    # Lightweight per-instance abuse control for the public mobile endpoint.
    # Configure a shared gateway/WAF limit as well when running multiple replicas.
    client_ip = request.client.host if request.client else "unknown"
    now = time.monotonic()
    bucket = request_times[client_ip]
    while bucket and now - bucket[0] > RATE_LIMIT_WINDOW:
        bucket.popleft()
    if len(bucket) >= RATE_LIMIT_MAX:
        raise HTTPException(429, "Too many requests. Please wait before trying again.")
    bucket.append(now)


def sign(url: str, kind: str, quality: int | str, expires: int) -> str:
    message = f"{url}\n{kind}\n{quality}\n{expires}".encode()
    return hmac.new(API_KEY.encode(), message, hashlib.sha256).hexdigest()


def options(**extra):
    return {
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "noplaylist": True,
        "extract_flat": "in_playlist",
        "playlistend": 1,
        "socket_timeout": 20,
        # "Any link" needs the generic extractor, which opens whatever address it is
        # given: the proxy refuses private ones.
        "proxy": PROXY,
        **extra,
    }


def get_info(url: str) -> dict:
    if urlparse(url).scheme not in ("http", "https"):
        raise HTTPException(400, "url must start with http:// or https://")
    for attempt in range(3):
        try:
            with yt_dlp.YoutubeDL(options()) as ydl:
                info = ydl.extract_info(url, download=False)
            break
        except yt_dlp.utils.DownloadError as e:
            # Some sites fail at random and work on the next try.
            if attempt == 2 or "No video formats found" not in str(e):
                raise HTTPException(422, str(e).removeprefix("ERROR: "))
    if info.get("_type") == "playlist" and info.get("extractor_key") == "Generic" and info.get("entries"):
        # A web page with several videos on it: take the first one.
        first = info["entries"][0]
        info = {**first, "extractor_key": "Generic", "webpage_url": url}
    if info.get("_type") == "playlist":
        raise HTTPException(400, "Playlists are not supported, send a single video link")
    if info.get("is_live"):
        raise HTTPException(400, "Live streams are not supported")
    if (info.get("duration") or 0) > MAX_DURATION:
        raise HTTPException(413, "Media is longer than the allowed duration")
    return info


def describe(f: dict) -> dict | None:
    if not f.get("url") or f.get("ext") == "mhtml":
        return None
    vcodec, acodec = f.get("vcodec"), f.get("acodec")
    if vcodec == "none" and acodec == "none":
        return None
    kind = "audio" if vcodec == "none" else "video_only" if acodec == "none" else "video"
    return {
        "format_id": f.get("format_id"),
        "type": kind,
        "ext": f.get("ext"),
        "width": f.get("width"),
        "height": f.get("height"),
        "bitrate_kbps": f.get("tbr"),
        "size_bytes": f.get("filesize") or f.get("filesize_approx"),
        "protocol": f.get("protocol"),
        "url": f["url"],
        "http_headers": f.get("http_headers", {}),
    }


QUALITIES = {"4K": 2160, "1080p": 1080, "720p": 720, "480p": 480}


def app_variants(url: str, base: str, raw: list[dict], expires: int) -> list[dict]:
    """The quality/format grid the Genius Media app picks from."""
    videos = [f for f in raw if f.get("vcodec") != "none"]
    sizes = [min(f.get("width") or f["height"], f["height"]) for f in videos if f.get("height")]
    top = max(sizes, default=0)
    has_audio = any(f.get("acodec") != "none" for f in raw)
    # iPhones cannot play VP9 or AV1 in MP4, which is often all there is in 4K.
    mp4_4k = any(
        min(f.get("width") or 0, f.get("height") or 0) > 1440
        and str(f.get("vcodec")).startswith(("avc", "h264", "hvc", "hev", "h265"))
        for f in videos
    )
    variants = []
    for quality, height in QUALITIES.items():
        for fmt in ("MP4", "MKV", "M4A", "MP3"):
            mode = "audio" if fmt in ("M4A", "MP3") else "video"
            if mode == "audio":
                available = has_audio
            else:
                # The smallest choice stays open for sources below it.
                available = bool(videos) and (top >= height or quality == "480p" or (not top and quality != "4K"))
                if fmt == "MP4" and quality == "4K":
                    available = available and mp4_4k
            kind = "audio" if mode == "audio" else "video"
            signed_quality = 0 if kind == "audio" else height
            signature = sign(url, kind, signed_quality, expires)
            query = urlencode({
                "url": url, "kind": kind, "quality": signed_quality,
                "format": fmt.lower(), "expires": expires, "sig": signature
            })
            variants.append({
                "quality": quality,
                "format": fmt,
                "mode": mode,
                "label": f"{fmt} · {'Audio' if mode == 'audio' else quality}",
                "filesize": None,
                "available": available,
                "download_url": f"{base}/download?{query}",
            })
    return variants


@app.get("/health")
def health():
    return {"status": "ok"}

@app.get("/search", dependencies=[Depends(enforce_rate_limit)])
async def search_youtube(q: str, limit: int = 8):
    """Search public YouTube metadata only; this endpoint does not download media."""
    query = q.strip()
    if not query or len(query) > 160:
        raise HTTPException(400, "Search query must be between 1 and 160 characters")
    if not API_KEY:
        raise HTTPException(503, "API_KEY is not configured on the server")
    count = max(1, min(limit, 12))

    def run_search():
        with yt_dlp.YoutubeDL(options(extract_flat=True, playlistend=count)) as ydl:
            result = ydl.extract_info(f"ytsearch{count}:{query}", download=False)
        entries = result.get("entries") or []
        items = []
        for entry in entries:
            video_id = entry.get("id")
            if not video_id:
                continue
            items.append({
                "id": video_id,
                "title": entry.get("title") or "YouTube video",
                "channel": entry.get("channel") or entry.get("uploader") or "",
                "duration": entry.get("duration"),
                "thumbnail": entry.get("thumbnail") or (
                    f"https://i.ytimg.com/vi/{video_id}/hqdefault.jpg"
                ),
                "url": entry.get("webpage_url") or f"https://www.youtube.com/watch?v={video_id}",
            })
        return items

    try:
        items = await asyncio.to_thread(run_search)
    except yt_dlp.utils.DownloadError as e:
        raise HTTPException(422, str(e).removeprefix("ERROR: "))
    return {"ok": True, "results": items}


async def requested_url(request: Request) -> str:
    """The video link from ?url=, a JSON body or a form body."""
    data = dict(request.query_params)
    if request.method == "POST":
        body = (await request.body())[:8192].decode(errors="replace")
        if "json" in request.headers.get("content-type", "") or body.lstrip().startswith("{"):
            try:
                parsed = json.loads(body)
            except ValueError:
                raise HTTPException(400, "The request body is not valid JSON")
            if isinstance(parsed, dict):
                data.update(parsed)
        else:
            data.update({k: v[0] for k, v in parse_qs(body).items()})
    url = data.get("url") or data.get("link")
    if not isinstance(url, str) or not url.strip() or len(url) > 2048:
        raise HTTPException(400, 'Send the video link as "url"')
    return url.strip()


@app.api_route("/extract", methods=["GET", "POST"], dependencies=[Depends(enforce_rate_limit)])
async def extract(request: Request, url: str = Depends(requested_url)):
    if not API_KEY:
        raise HTTPException(503, "API_KEY is not configured on the server")
    async with extract_slots:
        info = await asyncio.to_thread(get_info, url)
    raw = info.get("formats") or [info]
    formats = [d for f in raw if (d := describe(f))]
    has_video = any(f["type"] != "audio" for f in formats)
    heights = sorted(
        {min(f["width"] or f["height"], f["height"]) for f in formats if f["type"] != "audio" and f["height"]},
        reverse=True,
    )

    host = request.headers.get("host", request.url.netloc)
    scheme = request.headers.get("x-forwarded-proto", request.url.scheme)
    expires = int(time.time()) + LINK_TTL

    def link(kind: str, quality: int) -> str:
        query = urlencode({"url": url, "kind": kind, "quality": quality, "expires": expires,
                           "sig": sign(url, kind, quality, expires)})
        return f"{scheme}://{host}/download?{query}"

    downloads = [{"type": "video", "quality": h, "url": link("video", h)} for h in heights]
    if has_video and not downloads:
        downloads = [{"type": "video", "quality": 1080, "url": link("video", 1080)}]
    downloads.append({"type": "audio", "quality": 0, "ext": "mp3", "url": link("audio", 0)})

    variants = app_variants(url, f"{scheme}://{host}", raw, expires)
    return {
        "ok": True,
        "webpage_url": info.get("webpage_url") or url,
        "is_direct": False,
        "qualities": [q for q in QUALITIES if any(
            v["quality"] == q and v["mode"] == "video" and v["available"] for v in variants)],
        "formats": [f for f in ("MP4", "MKV", "M4A", "MP3") if any(
            v["format"] == f and v["available"] for v in variants)],
        "variants": variants,
        "title": info.get("title") or "media",
        "uploader": info.get("uploader"),
        "duration_seconds": info.get("duration"),
        "thumbnail": info.get("thumbnail"),
        "source": info.get("extractor_key"),
        "downloads": downloads,
        "sources": formats,
    }


def fetch(url: str, kind: str, quality: int, fmt: str, folder: str) -> tuple[str, str]:
    info = get_info(url)
    broken: list[str] = []
    for attempt in range(3):
        skip = "".join(f"[format_id!={i}]" for i in broken)
        extra = {
            "outtmpl": os.path.join(folder, "media.%(ext)s"),
            "max_filesize": MAX_FILE_MB * 1024 * 1024,
        }
        if kind == "audio":
            extra["format"] = f"ba{skip}/b{skip}"
            extra["postprocessors"] = [
                {"key": "FFmpegExtractAudio", "preferredcodec": fmt, "preferredquality": "192"}
            ]
        else:
            extra["format"] = f"bv*{skip}+ba{skip}/b{skip}"
            extra["format_sort"] = [f"res:{quality or 1080}", "vcodec:h264", "acodec:aac"]
            extra["merge_output_format"] = fmt
            if info.get("extractor_key") == "Facebook" and fmt == "mp4":
                # Its separate streams are AV1, which most iPhones can't play;
                # the ready-made "hd" and "sd" files are H.264.
                extra["format"] = f"b[format_id=hd]{skip}/b[format_id=sd]{skip}/{extra['format']}"
            # Single-file sources skip the merge, so convert their container too.
            extra["postprocessors"] = [{"key": "FFmpegVideoRemuxer", "preferedformat": fmt}]
        try:
            with yt_dlp.YoutubeDL(options(**extra)) as ydl:
                result = ydl.extract_info(url)
        except yt_dlp.utils.DownloadError as e:
            if attempt == 2:
                raise HTTPException(422, str(e).removeprefix("ERROR: "))
            continue
        files = [f for f in os.listdir(folder) if not f.endswith((".part", ".ytdl"))]
        # "media.ext" is a finished file; "media.f137.mp4" is one half of an unfinished merge.
        done = [f for f in files if f.count(".") == 1]
        if done and os.path.getsize(os.path.join(folder, done[0])) > 1024:
            files = done
            break
        if not done:
            raise HTTPException(413, f"File is larger than {MAX_FILE_MB} MB")
        # Some CDN variants answer with a stub instead of the media: try another one.
        broken += result.get("format_id", "").split("+")
        for f in os.listdir(folder):
            os.remove(os.path.join(folder, f))
    else:
        raise HTTPException(502, "The source site did not return the media file")
    # max_filesize cannot stop streams of unknown size, so check the result too.
    if os.path.getsize(os.path.join(folder, files[0])) > MAX_FILE_MB * 1024 * 1024:
        raise HTTPException(413, f"File is larger than {MAX_FILE_MB} MB")
    ext = files[0].rsplit(".", 1)[-1]
    title = "".join(c for c in (info.get("title") or "media") if c.isprintable() and c not in '\\/:*?"<>|')
    return os.path.join(folder, files[0]), f"{title[:80].strip() or 'media'}.{ext}"


@app.get("/download")
async def download(
    url: str,
    kind: Literal["video", "audio"] | None = None,
    mode: Literal["video", "audio"] | None = None,
    quality: str = "1080p",
    format: Literal["mp4", "mkv", "mp3", "m4a"] | None = None,
    expires: int = 0,
    sig: str = "",
    x_api_key: str = Header(""),
):
    """Opened either with a signed link from /extract or with the X-API-Key header."""
    kind = kind or mode or "video"
    if sig and API_KEY:
        if not hmac.compare_digest(sig.encode(), sign(url, kind, quality, expires).encode()):
            raise HTTPException(403, "Invalid download link")
        if expires < time.time():
            raise HTTPException(410, "Download link expired, call /extract again")
    else:
        require_key(x_api_key)
    height = QUALITIES.get(quality) or (int(quality) if quality.isdigit() else 1080)
    fmt = format or ("mp3" if kind == "audio" else "mp4")
    if (fmt in ("mp3", "m4a")) != (kind == "audio"):
        raise HTTPException(400, "format does not match the kind of download")
    folder = tempfile.mkdtemp()
    try:
        async with download_slots:
            path, name = await asyncio.to_thread(fetch, url, kind, height, fmt, folder)
    except BaseException:
        shutil.rmtree(folder, ignore_errors=True)
        raise
    return FileResponse(path, filename=name, background=BackgroundTask(shutil.rmtree, folder, ignore_errors=True))
