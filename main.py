import asyncio
import hashlib
import hmac
import json
import os
import shutil
import tempfile
import time
from typing import Literal
from urllib.parse import parse_qs, urlencode, urlparse

import yt_dlp
from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from starlette.background import BackgroundTask

API_KEY = os.environ.get("API_KEY", "")
LINK_TTL = int(os.environ.get("LINK_TTL_SECONDS", 3600))
MAX_FILE_MB = int(os.environ.get("MAX_FILE_MB", 500))
MAX_DURATION = int(os.environ.get("MAX_DURATION_SECONDS", 3 * 3600))
download_slots = asyncio.Semaphore(int(os.environ.get("MAX_CONCURRENT_DOWNLOADS", 3)))
extract_slots = asyncio.Semaphore(8)

app = FastAPI(title="Media Extractor API")
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["GET", "POST"], allow_headers=["X-API-Key", "Content-Type"])


def require_key(x_api_key: str = Header("")):
    if not API_KEY:
        raise HTTPException(503, "API_KEY is not configured on the server")
    if not hmac.compare_digest(x_api_key.encode(), API_KEY.encode()):
        raise HTTPException(401, "Missing or wrong X-API-Key header")


def sign(url: str, kind: str, quality: int, expires: int) -> str:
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
        # The generic extractor fetches any address, including private network ones.
        "allowed_extractors": ["default", "-generic"],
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


@app.get("/health")
def health():
    return {"status": "ok"}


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


@app.api_route("/extract", methods=["GET", "POST"], dependencies=[Depends(require_key)])
async def extract(request: Request, url: str = Depends(requested_url)):
    async with extract_slots:
        info = await asyncio.to_thread(get_info, url)
    formats = [d for f in info.get("formats") or [info] if (d := describe(f))]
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

    return {
        "title": info.get("title"),
        "uploader": info.get("uploader"),
        "duration_seconds": info.get("duration"),
        "thumbnail": info.get("thumbnail"),
        "source": info.get("extractor_key"),
        "downloads": downloads,
        "formats": formats,
    }


def fetch(url: str, kind: str, quality: int, folder: str) -> tuple[str, str]:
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
                {"key": "FFmpegExtractAudio", "preferredcodec": "mp3", "preferredquality": "192"}
            ]
        else:
            extra["format"] = f"bv*{skip}+ba{skip}/b{skip}"
            extra["format_sort"] = [f"res:{quality or 1080}", "vcodec:h264", "acodec:aac"]
            extra["merge_output_format"] = "mp4"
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
async def download(url: str, kind: Literal["video", "audio"], quality: int, expires: int, sig: str):
    if not API_KEY or not hmac.compare_digest(sig.encode(), sign(url, kind, quality, expires).encode()):
        raise HTTPException(403, "Invalid download link")
    if expires < time.time():
        raise HTTPException(410, "Download link expired, call /extract again")
    folder = tempfile.mkdtemp()
    try:
        async with download_slots:
            path, name = await asyncio.to_thread(fetch, url, kind, quality, folder)
    except BaseException:
        shutil.rmtree(folder, ignore_errors=True)
        raise
    return FileResponse(path, filename=name, background=BackgroundTask(shutil.rmtree, folder, ignore_errors=True))
