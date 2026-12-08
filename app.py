"""
Reel & Video Saver - a small local app for downloading videos/reels/audio
from YouTube, Instagram and Pinterest using yt-dlp.

Run:  python app.py   then open http://127.0.0.1:5000  (landing page)
                                     http://127.0.0.1:5000/app (the app UI)
Needs: Python 3.9+, ffmpeg installed (for merging video+audio and MP3).

Only download content you own, have permission to use, or that is
licensed for reuse. Respect each platform's terms and creators' rights.
"""
import json
import os
import re
import shutil
import tempfile
import threading
import time
import uuid
from urllib.parse import urlparse
from urllib.request import Request, urlopen

from flask import Flask, jsonify, request, send_file, abort, Response
from werkzeug.middleware.proxy_fix import ProxyFix
import yt_dlp

app = Flask(__name__)
# Render sits in front of us: trust X-Forwarded-Proto/Host so canonical,
# sitemap and Open Graph URLs come out as https://<your-host>/, not http.
app.wsgi_app = ProxyFix(app.wsgi_app, x_proto=1, x_host=1, x_for=1)
DOWNLOAD_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "downloads")
os.makedirs(DOWNLOAD_DIR, exist_ok=True)
INDEX_FILE = os.path.join(DOWNLOAD_DIR, "index.json")
INDEX_LOCK = threading.Lock()
SEED_COLLECTIONS = ["Motion refs", "B-roll", "Sound and music", "Unsorted"]
for _c in SEED_COLLECTIONS:
    os.makedirs(os.path.join(DOWNLOAD_DIR, _c), exist_ok=True)

ALLOWED_HOSTS = (
    "youtube.com", "youtu.be", "instagram.com",
    "pinterest.com", "pin.it",
)
# Optional: path to a cookies.txt (needed for some private/age-gated/Instagram items)
COOKIES_FILE = os.environ.get("COOKIES_FILE", "")
# Cloud hosts have no file system you control: paste the cookies.txt CONTENT
# into a COOKIES_TXT environment variable (e.g. in Render's dashboard) instead.
COOKIES_TXT = os.environ.get("COOKIES_TXT", "")
if not COOKIES_FILE and COOKIES_TXT.strip():
    try:
        _cookie_path = os.path.join(tempfile.gettempdir(), "reeldrop_cookies.txt")
        with open(_cookie_path, "w", encoding="utf-8") as _cf:
            _cf.write(COOKIES_TXT)
        COOKIES_FILE = _cookie_path
    except OSError:
        pass

jobs = {}  # job_id -> dict(status, percent, filename, error, title)


def allowed(url: str) -> bool:
    try:
        p = urlparse(url)
    except Exception:
        return False
    if p.scheme not in ("http", "https") or not p.hostname:
        return False
    host = p.hostname.lower()
    return any(host == h or host.endswith("." + h) for h in ALLOWED_HOSTS)


def platform_of(url: str) -> str:
    try:
        host = (urlparse(url).hostname or "").lower()
    except Exception:
        return ""
    if host == "youtu.be" or host == "youtube.com" or host.endswith(".youtube.com"):
        return "youtube"
    if host == "instagram.com" or host.endswith(".instagram.com"):
        return "instagram"
    if host in ("pinterest.com", "pin.it") or host.endswith(".pinterest.com"):
        return "pinterest"
    return ""


def safe_collection(name) -> str:
    name = re.sub(r"[^\w\- ]", "", str(name or "")).strip()[:32]
    return name


def base_opts():
    opts = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        # keep download progress out of the server console/logs
        "noprogress": True,
        # never hang forever on a slow/blocked connection (pin.it used to stall)
        "socket_timeout": 20,
        # photo posts (Instagram slides, image pins) have no *video* formats;
        # keep their metadata instead of aborting the whole extraction
        "ignore_no_formats_error": True,
    }
    if COOKIES_FILE and os.path.exists(COOKIES_FILE):
        opts["cookiefile"] = COOKIES_FILE
    return opts


# ---------------------------------------------------------------- library index
def index_read() -> list:
    try:
        with open(INDEX_FILE, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, list) else []
    except Exception:
        return []


def index_add(rec: dict):
    try:
        with INDEX_LOCK:
            data = index_read()
            data.insert(0, rec)
            with open(INDEX_FILE, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False)
    except Exception:
        pass


def dir_stats(path: str):
    count = size = 0
    for root, _dirs, files in os.walk(path):
        for fn in files:
            if fn == "index.json" or fn.endswith((".part", ".ytdl")):
                continue
            try:
                size += os.path.getsize(os.path.join(root, fn))
                count += 1
            except OSError:
                pass
    return count, size


def clean_err(e):
    msg = re.sub(r"\x1b\[[0-9;]*m", "", str(e))
    msg = msg.replace("ERROR: ", "")[:300]
    low = msg.lower()
    if "not a bot" in low or "sign in to confirm" in low:
        return ("YouTube asked to confirm you're not a bot. Wait a minute and try "
                "again — if it keeps happening, add your cookies (see Settings).")
    if "no video formats found" in low or "requested format is not available" in low:
        return ("No video in this post — it looks like photos. "
                "Choose the Pins format to save it.")
    return msg


# ------------------------------------------------------------------ extraction
_BOT_RE = re.compile(r"not a bot|sign in to confirm", re.I)
# player clients that still work when YouTube bot-checks the server's IP
_YT_CLIENTS = ("android", "tv", "web_safari", "ios")
IMG_EXTS = ("png", "jpg", "jpeg", "webp", "gif")
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36")


def extract(url, opts, download=False):
    """yt-dlp extract_info, retrying other YouTube clients on bot checks."""
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            return ydl.extract_info(url, download=download)
    except Exception as e:
        if platform_of(url) != "youtube" or not _BOT_RE.search(str(e)):
            raise
        first = e
        for client in _YT_CLIENTS:
            opts2 = dict(opts)
            opts2["extractor_args"] = {"youtube": {"player_client": [client]}}
            try:
                with yt_dlp.YoutubeDL(opts2) as ydl:
                    return ydl.extract_info(url, download=download)
            except Exception as e2:
                if not _BOT_RE.search(str(e2)):
                    raise  # a different problem - surface it instead
        raise first


def entries_of(d):
    """Flatten a result into a list of entry dicts (carousels are playlists)."""
    if not isinstance(d, dict):
        return []
    if d.get("_type") == "playlist":
        return [e for e in (d.get("entries") or []) if isinstance(e, dict)]
    return [d]


def thumbs_of(e):
    return [t for t in (e.get("thumbnails") or []) if t.get("url")]


def pick_thumb(e):
    ts = thumbs_of(e)
    if ts:
        best = max(ts, key=lambda t: (t.get("width") or 0) * (t.get("height") or 0))
        return best.get("url")
    return e.get("thumbnail")


def image_format_of(e):
    """Largest still image of a photo entry, expressed as a yt-dlp format."""
    ts = thumbs_of(e)
    if not ts:
        return []

    def score(t):
        url = (t.get("url") or "").lower()
        area = (t.get("width") or 0) * (t.get("height") or 0)
        if "originals" in url:  # Pinterest full-size path
            return 10 ** 12 + area
        m = re.search(r"[?&]stp=([^&]*)", url)  # Instagram CDN transforms
        if m:
            stp = m.group(1)
            cropped = stp.startswith("c")  # c0.80.640.640a = carousel crop
            sm = re.search(r"[sp](\d{2,4})x(\d{2,4})", stp)
            if sm:
                area += int(sm.group(1)) * int(sm.group(2))
            elif not cropped:  # no size cap = full-resolution image
                area += 10 ** 10
            if cropped:  # never pick a cropped variant over a clean one
                area -= 10 ** 9
            return area
        m2 = re.search(r"/(\d{2,4})x/", url)  # Pinterest size folders
        if m2:
            area += int(m2.group(1)) ** 2
        return area

    best = max(ts, key=score)
    url = best["url"]
    ext = "jpg"
    m = re.search(r"\.([A-Za-z]{3,4})(?:[?#]|$)", url.split("?")[0])
    if m and m.group(1).lower() in IMG_EXTS:
        ext = "jpg" if m.group(1).lower() == "jpeg" else m.group(1).lower()
    return [{
        "format_id": "image",
        "url": url,
        "ext": ext,
        "width": best.get("width"),
        "height": best.get("height"),
        "vcodec": "none",
        "acodec": "none",
        "quality": -1,
    }]


# ---------------------------------------------------------------------- api
@app.post("/api/info")
def info():
    url = (request.json or {}).get("url", "").strip()
    if not allowed(url):
        return jsonify(error="Please paste a YouTube, Instagram or Pinterest link."), 400
    try:
        d = extract(url, base_opts())
    except Exception as e:
        return jsonify(error=clean_err(e)), 400

    entries = entries_of(d)
    video_entries = [e for e in entries if e.get("formats")]
    photo_entries = [e for e in entries if not e.get("formats") and thumbs_of(e)]

    # what can actually be saved from this link?
    modes = []
    if video_entries:
        modes = ["video", "audio"]
    if photo_entries:
        modes.append("image")
    if not modes:
        return jsonify(error="Couldn't read that link — no video or images found."), 400

    heights, sizes, audio_size = set(), {}, 0
    for e in video_entries:
        for f in e.get("formats") or []:
            sz = f.get("filesize") or f.get("filesize_approx") or 0
            if f.get("height"):
                heights.add(f["height"])
                if sz:
                    sizes[f["height"]] = max(sizes.get(f["height"], 0), sz)
            elif sz and f.get("vcodec") in (None, "none"):
                audio_size = max(audio_size, sz)

    def first(key):
        if d.get(key):
            return d.get(key)
        for e in entries:
            if e.get(key):
                return e.get(key)
        return None

    duration = d.get("duration")
    if not duration and len(entries) > 1:
        ds = [e.get("duration") for e in entries if e.get("duration")]
        duration = sum(ds) if ds else None
    thumb = d.get("thumbnail") or next(
        (t for t in (pick_thumb(e) for e in entries) if t), None)

    return jsonify(
        title=first("title") or "Untitled",
        thumbnail=thumb,
        uploader=first("uploader") or first("channel"),
        duration=duration,
        heights=sorted(heights, reverse=True),
        sizes={str(k): v for k, v in sizes.items()},
        audio_size=audio_size,
        platform=platform_of(url),
        modes=modes,
        image_count=len(photo_entries),
    )


def run_job(job_id, url, mode, height, collection=""):
    job = jobs[job_id]
    base = DOWNLOAD_DIR if not collection else os.path.join(DOWNLOAD_DIR, collection)
    out_dir = os.path.join(base, job_id)
    os.makedirs(out_dir, exist_ok=True)
    job["dir"] = out_dir

    def hook(h):
        if h["status"] == "downloading":
            total = h.get("total_bytes") or h.get("total_bytes_estimate") or 0
            job["downloaded"] = h.get("downloaded_bytes") or 0
            if total:
                job["total"] = total
                job["percent"] = round(job["downloaded"] / total * 100, 1)
        elif h["status"] == "finished":
            job["percent"] = 100
            job["status"] = "processing"

    opts = base_opts()
    opts.update({
        "outtmpl": os.path.join(out_dir, "%(title).80B [%(id)s].%(ext)s"),
        "progress_hooks": [hook],
        "restrictfilenames": False,
        "windowsfilenames": True,
    })
    if mode == "audio":
        opts["format"] = "bestaudio/best"
        opts["postprocessors"] = [{
            "key": "FFmpegExtractAudio", "preferredcodec": "mp3", "preferredquality": "192",
        }]
    elif mode == "image":
        # not used for downloading - images are fetched directly below
        opts["format"] = "best"
    else:
        h = f"[height<={height}]" if height else ""
        opts["format"] = f"bestvideo{h}+bestaudio/best{h}/best"
        opts["merge_output_format"] = "mp4"

    try:
        job["status"] = "downloading"
        # Phase 1: metadata only, so photo entries can be shaped for this mode
        d = extract(url, opts)
        entries = entries_of(d)
        photos = [e for e in entries if not e.get("formats")]
        photo_files = set()  # files already indexed by save_photos

        def save_photos(pool, start=0, span=100):
            """Pull still images straight from their CDN URLs - yt-dlp's
            video format selector refuses image-only entries, so bypass it."""
            imgs = []
            for e in pool:
                fmts = image_format_of(e)
                if fmts:
                    imgs.append((e, fmts[0]))
            if not imgs:
                return 0
            base = job.get("title") or d.get("title") or next(
                (e.get("title") for e in entries if e.get("title")), None)
            total = len(imgs)
            for i, (e, fmt) in enumerate(imgs):
                label = ((e.get("title") if total > 1 else None) or base or "image")
                name = (re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", str(label))[:80]
                        .strip(" .") or "image")
                eid = str(e.get("id") or i + 1)
                ext = fmt.get("ext") or "jpg"
                fn = f"{name} [{eid}].{ext}"
                path = os.path.join(out_dir, fn)
                req = Request(fmt["url"], headers={"User-Agent": UA, "Referer": url})
                with urlopen(req, timeout=60) as resp, open(path, "wb") as fh:
                    shutil.copyfileobj(resp, fh)
                try:
                    size = os.path.getsize(path)
                except OSError:
                    size = 0
                if i == 0 and not job.get("filename"):
                    job["filename"] = fn
                photo_files.add(fn)
                # never rewind the bar if the video pass already hit 100%
                job["percent"] = max(int(job.get("percent") or 0),
                                     int(start + (i + 1) * span / total))
                index_add({
                    "job_id": job_id,
                    "file": os.path.relpath(path, DOWNLOAD_DIR).replace("\\", "/"),
                    "title": label,
                    "url": url,
                    "platform": platform_of(url),
                    "mode": "image",
                    "height": None,
                    "collection": collection or "Unsorted",
                    "size": size,
                    "thumb": pick_thumb(e) or d.get("thumbnail"),
                    "ts": int(time.time()),
                })
            return total

        if mode == "image":
            # photo slides (or video posters when the post has no photos)
            got = save_photos(photos or entries)
            if not got:
                raise RuntimeError("No images found in this post.")
            job["status"] = "done"
            return
        # video/audio: save the clip, then any photo slides in the same job
        with_video = [e for e in entries if e.get("formats")]
        if d.get("_type") == "playlist":
            d["entries"] = with_video
        if not with_video:
            if photos:
                got = save_photos(photos)
                job["status"] = "done"
                return
            raise RuntimeError(
                "This post has photos only — choose the Pins format to save it.")
        # Phase 2: download what we shaped
        with yt_dlp.YoutubeDL(opts) as ydl:
            d = ydl.process_ie_result(d, download=True)
        job["title"] = d.get("title") or (entries[0].get("title") if entries else None)

        # Phase 3: a mixed carousel also has photo slides - save those too
        if photos and mode in ("video", "audio"):
            save_photos(photos, start=80, span=20)

        files = [f for f in os.listdir(out_dir)
                 if not f.endswith((".part", ".ytdl")) and f not in photo_files]
        if not files:
            if photo_files:          # photos-only post saved above
                job["status"] = "done"
                return
            raise RuntimeError("Nothing was downloaded.")
        job["filename"] = files[0]
        job["status"] = "done"
        thumb = d.get("thumbnail") or next(
            (t for t in (pick_thumb(e) for e in entries) if t), None)
        # a carousel/pin set can produce several files - index every one
        for i, fn in enumerate(files):
            if fn in photo_files:    # already indexed by save_photos
                continue
            path = os.path.join(out_dir, fn)
            try:
                size = os.path.getsize(path)
            except OSError:
                size = 0
            ext = fn.rsplit(".", 1)[-1].lower() if "." in fn else ""
            rec_mode = "image" if ext in IMG_EXTS else mode
            index_add({
                "job_id": job_id,
                "file": os.path.relpath(path, DOWNLOAD_DIR).replace("\\", "/"),
                "title": (job.get("title") or fn) if i == 0 else None,
                "url": url,
                "platform": platform_of(url),
                "mode": rec_mode,
                "height": height if rec_mode == "video" else None,
                "collection": collection or "Unsorted",
                "size": size,
                "thumb": thumb,
                "ts": int(time.time()),
            })
    except Exception as e:
        job["status"] = "error"
        job["error"] = clean_err(e)


@app.post("/api/download")
def download():
    data = request.json or {}
    url = data.get("url", "").strip()
    mode = data.get("mode", "video")
    height = data.get("height")
    collection = safe_collection(data.get("collection"))
    if not allowed(url):
        return jsonify(error="Unsupported link."), 400
    if mode not in ("video", "audio", "image"):
        return jsonify(error="Bad mode."), 400
    try:
        height = int(height) if height else None
    except ValueError:
        height = None
    job_id = uuid.uuid4().hex[:12]
    jobs[job_id] = {
        "status": "queued", "percent": 0, "mode": mode, "height": height,
        "collection": collection or "Unsorted", "url": url, "created": time.time(),
    }
    threading.Thread(target=run_job, args=(job_id, url, mode, height, collection), daemon=True).start()
    return jsonify(job_id=job_id)


@app.get("/api/progress/<job_id>")
def progress(job_id):
    job = jobs.get(job_id)
    if not job:
        abort(404)
    return jsonify(job)


@app.get("/api/file/<job_id>")
def get_file(job_id):
    job = jobs.get(job_id)
    if job and job.get("status") == "done" and job.get("filename"):
        out_dir = job.get("dir") or os.path.join(DOWNLOAD_DIR, job_id)
        path = os.path.join(out_dir, job["filename"])
        if os.path.isfile(path):
            return send_file(path, as_attachment=True, download_name=job["filename"])
    # fall back to the saved library index (files survive server restarts)
    for rec in index_read():
        if rec.get("job_id") == job_id:
            path = os.path.join(DOWNLOAD_DIR, rec.get("file", ""))
            if os.path.isfile(path):
                return send_file(path, as_attachment=True,
                                 download_name=os.path.basename(path))
    # last resort: a folder named like this job that contains a file
    if re.fullmatch(r"[0-9a-f]{12}", job_id):
        for root, _dirs, files in os.walk(DOWNLOAD_DIR):
            if os.path.basename(root) == job_id:
                for fn in files:
                    if not fn.endswith((".part", ".ytdl")) and fn != "index.json":
                        path = os.path.join(root, fn)
                        return send_file(path, as_attachment=True, download_name=fn)
    abort(404)


@app.get("/api/library")
def library():
    idx = {r.get("job_id"): r for r in index_read()}
    items = []
    for root, _dirs, files in os.walk(DOWNLOAD_DIR):
        for fn in files:
            if fn == "index.json" or fn.endswith((".part", ".ytdl")):
                continue
            path = os.path.join(root, fn)
            try:
                size = os.path.getsize(path)
            except OSError:
                continue
            job_id = os.path.basename(os.path.dirname(path))
            rec = idx.get(job_id, {})
            ext = fn.rsplit(".", 1)[-1].lower() if "." in fn else ""
            items.append({
                "id": job_id,
                "name": rec.get("title") or fn,
                "filename": fn,
                "file": os.path.relpath(path, DOWNLOAD_DIR).replace("\\", "/"),
                "size": size,
                "ext": ext,
                "platform": rec.get("platform") or "",
                "mode": rec.get("mode") or (
                    "image" if ext in ("png", "jpg", "jpeg", "webp", "gif")
                    else "audio" if ext in ("mp3", "m4a", "aac", "opus", "wav")
                    else "video"),
                "height": rec.get("height"),
                "collection": rec.get("collection") or "Unsorted",
                "thumb": rec.get("thumb"),
                "ts": rec.get("ts") or 0,
            })
    items.sort(key=lambda x: (-x["ts"], x["name"]))
    total = sum(i["size"] for i in items)
    try:
        du = shutil.disk_usage(DOWNLOAD_DIR)
        disk = {"total": du.total, "free": du.free}
    except OSError:
        disk = {"total": 0, "free": 0}
    return jsonify(items=items, count=len(items), total_size=total, disk=disk)


@app.get("/api/collections")
def collections():
    out = []
    job_dirs, other_dirs = [], []
    root_files = []
    try:
        entries = os.listdir(DOWNLOAD_DIR)
    except OSError:
        entries = []
    for name in entries:
        path = os.path.join(DOWNLOAD_DIR, name)
        if not os.path.isdir(path):
            if name != "index.json" and not name.endswith((".part", ".ytdl")):
                try:
                    root_files.append(os.path.getsize(path))
                except OSError:
                    pass
            continue
        if re.fullmatch(r"[0-9a-f]{12}", name):
            job_dirs.append(path)
        else:
            other_dirs.append(name)
    uns_count, uns_size = len(root_files), sum(root_files)
    for jd in job_dirs:
        c, s = dir_stats(jd)
        uns_count += c
        uns_size += s
    if "Unsorted" in other_dirs:
        c, s = dir_stats(os.path.join(DOWNLOAD_DIR, "Unsorted"))
        uns_count += c
        uns_size += s
    seen = {"Unsorted"}
    for name in SEED_COLLECTIONS:
        if name == "Unsorted":
            out.append({"name": "Unsorted", "count": uns_count, "size": uns_size})
        else:
            c, s = dir_stats(os.path.join(DOWNLOAD_DIR, name))
            out.append({"name": name, "count": c, "size": s})
        seen.add(name)
    for name in sorted(other_dirs):
        if name in seen:
            continue
        c, s = dir_stats(os.path.join(DOWNLOAD_DIR, name))
        out.append({"name": name, "count": c, "size": s})
    return jsonify(collections=out)


@app.get("/api/jobs")
def jobs_list():
    items = []
    for jid, j in jobs.items():
        items.append({
            "job_id": jid,
            "status": j.get("status"),
            "percent": j.get("percent", 0),
            "title": j.get("title"),
            "mode": j.get("mode", "video"),
            "collection": j.get("collection", "Unsorted"),
            "url": j.get("url", ""),
            "error": j.get("error"),
            "downloaded": j.get("downloaded"),
            "total": j.get("total"),
            "created": j.get("created", 0),
        })
    items.sort(key=lambda x: -x["created"])
    return jsonify(jobs=items)


@app.get("/api/settings")
def settings():
    try:
        import yt_dlp.version as _v
        ver = _v.__version__
    except Exception:
        ver = "unknown"
    _count, _size = dir_stats(DOWNLOAD_DIR)
    return jsonify(
        ytdlp=ver,
        ffmpeg=bool(shutil.which("ffmpeg")),
        cookies_set=bool(COOKIES_FILE and os.path.exists(COOKIES_FILE)),
        cookies_file=COOKIES_FILE or "",
        download_dir=DOWNLOAD_DIR,
        size=_size,
    )


# ====================================================================== pages
PAGE_LANDING = r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<link rel="icon" href="data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 48 48'%3E%3Crect width='48' height='48' rx='11' fill='%23FFD21F'/%3E%3Cpath d='M13 11h22l-11 19z' fill='%23FF4F7B' stroke='%23111111' stroke-width='3' stroke-linejoin='round'/%3E%3Crect x='13' y='35' width='22' height='4' rx='2' fill='%23111111'/%3E%3C/svg%3E">
<title>Reeldrop — Free YouTube, Instagram & Pinterest Video Downloader (MP4, MP3, JPG)</title>
<meta name="description" content="Free online video downloader for YouTube, Instagram and Pinterest. Save videos as MP4 up to 1080p, convert to MP3 audio, or grab photo pins as JPG. No ads, no sign-up, instant downloads.">
<meta name="keywords" content="youtube video downloader, instagram reel downloader, pinterest video downloader, download video, video to mp3, mp3 converter, mp4 downloader, download youtube video, download instagram reel, download pinterest pin, reels downloader, online video downloader, free video downloader, yt to mp3, download video online, photo downloader, save video to phone, video downloader no ads, convert video to audio, hq video download">
<meta name="robots" content="index, follow, max-image-preview:large, max-snippet:-1">
<meta name="author" content="Reeldrop">
<meta name="theme-color" content="#FFD21F">
<link rel="canonical" href="{{BASE}}/">
<link rel="alternate" hreflang="en" href="{{BASE}}/">
<link rel="alternate" hreflang="x-default" href="{{BASE}}/">
<meta property="og:type" content="website">
<meta property="og:site_name" content="Reeldrop">
<meta property="og:title" content="Free YouTube, Instagram & Pinterest Video Downloader">
<meta property="og:description" content="Paste a link. Save the clip. Download videos as MP4, audio as MP3 and photo pins as JPG — free, fast and without ads.">
<meta property="og:url" content="{{BASE}}/">
<meta property="og:image" content="{{BASE}}/og-image.png">
<meta property="og:locale" content="en_US">
<meta name="twitter:card" content="summary_large_image">
<meta name="twitter:title" content="Free YouTube, Instagram & Pinterest Video Downloader">
<meta name="twitter:description" content="Paste a link. Save the clip. MP4, MP3 and JPG downloads — free, fast and without ads.">
<meta name="twitter:image" content="{{BASE}}/og-image.png">
<link rel="preconnect" href="https://fonts.googleapis.com"><link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Space+Grotesk:wght@400;500;700&display=swap" rel="stylesheet">
<script type="application/ld+json">
{"@context":"https://schema.org","@type":"WebApplication","name":"Reeldrop",
"url":"{{BASE}}/","applicationCategory":"MultimediaApplication","operatingSystem":"Any (web browser)",
"description":"Free online video downloader for YouTube, Instagram and Pinterest. Save videos as MP4, convert to MP3 audio, and download photo pins as JPG.",
"browserRequirements":"Requires JavaScript","inLanguage":"en",
"offers":{"@type":"Offer","price":"0","priceCurrency":"USD"},
"featureList":"MP4 video download up to 1080p | MP3 audio conversion | JPG photo and pin download | Built-in media library",
"availableLanguage":"en"}
</script>
<script type="application/ld+json">
{"@context":"https://schema.org","@type":"FAQPage","mainEntity":[
{"@type":"Question","name":"How do I download a YouTube video online?","acceptedAnswer":{"@type":"Answer","text":"Paste the YouTube link into Reeldrop, press Fetch, choose Video MP4 and the quality you want, then press Download. The file saves straight to your device — no sign-up and no ads."}},
{"@type":"Question","name":"Can I convert a video to MP3?","acceptedAnswer":{"@type":"Answer","text":"Yes. Pick Audio MP3 in Reeldrop and the audio is extracted and converted for you. You see the approximate file size before you start."}},
{"@type":"Question","name":"Does Reeldrop download Instagram reels?","acceptedAnswer":{"@type":"Answer","text":"Yes. Paste an Instagram reel, post or carousel link. Carousels save their video and photo slides together, and photo-only posts save as JPG."}},
{"@type":"Question","name":"Can I download Pinterest pins and videos?","acceptedAnswer":{"@type":"Answer","text":"Yes. Paste any Pinterest or pin.it link. Pinterest links open with the Pins JPG format pre-selected so still images download at full size, and video pins download as MP4."}},
{"@type":"Question","name":"Is this video downloader free?","acceptedAnswer":{"@type":"Answer","text":"Yes. Reeldrop is free to use with no ads, no watermarks and no account. You pick the format and quality yourself."}},
{"@type":"Question","name":"What formats and quality can I download?","acceptedAnswer":{"@type":"Answer","text":"Video saves as MP4 up to 1080p, audio saves as MP3 at 192kbps, and photos and pins save as JPG. You choose the quality after you fetch the link."}}]}
</script>
<style>
:root{--paper:#FFFDF8;--ink:#111111;--sun:#FFD21F;--pink:#FF4F7B;--violet:#9B87FF;--green:#3CC73C;
--line:3px solid var(--ink);--sh:4px 4px 0 var(--ink)}
*{box-sizing:border-box}html{scroll-behavior:smooth}
body{margin:0;background:var(--paper);color:var(--ink);font:16px/1.55 "Space Grotesk",system-ui,sans-serif}
h1,h2,h3{font-family:"Space Grotesk",system-ui,sans-serif;letter-spacing:-.02em;font-weight:700}
.wrap{max-width:1080px;margin:0 auto;padding:0 20px}
a{color:inherit}
/* header */
header{position:sticky;top:0;z-index:20;background:var(--sun);border-bottom:var(--line)}
.hrow{display:flex;align-items:center;gap:18px;padding:12px 0}
.logo{display:flex;align-items:center;gap:10px;font-weight:700;font-size:19px}
.logomark{width:38px;height:38px;flex:0 0 38px}
.lbox{fill:var(--sun)}header .lbox{fill:#fff}
nav{margin-left:auto;display:flex;align-items:center;gap:22px;font-weight:500;font-size:14.5px}
nav a{text-decoration:none}nav a:hover{text-decoration:underline}
.btn{display:inline-flex;align-items:center;gap:8px;border:var(--line);border-radius:12px;background:#fff;
padding:10px 16px;font-weight:700;font-size:14px;box-shadow:3px 3px 0 var(--ink);cursor:pointer;text-decoration:none;
font-family:inherit;color:inherit;transition:transform .06s}
.btn:active{transform:translate(2px,2px);box-shadow:1px 1px 0 var(--ink)}
.btn.pink{background:var(--pink);color:#fff}
/* hero */
.hero{background:var(--sun);border-bottom:var(--line);position:relative;overflow:hidden}
.hgrid{position:relative;display:grid;grid-template-columns:1fr;gap:44px;align-items:center;padding:52px 0 60px;max-width:760px}
.badge{display:inline-block;background:#fff;border:var(--line);border-radius:999px;padding:7px 16px;font-weight:700;font-size:13px;box-shadow:3px 3px 0 var(--ink)}
h1{font-size:clamp(40px,6.5vw,84px);line-height:1.02;margin:22px 0 14px}
.lead{font-size:17px;font-weight:500;max-width:520px;margin:0 0 26px}
.fetchcard{background:#fff;border:var(--line);border-radius:16px;box-shadow:var(--sh);padding:16px;max-width:560px}
.frow{display:flex;gap:10px}
.frow input{flex:1;min-width:0;border:var(--line);border-radius:12px;padding:13px 15px;font:500 15px "Space Grotesk",sans-serif;background:var(--paper)}
.frow input:focus{outline:2px solid var(--violet)}
.fmeta{display:flex;align-items:center;gap:10px;margin-top:12px;flex-wrap:wrap}
.tchip{border:var(--line);border-radius:999px;padding:5px 13px;font-weight:700;font-size:13px;background:#fff}
.tchip.y{background:var(--sun)}
.tnote{font-size:13px;font-weight:500;color:#555}
.msg{margin-top:10px;font-size:14px;font-weight:600;min-height:18px}
.msg.err{color:#D81B4F}
/* github */
.gh{padding:9px 11px;display:inline-flex}
.gh svg{width:20px;height:20px;fill:var(--ink);display:block}
/* strip */
.strip{background:var(--ink);color:#fff}
.strip .wrap{display:flex;flex-wrap:wrap;gap:10px 34px;justify-content:space-between;padding:16px 20px;font-weight:700;font-size:clamp(15px,2vw,24px)}
/* sections */
section.pad{padding:64px 0}
h2{font-size:clamp(28px,4vw,44px);margin:0 0 30px}
.steps{display:grid;grid-template-columns:repeat(3,1fr);gap:22px}
.step{background:#fff;border:var(--line);border-radius:16px;box-shadow:var(--sh);padding:22px}
.stepn{width:40px;height:40px;border:var(--line);border-radius:11px;display:grid;place-items:center;font-weight:700;font-size:17px;box-shadow:2px 2px 0 var(--ink)}
.stepn.y{background:var(--sun)}.stepn.p{background:var(--pink)}.stepn.v{background:var(--violet)}
.step h3{font-size:19px;margin:16px 0 6px}
.step p{margin:0;font-size:14.5px;color:#3a3f4a}
.feats{display:grid;grid-template-columns:1fr 1fr;gap:22px}
.feat{border:var(--line);border-radius:16px;box-shadow:var(--sh);padding:22px;display:flex;gap:16px;background:#fff}
.feat .ic{flex:0 0 44px;height:44px;background:#fff;border:var(--line);border-radius:11px;display:grid;place-items:center;font-size:19px;box-shadow:2px 2px 0 var(--ink)}
.feat h3{margin:0 0 5px;font-size:17.5px}
.feat p{margin:0;font-size:14.5px}
.feat.pu{background:var(--violet)}.feat.ye{background:var(--sun)}.feat.gr{background:var(--green)}.feat.pk{background:var(--pink)}
/* right to use */
.right{background:#fff;border:var(--line);border-radius:20px;box-shadow:var(--sh);padding:34px;display:grid;grid-template-columns:1.1fr .9fr;gap:30px;align-items:center}
.right .badge{background:var(--sun);box-shadow:2px 2px 0 var(--ink)}
.right h2{margin:16px 0 10px;font-size:clamp(24px,3vw,34px)}
.right p{margin:0;color:#3a3f4a;font-size:15px}
.checks{display:flex;flex-direction:column;gap:12px}
.ckp{display:flex;align-items:center;gap:12px;border:var(--line);border-radius:12px;padding:12px 15px;font-weight:600;font-size:14.5px;background:var(--paper)}
.ckp .tick{width:24px;height:24px;border-radius:50%;background:var(--green);border:2px solid var(--ink);color:var(--ink);display:grid;place-items:center;font-size:14px;flex:0 0 24px}
/* footer */
footer{background:var(--ink);color:#fff;padding:44px 0 50px;margin-top:64px}
.frow2{display:flex;flex-wrap:wrap;gap:26px;align-items:flex-start;justify-content:space-between}
.flinks{display:flex;gap:26px;font-weight:600;font-size:14px;flex-wrap:wrap}
.flinks a{text-decoration:none}.flinks a:hover{text-decoration:underline}
.ftag{font-size:14px;margin-top:12px;color:#c9cdd6}
.fnote{font-size:12.5px;color:#8b93a3;margin-top:26px}
@media(max-width:880px){.hgrid{gap:30px}
.steps,.feats,.right{grid-template-columns:1fr}nav a:not(.btn){display:none}}
</style></head><body>

<header><div class="wrap hrow">
  <div class="logo">
    <svg class="logomark" viewBox="0 0 48 48" fill="none" aria-hidden="true">
      <rect x="6" y="6" width="40" height="40" rx="10" fill="#111111"/>
      <rect class="lbox" x="2" y="2" width="40" height="40" rx="10" stroke="#111111" stroke-width="3"/>
      <path d="M13 10h18l-9 16z" fill="#FF4F7B" stroke="#111111" stroke-width="3" stroke-linejoin="round"/>
      <rect x="13" y="30" width="18" height="4" rx="2" fill="#111111"/>
    </svg>
    Reeldrop
  </div>
  <nav>
    <a href="#how">How it works</a><a href="#features">Features</a><a href="#faq">FAQ</a><a href="#right">Use it right</a>
    <a class="btn gh" href="https://github.com/Yuragi-z" target="_blank" rel="noopener" aria-label="GitHub">
      <svg viewBox="0 0 16 16" aria-hidden="true"><path d="M8 0C3.58 0 0 3.58 0 8c0 3.54 2.29 6.53 5.47 7.59.4.07.55-.17.55-.38 0-.19-.01-.82-.01-1.49-2.01.37-2.53-.49-2.69-.94-.09-.23-.48-.94-.82-1.13-.28-.15-.68-.52-.01-.53.63-.01 1.08.58 1.23.82.72 1.21 1.87.87 2.33.66.07-.52.28-.87.51-1.07-1.78-.2-3.64-.89-3.64-3.95 0-.87.31-1.59.82-2.15-.08-.2-.36-1.02.08-2.12 0 0 .67-.21 2.2.82.64-.18 1.32-.27 2-.27s1.36.09 2 .27c1.53-1.04 2.2-.82 2.2-.82.44 1.1.16 1.92.08 2.12.51.56.82 1.27.82 2.15 0 3.07-1.87 3.75-3.65 3.95.29.25.54.73.54 1.48 0 1.07-.01 1.93-.01 2.2 0 .21.15.46.55.38A8.01 8.01 0 0 0 16 8c0-4.42-3.58-8-8-8z"/></svg>
    </a>
    <a class="btn" href="/library">Open library</a>
  </nav>
</div></header>

<div class="hero"><div class="wrap hgrid">
  <div>
    <span class="badge">YouTube · Instagram · Pinterest</span>
    <h1>Paste a link.<br>Save the clip.</h1>
    <p class="lead">A free video downloader for YouTube, Instagram and Pinterest — pull reels, videos and audio into your own library as MP4, MP3 or JPG, in the quality you choose, with no editing tricks and no clutter.</p>
    <div class="fetchcard">
      <div class="frow">
        <input id="lurl" type="text" placeholder="Paste a video, reel or pin link…" autofocus>
        <button class="btn pink" id="lgo">Fetch</button>
      </div>
      <div class="fmeta">
        <span class="tchip y">Video MP4</span><span class="tchip">Audio MP3</span><span class="tchip">Pins JPG</span>
        <span class="tnote">Pick quality after you fetch</span>
      </div>
      <div class="msg" id="lmsg"></div>
    </div>
  </div>
</div></div>

<div class="strip"><div class="wrap">
  <span>Video MP4</span><span>Audio MP3</span><span>Up to 1080p</span><span>Pins</span><span>Reels, videos, pins</span>
</div></div>

<section class="pad" id="how"><div class="wrap">
  <h2>Three taps from link to library.</h2>
  <div class="steps">
    <div class="step"><div class="stepn y">1</div><h3>Paste</h3>
      <p>Drop in a link from YouTube, Instagram or Pinterest. We check it and show you what is there.</p></div>
    <div class="step"><div class="stepn p">2</div><h3>Pick</h3>
      <p>Choose video or audio, then the quality that suits the job. File size is shown before you commit.</p></div>
    <div class="step"><div class="stepn v">3</div><h3>Save</h3>
      <p>Your file lands in Videos, Audios or Pins, ready to drag into your timeline or reference board.</p></div>
  </div>
</div></section>

<section class="pad" id="features" style="padding-top:0"><div class="wrap">
  <h2>Made for people who collect references.</h2>
  <div class="feats">
    <div class="feat pu"><div class="ic">🎬</div><div><h3>Quality you choose</h3>
      <p>From 480p drafts to 1080p masters. Video and sound are joined into one MP4 for you.</p></div></div>
    <div class="feat ye"><div class="ic">🎵</div><div><h3>Audio on its own</h3>
      <p>Need just the sound? Save a clean MP3 for timing, mood boards or rough cuts.</p></div></div>
    <div class="feat gr"><div class="ic">📁</div><div><h3>Videos, audios, pins</h3>
      <p>Everything sorts itself into Videos, Audios or Pins the moment it finishes saving.</p></div></div>
    <div class="feat pk"><div class="ic">⇄</div><div><h3>A queue that keeps going</h3>
      <p>Line up several links. Progress, speed and what comes next stay visible the whole time.</p></div></div>
  </div>
</div></section>

<style>
.faq{display:grid;gap:14px;margin-top:26px}
.faq details{background:#fff;border:var(--line);border-radius:16px;box-shadow:var(--sh);padding:15px 20px}
.faq summary{font-weight:700;cursor:pointer;font-size:17px;list-style:none;display:flex;justify-content:space-between;align-items:center;gap:12px}
.faq summary::-webkit-details-marker{display:none}
.faq summary::after{content:'+';font-size:26px;font-weight:700;line-height:1}
.faq details[open] summary::after{content:'\2013'}
.faq p{margin:11px 0 2px;color:#3f3f46;font-size:15.5px}
</style>
<section class="pad" id="faq" style="padding-top:0"><div class="wrap">
  <h2>Questions people ask about video downloaders.</h2>
  <div class="faq">
    <details><summary>How do I download a YouTube video online?</summary>
      <p>Paste the YouTube link into Reeldrop, press Fetch, choose Video MP4 and the quality you want, then press Download. The file saves straight to your device — no sign-up and no ads.</p></details>
    <details><summary>Can I convert a video to MP3?</summary>
      <p>Yes. Pick Audio MP3 in Reeldrop and the audio is extracted and converted for you. You see the approximate file size before you start.</p></details>
    <details><summary>Does Reeldrop download Instagram reels?</summary>
      <p>Yes. Paste an Instagram reel, post or carousel link. Carousels save their video and photo slides together, and photo-only posts save as JPG.</p></details>
    <details><summary>Can I download Pinterest pins and videos?</summary>
      <p>Yes. Paste any Pinterest or pin.it link. Pinterest links open with the Pins JPG format pre-selected so still images download at full size, and video pins download as MP4.</p></details>
    <details><summary>Is this video downloader free?</summary>
      <p>Yes. Reeldrop is free to use with no ads, no watermarks and no account. You pick the format and quality yourself.</p></details>
    <details><summary>What formats and quality can I download?</summary>
      <p>Video saves as MP4 up to 1080p, audio saves as MP3 at 192kbps, and photos and pins save as JPG. You choose the quality after you fetch the link.</p></details>
  </div>
</div></section>

<section class="pad" id="right" style="padding-top:0"><div class="wrap">
  <div class="right">
    <div>
      <span class="badge">Before you save</span>
      <h2>Save what you have the right to use.</h2>
      <p>Platforms have their own rules and creators own their work. Reeldrop is a tool; how you use the clips is up to you.</p>
    </div>
    <div class="checks">
      <div class="ckp"><span class="tick">✓</span> Your own videos and reels</div>
      <div class="ckp"><span class="tick">✓</span> Clips with the creator's permission</div>
      <div class="ckp"><span class="tick">✓</span> Creative Commons and royalty-free media</div>
    </div>
  </div>
</div></section>

<footer><div class="wrap">
  <div class="frow2">
    <div>
      <div class="logo">
        <svg class="logomark" viewBox="0 0 48 48" fill="none" aria-hidden="true">
          <rect x="6" y="6" width="40" height="40" rx="10" fill="#111111"/>
          <rect class="lbox" x="2" y="2" width="40" height="40" rx="10" stroke="#111111" stroke-width="3"/>
          <path d="M13 10h18l-9 16z" fill="#FF4F7B" stroke="#111111" stroke-width="3" stroke-linejoin="round"/>
          <rect x="13" y="30" width="18" height="4" rx="2" fill="#111111"/>
        </svg>
        Reeldrop
      </div>
      <p class="ftag">Paste a link. Pick a format. Save the clip.</p>
    </div>
    <div class="flinks">
      <a href="#how">How it works</a><a href="#features">Features</a><a href="#faq">FAQ</a><a href="#right">Use it right</a><a href="/library">Library</a>
      <a class="btn gh" href="https://github.com/Yuragi-z" target="_blank" rel="noopener" aria-label="GitHub">
        <svg viewBox="0 0 16 16" aria-hidden="true"><path d="M8 0C3.58 0 0 3.58 0 8c0 3.54 2.29 6.53 5.47 7.59.4.07.55-.17.55-.38 0-.19-.01-.82-.01-1.49-2.01.37-2.53-.49-2.69-.94-.09-.23-.48-.94-.82-1.13-.28-.15-.68-.52-.01-.53.63-.01 1.08.58 1.23.82.72 1.21 1.87.87 2.33.66.07-.52.28-.87.51-1.07-1.78-.2-3.64-.89-3.64-3.95 0-.87.31-1.59.82-2.15-.08-.2-.36-1.02.08-2.12 0 0 .67-.21 2.2.82.64-.18 1.32-.27 2-.27s1.36.09 2 .27c1.53-1.04 2.2-.82 2.2-.82.44 1.1.16 1.92.08 2.12.51.56.82 1.27.82 2.15 0 3.07-1.87 3.75-3.65 3.95.29.25.54.73.54 1.48 0 1.07-.01 1.93-.01 2.2 0 .21.15.46.55.38A8.01 8.01 0 0 0 16 8c0-4.42-3.58-8-8-8z"/></svg>
      </a>
    </div>
  </div>
  <p class="fnote">Not affiliated with YouTube, Instagram or Pinterest.</p>
</div></footer>

<script>
const $=i=>document.getElementById(i);
async function post(u,b){const c=new AbortController();const t=setTimeout(()=>c.abort(),45000);
try{const r=await fetch(u,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(b),signal:c.signal});
const j=await r.json();if(!r.ok)throw new Error(j.error||'Something went wrong');return j}
catch(e){if(e.name==='AbortError')throw new Error('This is taking too long — the site may be blocking us. Try again in a minute, or add cookies in Settings.');throw e}
finally{clearTimeout(t)}}
async function doFetch(){const url=$('lurl').value.trim();const m=$('lmsg');m.className='msg';m.textContent='Fetching…';$('lgo').disabled=true;
try{const info=await post('/api/info',{url});
sessionStorage.setItem('rs_pending',JSON.stringify({url,info}));location.href='/library';return}
catch(e){m.className='msg err';m.textContent=e.message}$('lgo').disabled=false}
$('lgo').onclick=doFetch;
$('lurl').addEventListener('keydown',e=>{if(e.key==='Enter')doFetch()});
</script></body></html>"""


PAGE_APP = r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<link rel="icon" href="data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 48 48'%3E%3Crect width='48' height='48' rx='11' fill='%23FFD21F'/%3E%3Cpath d='M13 11h22l-11 19z' fill='%23FF4F7B' stroke='%23111111' stroke-width='3' stroke-linejoin='round'/%3E%3Crect x='13' y='35' width='22' height='4' rx='2' fill='%23111111'/%3E%3C/svg%3E">
<title>Reeldrop — Paste a Link, Save the Clip (Video Downloader App)</title>
<meta name="description" content="The Reeldrop downloader app for phones. Paste a YouTube, Instagram or Pinterest link, pick MP4 video, MP3 audio or JPG pins, and save the file straight to your phone.">
<meta name="robots" content="noindex, follow">
<meta name="theme-color" content="#FFD21F">
<link rel="canonical" href="{{BASE}}/">
<link rel="preconnect" href="https://fonts.googleapis.com"><link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Space+Grotesk:wght@400;500;700&display=swap" rel="stylesheet">
<style>
:root{--paper:#FFFDF8;--ink:#111111;--sun:#FFD21F;--pink:#FF4F7B;--violet:#9B87FF;--green:#3CC73C;
--line:3px solid var(--ink);--sh:4px 4px 0 var(--ink);
--cream:var(--paper);--yellow:var(--sun);--purple:var(--violet)}
*{box-sizing:border-box}
body{margin:0;background:var(--paper);color:var(--ink);font:16px/1.5 "Space Grotesk",system-ui,sans-serif;
padding-bottom:86px;min-height:100vh}
h1,h2,h3{letter-spacing:-.02em;font-weight:700}
button,input,select{font-family:inherit}
a{color:inherit}
.wrap{max-width:560px;margin:0 auto;padding:0 18px}
.screen{display:none}.screen.active{display:block}
/* icons */
.ic{width:20px;height:20px;display:block}
/* header / logo */
.top{display:flex;align-items:center;gap:12px;padding:20px 0 4px;position:relative}
.logomark{width:44px;height:44px;background:var(--sun);border:var(--line);border-radius:12px;box-shadow:3px 3px 0 var(--ink);
display:grid;place-items:center;flex:0 0 44px;overflow:hidden}
.logomark svg{width:100%;height:100%;display:block}
.brand{font-weight:700;font-size:20px}
.tbtns{margin-left:auto;display:flex;gap:10px;position:relative;z-index:2}
.ibtn{width:44px;height:44px;background:#fff;border:var(--line);border-radius:12px;box-shadow:3px 3px 0 var(--ink);
display:grid;place-items:center;cursor:pointer;color:var(--ink)}
.ibtn:active{transform:translate(2px,2px);box-shadow:1px 1px 0 var(--ink)}
.blob{position:absolute;top:-64px;right:-70px;width:230px;height:230px;border-radius:50%;background:var(--pink);z-index:1}
h1.big{font-size:clamp(38px,11vw,52px);line-height:1.02;margin:26px 0 10px}
.sub{color:#4a505c;font-size:15.5px;margin:0 0 22px}
/* input row */
.irow{display:flex;gap:10px}
.irow .field{flex:1;display:flex;align-items:center;gap:10px;background:#fff;border:var(--line);border-radius:14px;
box-shadow:var(--sh);padding:0 14px;min-width:0}
.irow .field .ic{flex:0 0 18px;width:18px;height:18px;opacity:.75}
.irow input{flex:1;min-width:0;border:0;background:transparent;padding:15px 0;font-size:15.5px;outline:none}
.gobtn{width:58px;height:58px;background:var(--sun);border:var(--line);border-radius:14px;box-shadow:var(--sh);
display:grid;place-items:center;cursor:pointer;flex:0 0 58px;color:var(--ink)}
.gobtn:active{transform:translate(2px,2px);box-shadow:1px 1px 0 var(--ink)}
.gobtn:disabled{opacity:.5}
.msg{margin-top:12px;font-size:14.5px;font-weight:500;min-height:18px;color:#4a505c}
.msg.err{color:#E02454}
/* platform chips */
.pchips{display:flex;gap:9px;margin-top:14px;flex-wrap:wrap}
.pchip{display:inline-flex;align-items:center;gap:7px;background:#fff;border:var(--line);border-radius:999px;
padding:7px 14px;font-weight:700;font-size:13px;box-shadow:2px 2px 0 var(--ink)}
.pchip.on{background:var(--sun)}
.dot{width:11px;height:11px;border-radius:50%;border:2px solid var(--ink)}
.dot.yt{background:var(--pink)}.dot.ig{background:var(--violet)}.dot.pi{background:var(--green)}
/* section head */
.shead{display:flex;align-items:baseline;justify-content:space-between;margin:32px 0 6px}
.shead h2{font-size:22px;margin:0}
.shead a{font-size:14px;font-weight:700;text-decoration:underline}
/* browse by type rows */
.trow{position:relative;display:flex;align-items:center;gap:13px;width:100%;background:#fff;border:var(--line);
border-radius:14px;box-shadow:var(--sh);padding:14px 16px;margin-top:24px;cursor:pointer;text-align:left;color:inherit}
.trow:active{transform:translate(2px,2px);box-shadow:1px 1px 0 var(--ink)}
.ttab{position:absolute;top:-13px;left:16px;width:56px;height:14px;border:var(--line);border-bottom:0;border-radius:9px 9px 0 0}
.tic{width:42px;height:42px;border:var(--line);border-radius:11px;display:grid;place-items:center;box-shadow:2px 2px 0 var(--ink);flex:0 0 42px}
.tic .ic{width:22px;height:22px}
.tmain{display:flex;flex-direction:column;min-width:0}
.tname{font-weight:700;font-size:16.5px}
.tsub{font-size:13px;color:#565b66}
.tchev{width:20px;height:20px;margin-left:auto;flex:0 0 20px}
/* bottom nav */
#bnav{position:fixed;left:0;right:0;bottom:0;background:var(--paper);border-top:var(--line);z-index:30;
display:flex;justify-content:center;gap:8px;padding:8px 10px 10px}
.nbtn{flex:1;max-width:130px;background:transparent;border:0;border-radius:12px;padding:7px 4px 5px;cursor:pointer;
display:flex;flex-direction:column;align-items:center;gap:3px;font-size:11.5px;font-weight:700;color:var(--ink)}
.nbtn .ni{width:34px;height:26px;display:grid;place-items:center;border-radius:999px}
.nbtn .ni .ic{width:19px;height:19px}
.nbtn.on .ni{background:var(--sun);border:2.5px solid var(--ink);box-shadow:2px 2px 0 var(--ink)}
/* generic card */
.card{background:#fff;border:var(--line);border-radius:16px;box-shadow:var(--sh)}
/* ready screen */
.backrow{display:flex;align-items:center;gap:14px;padding:20px 0 6px}
.backrow h1{font-size:26px;margin:0}
.preview{position:relative;background:var(--violet);border:var(--line);border-radius:16px;box-shadow:var(--sh);
height:210px;overflow:hidden;margin-top:14px}
.preview img{position:absolute;inset:0;width:100%;height:100%;object-fit:cover}
.preview .pc{position:absolute;left:-60px;bottom:-80px;width:220px;height:220px;border-radius:50%;background:var(--pink)}
.preview .ys{position:absolute;right:26px;top:26px;width:100px;height:100px;border:var(--line);border-radius:20px;
background:var(--sun);transform:rotate(8deg)}
.preview .play{position:absolute;left:50%;top:50%;transform:translate(-50%,-50%);width:58px;height:58px;border-radius:50%;
background:#fff;border:var(--line);display:grid;place-items:center}
.pbadge{position:absolute;left:14px;top:14px;background:#fff;border:var(--line);border-radius:999px;padding:5px 13px;
font-weight:700;font-size:12.5px;box-shadow:2px 2px 0 var(--ink);z-index:2}
.pdur{position:absolute;right:14px;bottom:14px;background:var(--ink);color:#fff;font-size:12.5px;font-weight:700;
padding:4px 10px;border-radius:8px;z-index:2}
.ptitle{font-weight:700;font-size:19px;margin:18px 0 3px}
.pmeta{color:#4a505c;font-size:14px;margin:0 0 4px}
.lbl{font-weight:700;font-size:14px;margin:22px 0 9px}
/* segmented */
.seg{display:flex;border:var(--line);border-radius:14px;overflow:hidden;box-shadow:var(--sh);background:#fff}
.seg button{flex:1;background:#fff;border:0;padding:14px 8px;font-weight:700;font-size:15px;cursor:pointer;display:flex;
align-items:center;justify-content:center;gap:8px;color:var(--ink)}
.seg button+button{border-left:var(--line)}
.seg button.on{background:var(--sun)}
.seg .ic{width:19px;height:19px}
/* quality chips */
.qchips{display:flex;gap:9px;flex-wrap:wrap}
.qchip{background:#fff;border:var(--line);border-radius:999px;padding:9px 18px;font-weight:700;font-size:14px;
cursor:pointer;box-shadow:2px 2px 0 var(--ink);color:var(--ink)}
.qchip.on{background:var(--sun);box-shadow:3px 3px 0 var(--ink)}
.qchip:active{transform:translate(1px,1px)}
/* select */
.selwrap{position:relative}
.selwrap .selic{position:absolute;left:12px;top:50%;transform:translateY(-50%);width:30px;height:30px;background:var(--violet);
border:2.5px solid var(--ink);border-radius:8px;display:grid;place-items:center;pointer-events:none;color:var(--ink)}
.selwrap .selic .ic{width:16px;height:16px}
.selwrap select{width:100%;appearance:none;border:var(--line);border-radius:14px;background:#fff;padding:14px 44px 14px 52px;
font-weight:700;font-size:15px;box-shadow:var(--sh);cursor:pointer;color:var(--ink)}
.selwrap .chev{position:absolute;right:16px;top:50%;transform:translateY(-50%);pointer-events:none}
/* big buttons */
.bigbtn{width:100%;display:flex;align-items:center;justify-content:center;gap:10px;border:var(--line);border-radius:14px;
padding:17px;font-weight:700;font-size:16.5px;cursor:pointer;box-shadow:var(--sh);text-decoration:none;margin-top:24px;
background:#fff;color:var(--ink)}
.bigbtn:active{transform:translate(2px,2px);box-shadow:1px 1px 0 var(--ink)}
.bigbtn.pink{background:var(--pink);color:#fff}
.bigbtn.dark{background:var(--ink);color:#fff}
.bigbtn:disabled{opacity:.55;cursor:default}
.note{font-size:12.5px;color:#6a707c;text-align:center;margin:14px 0 30px}
.rmsg{margin-top:12px;font-size:14.5px;font-weight:600;color:#E0245E;min-height:6px}
/* saving screen */
#s-saving{background:var(--sun);min-height:calc(100vh - 10px);margin:-10px -18px 0;padding:16px 18px 40px}
.svhead{display:flex;align-items:center;gap:14px;margin-bottom:16px}
.svhead h1{font-size:25px;margin:0}
.svcard{padding:16px}
.svtop{display:flex;gap:13px;align-items:center}
.svthumb{width:56px;height:56px;border:var(--line);border-radius:12px;flex:0 0 56px;overflow:hidden;display:grid;
place-items:center;background:var(--violet);color:var(--ink);position:relative}
.svthumb img{position:absolute;inset:0;width:100%;height:100%;object-fit:cover}
.svtitle{font-weight:700;font-size:15.5px;line-height:1.3}
.svmeta{font-size:13px;color:#4a505c;margin-top:2px}
.pct{font-weight:700;font-size:64px;line-height:1;margin:18px 0 12px}
.pct span{font-size:26px}
.pbar{height:26px;border:var(--line);border-radius:999px;background:#fff;overflow:hidden}
.pbar div{height:100%;width:0;background:var(--green);transition:width .3s}
.prow{display:flex;justify-content:space-between;font-size:13.5px;font-weight:700;margin-top:9px}
.plabel{font-weight:700;font-size:17px;margin:24px 0 10px}
.ckcard{padding:4px 16px}
.ck{display:flex;align-items:center;gap:12px;padding:13px 0;font-weight:700;font-size:14.5px}
.ck+.ck{border-top:2px solid var(--ink)}
.cki{width:26px;height:26px;border-radius:50%;flex:0 0 26px;display:grid;place-items:center;font-size:13px;
border:2.5px dashed var(--ink);background:#fff}
.ck .cks{margin-left:auto;font-weight:500;font-size:13px;color:#4a505c}
.ck.st-done .cki{background:var(--green);border:2.5px solid var(--ink);color:var(--ink)}
.ck.st-now .cki{background:#fff;border:2.5px solid var(--ink);position:relative}
.ck.st-now .cki:after{content:'';width:8px;height:8px;background:var(--ink);border-radius:50%}
.ck.st-done .cks{color:#15803d}
.upnext{display:flex;gap:12px;align-items:center;padding:13px 15px;margin-top:4px}
.unthumb{width:40px;height:40px;border:var(--line);border-radius:10px;background:var(--green);flex:0 0 40px;display:grid;place-items:center}
.untitle{font-weight:700;font-size:14.5px}
.unmeta{font-size:12.5px;color:#4a505c}
.errcard{padding:14px 16px;margin-top:14px;border-color:#E0245E;color:#E0245E;font-weight:700;font-size:14.5px;
box-shadow:4px 4px 0 #E0245E;display:none}
/* library */
.libhead{display:flex;align-items:center;justify-content:space-between;padding:22px 0 4px}
.libhead h1{font-size:34px;margin:0}
.searchrow{display:none;margin-top:14px}
.searchrow.on{display:block}
.searchrow input{width:100%;border:var(--line);border-radius:14px;padding:13px 15px;font-size:15px;background:#fff;
box-shadow:var(--sh);outline:none}
.fchips{display:flex;gap:8px;margin:16px 0 6px;flex-wrap:wrap}
.fchip{background:#fff;border:var(--line);border-radius:999px;padding:8px 16px;font-weight:700;font-size:13.5px;
cursor:pointer;box-shadow:2px 2px 0 var(--ink);color:var(--ink)}
.fchip.on{background:var(--ink);color:#fff}
.sortsel{margin-left:auto;background:#fff;border:var(--line);border-radius:999px;padding:8px 14px;font:700 13.5px "Space Grotesk",sans-serif;
  color:var(--ink);cursor:pointer;box-shadow:2px 2px 0 var(--ink)}
.litem{display:flex;gap:13px;align-items:center;padding:13px 14px;margin-top:14px;position:relative;text-decoration:none}
.lthumb{width:54px;height:54px;border:var(--line);border-radius:11px;flex:0 0 54px;display:grid;place-items:center;
color:#fff;position:relative;overflow:hidden}
.lthumb img{position:absolute;inset:0;width:100%;height:100%;object-fit:cover}
.lmain{min-width:0;flex:1}
.lname{font-weight:700;font-size:14.5px;line-height:1.3;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden}
.lmeta{font-size:12.5px;color:#4a505c;margin-top:3px}
.justsaved{display:inline-block;background:var(--pink);color:#fff;font-size:10px;font-weight:700;padding:2px 7px;
border-radius:6px;margin-top:5px;letter-spacing:.03em}
.lmore{flex:0 0 auto;font-size:20px;padding:4px 6px;cursor:pointer;background:transparent;border:0;color:inherit}
.storage{margin-top:22px;background:var(--sun);padding:15px 17px}
.srow{display:flex;justify-content:space-between;font-weight:700;font-size:14.5px}
.sbar{height:16px;background:#fff;border:2.5px solid var(--ink);border-radius:999px;overflow:hidden;margin-top:9px}
.sbar div{height:100%;background:var(--ink);width:0}
.empty{background:#fff;border:var(--line);border-radius:16px;box-shadow:var(--sh);padding:34px 20px;text-align:center;
margin-top:18px;color:#4a505c;font-weight:500}
/* queue */
.qcard{padding:15px 16px;margin-top:14px}
.qtop{display:flex;align-items:center;gap:10px}
.qname{font-weight:700;font-size:15px;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.qstat{margin-left:auto;font-size:12px;font-weight:700;border:2.5px solid var(--ink);border-radius:999px;padding:3px 10px;
background:var(--sun);flex:0 0 auto;color:var(--ink)}
.qstat.done{background:var(--green);color:var(--ink)}
.qstat.err{background:#E0245E;color:#fff}
.qstat.wait{background:#fff}
.qmeta{font-size:12.5px;color:#4a505c;margin:4px 0 0}
.qbar{height:14px;border:2.5px solid var(--ink);border-radius:999px;background:#fff;overflow:hidden;margin-top:10px}
.qbar div{height:100%;background:var(--green);width:0;transition:width .3s}
.qpct{font-size:12.5px;font-weight:700;margin-top:6px;text-align:right}
.qerr{color:#E0245E;font-size:13px;font-weight:700;margin-top:8px}
.qsave{display:inline-block;margin-top:10px;background:var(--green);color:var(--ink);border:2.5px solid var(--ink);
border-radius:10px;padding:8px 14px;font-weight:700;font-size:13.5px;text-decoration:none;box-shadow:2px 2px 0 var(--ink)}
/* settings */
.setcard{padding:18px;margin-top:16px}
.setcard h3{margin:0 0 8px;font-size:16.5px}
.setcard p{margin:4px 0;font-size:14px;color:#3a3f4a;word-break:break-all}
.tag{display:inline-block;font-size:12px;font-weight:700;border:2.5px solid var(--ink);border-radius:999px;padding:3px 11px;
background:var(--green);color:var(--ink)}
.tag.off{background:var(--pink);color:#fff}
@media(max-width:420px){.trow{padding:13px 14px}}
</style></head><body>

<svg style="display:none" aria-hidden="true">
<symbol id="i-clock" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/></symbol>
<symbol id="i-sliders" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><path d="M4 7h9M17 7h3M4 17h3M11 17h9"/><circle cx="15" cy="7" r="2"/><circle cx="9" cy="17" r="2"/></symbol>
<symbol id="i-link" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round"><path d="M10 13a5 5 0 0 0 7.5.5l3-3a5 5 0 0 0-7-7l-1.7 1.7"/><path d="M14 11a5 5 0 0 0-7.5-.5l-3 3a5 5 0 0 0 7 7l1.7-1.7"/></symbol>
<symbol id="i-arrow" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.6" stroke-linecap="round" stroke-linejoin="round"><path d="M5 12h14m0 0l-6-6m6 6l-6 6"/></symbol>
<symbol id="i-back" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.6" stroke-linecap="round" stroke-linejoin="round"><path d="M19 12H5m0 0l6-6m-6 6l6 6"/></symbol>
<symbol id="i-chev-r" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.6" stroke-linecap="round" stroke-linejoin="round"><path d="M9 6l6 6-6 6"/></symbol>
<symbol id="i-chev-d" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.6" stroke-linecap="round" stroke-linejoin="round"><path d="M6 9l6 6 6-6"/></symbol>
<symbol id="i-vid" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="6" width="13" height="12" rx="2.5"/><path d="M16 10.5l5-3v9l-5-3"/></symbol>
<symbol id="i-mus" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><path d="M9 18V6l10-2.5V16"/><circle cx="6.5" cy="18" r="2.5"/><circle cx="16.5" cy="16" r="2.5"/></symbol>
<symbol id="i-img" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="5" width="18" height="14" rx="2.5"/><circle cx="9" cy="10" r="1.6"/><path d="M5 17l5-4.5 3.5 3.5 2.5-2.5L20 17"/></symbol>
<symbol id="i-play" viewBox="0 0 24 24" fill="currentColor"><path d="M8 5.5v13l11-6.5z"/></symbol>
<symbol id="i-search" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round"><circle cx="11" cy="11" r="7"/><path d="M20 20l-4-4"/></symbol>
<symbol id="i-home" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><path d="M4 11l8-7 8 7v8a1.5 1.5 0 0 1-1.5 1.5H14V15h-4v4.5H5.5A1.5 1.5 0 0 1 4 19z"/></symbol>
<symbol id="i-folder" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><path d="M3 7a2 2 0 0 1 2-2h4l2 2.5h8a2 2 0 0 1 2 2V17a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z"/></symbol>
<symbol id="i-tray" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 4v10m0 0l-4-4m4 4l4-4M4 18h16"/></symbol>
<symbol id="i-dl" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="3" stroke-linecap="round" stroke-linejoin="round"><path d="M12 3v12m0 0l-5-5m5 5l5-5M4 21h16"/></symbol>
<symbol id="i-music-note" viewBox="0 0 24 24" fill="currentColor"><path d="M9 18V6l10-2.5V16"/><circle cx="6.5" cy="18" r="2.5"/><circle cx="16.5" cy="16" r="2.5"/></symbol>
</svg>

<!-- ================= HOME ================= -->
<section class="screen active" id="s-home"><div class="wrap">
  <div class="top">
    <div class="blob"></div>
    <a class="logo" href="/" title="Home" style="display:flex;align-items:center;gap:9px;text-decoration:none;color:inherit"><span class="logomark"><svg viewBox="0 0 48 48" fill="none"><rect width="48" height="48" rx="11" fill="#FFD21F"/><path d="M13 11h22l-11 19z" fill="#FF4F7B" stroke="#111111" stroke-width="3" stroke-linejoin="round"/><rect x="13" y="35" width="22" height="4" rx="2" fill="#111111"/></svg></span>
    <span class="brand">Reeldrop</span></a>
    <div class="tbtns">
      <a class="ibtn" title="GitHub" aria-label="GitHub" href="https://github.com/Yuragi-z" target="_blank" rel="noopener"><svg viewBox="0 0 16 16" style="width:21px;height:21px;fill:currentColor"><path d="M8 0C3.58 0 0 3.58 0 8c0 3.54 2.29 6.53 5.47 7.59.4.07.55-.17.55-.38 0-.19-.01-.82-.01-1.49-2.01.37-2.53-.49-2.69-.94-.09-.23-.48-.94-.82-1.13-.28-.15-.68-.52-.01-.53.63-.01 1.08.58 1.23.82.72 1.21 1.87.87 2.33.66.07-.52.28-.87.51-1.07-1.78-.2-3.64-.89-3.64-3.95 0-.87.31-1.59.82-2.15-.08-.2-.36-1.02.08-2.12 0 0 .67-.21 2.2.82.64-.18 1.32-.27 2-.27s1.36.09 2 .27c1.53-1.04 2.2-.82 2.2-.82.44 1.1.16 1.92.08 2.12.51.56.82 1.27.82 2.15 0 3.07-1.87 3.75-3.65 3.95.29.25.54.73.54 1.48 0 1.07-.01 1.93-.01 2.2 0 .21.15.46.55.38A8.01 8.01 0 0 0 16 8c0-4.42-3.58-8-8-8z"/></svg></a>
      <button class="ibtn" title="Queue" onclick="show('queue')"><svg class="ic"><use href="#i-clock"/></svg></button>
      <button class="ibtn" title="Settings" onclick="show('settings')"><svg class="ic"><use href="#i-sliders"/></svg></button>
    </div>
  </div>
  <h1 class="big">Paste it.<br>Save it.</h1>
  <p class="sub">Reels, videos and pins from YouTube, Instagram and Pinterest, in the quality you pick.</p>
  <div class="irow">
    <div class="field">
      <svg class="ic"><use href="#i-link"/></svg>
      <input id="url" type="text" placeholder="Paste a link to save" autofocus>
    </div>
    <button class="gobtn" id="go" title="Fetch"><svg class="ic" style="width:24px;height:24px"><use href="#i-arrow"/></svg></button>
  </div>
  <div class="msg" id="msg"></div>
  <div class="pchips">
    <span class="pchip" id="pc-youtube"><span class="dot yt"></span>YouTube</span>
    <span class="pchip" id="pc-instagram"><span class="dot ig"></span>Instagram</span>
    <span class="pchip" id="pc-pinterest"><span class="dot pi"></span>Pinterest</span>
  </div>
  <div class="shead"><h2>Browse by type</h2><a href="#library" onclick="show('library');return false">See all</a></div>
  <div id="types"></div>
</div></section>

<!-- ================= READY ================= -->
<section class="screen" id="s-ready"><div class="wrap">
  <div class="backrow">
    <button class="ibtn" onclick="show('home')"><svg class="ic"><use href="#i-back"/></svg></button>
    <h1>Ready to save</h1>
  </div>
  <div class="preview" id="prev">
    <span class="pbadge" id="pbadge">Video</span>
    <div class="pc" id="shape1"></div><div class="ys" id="shape2"></div>
    <div class="play" id="shape3"><svg class="ic" style="width:24px;height:24px"><use href="#i-play"/></svg></div>
    <span class="pdur" id="pdur">0:00</span>
    <img id="pthumb" style="display:none" alt="">
  </div>
  <div class="ptitle" id="ptitle">…</div>
  <p class="pmeta" id="pmeta"></p>

  <div class="lbl">Format</div>
  <div class="seg">
    <button id="mv" class="on"><svg class="ic"><use href="#i-vid"/></svg> Video MP4</button>
    <button id="ma"><svg class="ic"><use href="#i-mus"/></svg> Audio MP3</button>
    <button id="mi"><svg class="ic"><use href="#i-img"/></svg> Pins JPG</button>
  </div>

  <div id="qblock">
    <div class="lbl">Quality</div>
    <div class="qchips" id="qchips"></div>
  </div>

  <div class="lbl">Save to</div>
  <div class="selwrap">
    <span class="selic"><svg class="ic"><use href="#i-folder"/></svg></span>
    <select id="coll"></select>
    <span class="chev"><svg class="ic"><use href="#i-chev-d"/></svg></span>
  </div>

  <button class="bigbtn pink" id="dl"><svg class="ic" style="width:17px;height:17px"><use href="#i-dl"/></svg> Download</button>
  <div class="rmsg" id="rmsg"></div>
  <p class="note">Only save clips you own, have permission to use, or that are licensed for reuse.</p>
</div></section>

<!-- ================= SAVING ================= -->
<section class="screen" id="s-saving"><div class="wrap">
  <div class="svhead">
    <button class="ibtn" id="svclose">✕</button>
    <h1>Saving your clip</h1>
  </div>
  <div class="card svcard">
    <div class="svtop">
      <div class="svthumb" id="svthumb"><svg class="ic"><use href="#i-play"/></svg></div>
      <div style="min-width:0">
        <div class="svtitle" id="svtitle">…</div>
        <div class="svmeta" id="svmeta"></div>
      </div>
    </div>
    <div class="pct"><span id="pct">0</span><span>%</span></div>
    <div class="pbar"><div id="fill"></div></div>
    <div class="prow"><span id="bytes">0 MB of —</span><span id="eta"></span></div>
  </div>

  <div class="plabel">Progress</div>
  <div class="card ckcard">
    <div class="ck st-done" id="ck1"><span class="cki">✓</span><span class="ckl">Link checked</span><span class="cks">Done</span></div>
    <div class="ck st-next" id="ck2"><span class="cki"></span><span class="ckl" id="ck2l">Downloading video</span><span class="cks" id="ck2s">Next</span></div>
    <div class="ck st-next" id="ck3"><span class="cki"></span><span class="ckl" id="ck3l">Joining video and audio</span><span class="cks" id="ck3s">Next</span></div>
    <div class="ck st-last" id="ck4"><span class="cki"></span><span class="ckl" id="ck4l">Saved to Unsorted</span><span class="cks" id="ck4s">Last</span></div>
  </div>

  <div id="upnextbox" style="display:none">
    <div class="plabel">Up next</div>
    <div class="card upnext">
      <div class="unthumb" id="unthumb"><svg class="ic"><use href="#i-play"/></svg></div>
      <div style="min-width:0"><div class="untitle" id="untitle"></div><div class="unmeta" id="unmeta"></div></div>
    </div>
  </div>

  <div class="card errcard" id="errcard"></div>

  <a class="bigbtn dark" id="savebtn" style="display:none" href="#">⬇ Save file</a>
  <button class="bigbtn" id="keepbtn">Keep going in the background →</button>
</div></section>

<!-- ================= LIBRARY ================= -->
<section class="screen" id="s-library"><div class="wrap">
  <div class="libhead">
    <h1>Library</h1>
    <button class="ibtn" id="searchbtn" title="Search"><svg class="ic"><use href="#i-search"/></svg></button>
  </div>
  <div class="searchrow" id="searchrow"><input id="q" type="text" placeholder="Search your library…"></div>
  <div class="fchips" id="fchips">
    <button class="fchip on" data-f="all">All <span id="cAll">0</span></button>
    <button class="fchip" data-f="video">Videos</button>
    <button class="fchip" data-f="audio">Audios</button>
    <button class="fchip" data-f="frames">Pins</button>
    <select id="sortsel" class="sortsel" title="Sort library">
      <option value="new">Newest first</option>
      <option value="old">Oldest first</option>
      <option value="az">Name A–Z</option>
      <option value="za">Name Z–A</option>
      <option value="big">Biggest first</option>
      <option value="small">Smallest first</option>
    </select>
  </div>
  <div id="liblist"></div>
  <div class="card storage" id="storagebox" style="display:none">
    <div class="srow"><span>On this phone</span><span id="ssize">0 MB</span></div>
    <div class="sbar"><div id="sfill"></div></div>
  </div>
</div></section>

<!-- ================= QUEUE ================= -->
<section class="screen" id="s-queue"><div class="wrap">
  <div class="libhead"><h1>Queue</h1></div>
  <div id="qlist"></div>
</div></section>

<!-- ================= SETTINGS ================= -->
<section class="screen" id="s-settings"><div class="wrap">
  <div class="libhead"><h1>Settings</h1></div>
  <div class="card setcard">
    <h3>About</h3>
    <p>Reeldrop — local downloader for YouTube, Instagram and Pinterest.</p>
    <p>yt-dlp <b id="setYtdlp">…</b> · ffmpeg <span class="tag" id="setFfmpeg">…</span></p>
  </div>
  <div class="card setcard">
    <h3>Instagram cookies</h3>
    <p>Many private or login-walled reels need your browser cookies. Export a
      <b>cookies.txt</b> file next to app.py (<b>COOKIES_FILE=cookies.txt</b>), or paste its
      contents into a <b>COOKIES_TXT</b> environment variable on your host (e.g. Render → Environment).</p>
    <p>Status: <span class="tag" id="setCookies">…</span></p>
  </div>
  <div class="card setcard">
    <h3>Storage</h3>
    <p id="setDir">…</p>
    <p>Used: <b id="setSize">…</b></p>
  </div>
  <div class="card setcard">
    <h3>Use it right</h3>
    <p>Only save clips you own, have permission to use, or that are licensed for reuse.
      Platforms have their own rules and creators own their work.</p>
    <p style="color:#6a707c">Not affiliated with YouTube, Instagram or Pinterest.</p>
  </div>
</div></section>

<!-- ================= BOTTOM NAV ================= -->
<nav id="bnav">
  <button class="nbtn on" data-s="home"><span class="ni"><svg class="ic"><use href="#i-home"/></svg></span>Home</button>
  <button class="nbtn" data-s="library"><span class="ni"><svg class="ic"><use href="#i-folder"/></svg></span>Library</button>
  <button class="nbtn" data-s="queue"><span class="ni"><svg class="ic"><use href="#i-tray"/></svg></span>Queue</button>
  <button class="nbtn" data-s="settings"><span class="ni"><svg class="ic"><use href="#i-sliders"/></svg></span>Settings</button>
</nav>

<script>
const $=i=>document.getElementById(i);
const $$=i=>document.querySelectorAll(i);
let INFO=null,CUR_URL='',MODE='video',SEL_H='',COLL='Unsorted',JOB=null,POLL=null,QIV=null;
const PLATFORM={youtube:'YouTube video',instagram:'Instagram Reel',pinterest:'Pinterest pin'};
const PCOLOR={youtube:'var(--pink)',instagram:'var(--violet)',pinterest:'var(--green)'};
const IMG_EXTS=['png','jpg','jpeg','webp','gif'];
const fmtT=s=>(s==null?'':`${Math.floor(s/60)}:${String(Math.floor(s%60)).padStart(2,'0')}`);
const fmtMB=b=>b>=1073741824?(b/1073741824).toFixed(1)+' GB':b>=1048576?(b/1048576).toFixed(b<10485760?1:0)+' MB':Math.max(1,Math.round(b/1024))+' KB';
async function post(u,b){const c=new AbortController();const t=setTimeout(()=>c.abort(),45000);
try{const r=await fetch(u,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(b),signal:c.signal});
const j=await r.json();if(!r.ok)throw new Error(j.error||'Something went wrong');return j}
catch(e){if(e.name==='AbortError')throw new Error('This is taking too long — the site may be blocking us. Try again in a minute, or add cookies in Settings.');throw e}
finally{clearTimeout(t)}}
function show(id){
  $$('.screen').forEach(s=>s.classList.toggle('active',s.id==='s-'+id));
  const navHidden=(id==='ready'||id==='saving');
  $('bnav').style.display=navHidden?'none':'';
  $$('#bnav .nbtn').forEach(b=>b.classList.toggle('on',b.dataset.s===id));
  clearInterval(QIV);QIV=null;
  if(id==='home')loadTypes();
  if(id==='library')loadLib();
  if(id==='queue'){loadQueue();QIV=setInterval(loadQueue,1500)}
  if(id==='settings')loadSettings();
  window.scrollTo(0,0);
}
$$('#bnav .nbtn').forEach(b=>b.onclick=()=>show(b.dataset.s));

/* ---------------- home ---------------- */
function detect(){const u=$('url').value.trim().toLowerCase();
  ['youtube','instagram','pinterest'].forEach(p=>{
    $('pc-'+p).classList.toggle('on',u.includes(p)||(p==='youtube'&&u.includes('youtu.be'))||(p==='pinterest'&&u.includes('pin.it')))})}
$('url').addEventListener('input',detect);
async function loadTypes(){
  try{const d=await(await fetch('/api/library')).json();
  const it=d.items||[];
  const vc=it.filter(x=>x.mode==='video').length;
  const ac=it.filter(x=>x.mode==='audio').length;
  const fc=it.filter(x=>IMG_EXTS.includes((x.ext||'').toLowerCase())).length;
  const rows=[
    ['video','Videos',vc,'var(--violet)','i-vid'],
    ['audio','Audios',ac,'var(--sun)','i-mus'],
    ['frames','Pins',fc,'var(--green)','i-img']];
  $('types').innerHTML=rows.map(([f,name,n,col,icon])=>`
    <button class="trow" onclick="openType('${f}')">
      <span class="ttab" style="background:${col}"></span>
      <span class="tic" style="background:${col}"><svg class="ic"><use href="#${icon}"/></svg></span>
      <span class="tmain"><span class="tname">${name}</span><span class="tsub">${n} file${n===1?'':'s'}</span></span>
      <svg class="tchev"><use href="#i-chev-r"/></svg>
    </button>`).join('')}
  catch(e){}}
function openType(f){FILT=f;window._collFilter=null;
  $$('#fchips .fchip').forEach(x=>x.classList.toggle('on',x.dataset.f===f));
  show('library')}
async function doFetch(){
  const url=$('url').value.trim();const m=$('msg');m.className='msg';m.textContent='Fetching…';$('go').disabled=true;
  try{const info=await post('/api/info',{url});
    INFO=info;CUR_URL=url;MODE=((INFO.platform||'')==='pinterest'&&(INFO.modes||[]).includes('image'))?'image':((INFO.modes||['video']).includes('video')?'video':'image');SEL_H='';$('rmsg').textContent='';
    m.textContent='';renderReady();show('ready')}
  catch(e){m.className='msg err';m.textContent=e.message}
  $('go').disabled=false}
$('go').onclick=doFetch;
$('url').addEventListener('keydown',e=>{if(e.key==='Enter')doFetch()});

/* ---------------- ready ---------------- */
function renderReady(){
  const p=INFO.platform||'';
  $('pbadge').textContent=PLATFORM[p]||'Video';
  $('ptitle').textContent=INFO.title||'Untitled';
  const bits=[];
  if(INFO.uploader)bits.push('@'+INFO.uploader);
  if(INFO.width&&INFO.height)bits.push(INFO.width+' x '+INFO.height);
  if(INFO.fps)bits.push(Math.round(INFO.fps)+' fps');
  if(!INFO.width&&INFO.duration)bits.push(fmtT(INFO.duration));
  if(INFO.image_count)bits.push(INFO.image_count+(INFO.image_count===1?' photo':' photos'));
  $('pmeta').textContent=bits.join(' · ');
  $('pdur').textContent=fmtT(INFO.duration);
  const img=$('pthumb');
  if(INFO.thumbnail){img.src=INFO.thumbnail;img.style.display='';['shape1','shape2','shape3'].forEach(i=>$(i).style.display='none')}
  else{img.style.display='none';['shape1','shape2','shape3'].forEach(i=>$(i).style.display='')}
  buildQ();updateSeg();updateSize();
  loadCollSelect();
}
function buildQ(){
  const heights=INFO.heights||[];
  let cand=[1080,720,480].filter(h=>heights.includes(h));
  if(!cand.length)cand=heights.slice(0,3);
  if(!SEL_H)SEL_H=cand.includes(1080)?'1080':(cand.length?String(cand[0]):'');
  const chips=cand.map(h=>`<button class="qchip" data-h="${h}">${h}p</button>`).join('')
    +`<button class="qchip" data-h="">Best</button>`;
  $('qchips').innerHTML=chips;
  $$('#qchips .qchip').forEach(b=>b.onclick=()=>{SEL_H=b.dataset.h;
    $$('#qchips .qchip').forEach(x=>x.classList.toggle('on',x===b));updateSize()});
  $$('#qchips .qchip').forEach(x=>x.classList.toggle('on',x.dataset.h===String(SEL_H)));
}
function updateSeg(){
  const modes=INFO.modes||['video','audio'];
  $('mv').style.display=(modes.includes('video')||MODE==='video')?'':'none';
  $('ma').style.display=(modes.includes('audio')||MODE==='audio')?'':'none';
  $('mi').style.display=(modes.includes('image')||MODE==='image')?'':'none';
  $('mv').classList.toggle('on',MODE==='video');
  $('ma').classList.toggle('on',MODE==='audio');
  $('mi').classList.toggle('on',MODE==='image');
  $('qblock').style.display=MODE==='video'?'':'none';
  const sv=$('coll');
  if(sv&&[...sv.options].some(o=>o.value===MODE))sv.value=MODE; // Save-to follows the seg
}
$('mv').onclick=()=>{MODE='video';updateSeg();updateSize()};
$('ma').onclick=()=>{MODE='audio';updateSeg();updateSize()};
$('mi').onclick=()=>{MODE='image';updateSeg();updateSize()};
function updateSize(){
  let label='Download';
  const S=INFO.sizes||{};
  if(MODE==='image'){
    if(INFO.image_count>1)label='Download · '+INFO.image_count+' images';
  }else if(MODE==='audio'){
    if(INFO.audio_size)label='Download · about '+fmtMB(INFO.audio_size);
  }else{
    let v=S[String(SEL_H)]||0;
    if(!v){const nums=Object.values(S);v=nums.length?Math.max(...nums):0}
    if(v){const tot=v+(INFO.audio_size||0);label='Download · about '+fmtMB(tot)}
  }
  $('dl').innerHTML=`<svg class="ic" style="width:17px;height:17px"><use href="#i-dl"/></svg> ${label}`;
}
function loadCollSelect(){
  // Save-to always lists Videos / Audios / Frames, like the library filters.
  // A link that can't supply one of them still offers it: Frames falls back
  // to the video's own frame, so nothing is ever missing from this menu.
  const opts=[['video','Videos'],['audio','Audios'],['image','Frames']];
  if(!opts.some(([m])=>m===MODE))MODE=opts[0][0];
  $('coll').innerHTML=opts.map(([m,l])=>
    `<option value="${m}"${m===MODE?' selected':''}>${l}</option>`).join('');
}
$('coll').onchange=()=>{MODE=$('coll').value;updateSeg();updateSize()};
$('dl').onclick=async()=>{
  $('dl').disabled=true;$('rmsg').textContent='';
  try{const {job_id}=await post('/api/download',{url:CUR_URL,mode:MODE,height:MODE==='image'?null:SEL_H,collection:COLL||'Unsorted'});
    JOB=job_id;startSaving()}
  catch(e){$('rmsg').textContent=e.message}
  $('dl').disabled=false};

/* ---------------- saving ---------------- */
function setRow(n,state,text){const el=$('ck'+n);el.className='ck st-'+state;
  if(text!==undefined)$('ck'+n+'s').textContent=text}
function startSaving(){
  const p=INFO.platform||'';
  $('svtitle').textContent=INFO.title||'Untitled';
  $('svmeta').textContent=`${PLATFORM[p]||'Video'} · ${MODE==='audio'?'MP3':MODE==='image'?'JPG':(INFO&&INFO.image_count>0&&MODE==='video')?'MP4 + JPG':'MP4'}${MODE==='video'&&SEL_H?' '+SEL_H+'p':''}`;
  const th=$('svthumb');th.style.background=PCOLOR[p]||'var(--violet)';
  th.innerHTML=INFO.thumbnail?`<img src="${INFO.thumbnail}" alt="">`:(MODE==='audio'?'♪':'<svg class="ic"><use href="#i-play"/></svg>');
  const both=MODE==='video'&&INFO&&INFO.image_count>0; // mixed carousel: clip + photo slides
  $('ck2l').textContent=MODE==='audio'?'Downloading audio':MODE==='image'?'Downloading images':'Downloading video';
  $('ck3l').textContent=MODE==='audio'?'Converting to MP3':MODE==='image'?'Adding to library':both?'Saving video + photos':'Joining video and audio';
  $('ck4l').textContent='Saved to '+(COLL||'Unsorted');
  setRow(2,'next','Next');setRow(3,'next','Next');setRow(4,'last','Last');
  $('pct').textContent='0';$('fill').style.width='0%';$('bytes').textContent='0 MB of —';$('eta').textContent='';
  $('errcard').style.display='none';$('upnextbox').style.display='none';
  $('savebtn').style.display='none';$('keepbtn').style.display='';
  $('keepbtn').textContent='Keep going in the background →';
  show('saving');
  let last={t:0,b:0,speed:0},ticks=0;
  clearInterval(POLL);
  POLL=setInterval(async()=>{
    let j;try{j=await(await fetch('/api/progress/'+JOB)).json()}catch(e){return}
    $('pct').textContent=Math.round(j.percent||0);
    $('fill').style.width=(j.percent||0)+'%';
    const dl=j.downloaded||0,tot=j.total||0;
    if(tot)$('bytes').textContent=fmtMB(dl)+' of '+fmtMB(tot);
    const now=Date.now();
    if(last.t&&dl>last.b){const dt=(now-last.t)/1000;if(dt>.5)last.speed=(dl-last.b)/dt}
    if(dl)last={t:now,b:dl,speed:last.speed};
    if(last.speed>0&&tot&&dl<tot){const eta=(tot-dl)/last.speed;
      $('eta').textContent=fmtMB(last.speed)+'/s · '+(eta<60?Math.max(1,Math.round(eta))+' s':Math.round(eta/60)+' min')+' left'}
    if(j.status==='queued'){setRow(2,'next','Waiting')}
    if(j.status==='downloading'){setRow(2,'now','Now');setRow(3,'next','Next');setRow(4,'last','Last')}
    if(j.status==='processing'){setRow(2,'done','Done');setRow(3,'now','Now');setRow(4,'last','Last')}
    if(j.status==='done'){setRow(2,'done','Done');setRow(3,'done','Done');setRow(4,'done','Done');
      clearInterval(POLL);
      $('fill').style.width='100%';$('pct').textContent='100';
      $('savebtn').href='/api/file/'+JOB;$('savebtn').style.display='';
      $('keepbtn').textContent='Back to Home →'}
    if(j.status==='error'){clearInterval(POLL);
      const e=$('errcard');e.style.display='';e.textContent=j.error||'Something went wrong.';
      setRow(2,'next','Failed');$('keepbtn').textContent='Back to Home →'}
    if(++ticks%4===0&&j.status!=='done'&&j.status!=='error')loadUpNext(j.status);
  },800);
}
async function loadUpNext(status){
  try{const d=await(await fetch('/api/jobs')).json();
  const nx=d.jobs.find(x=>x.job_id!==JOB&&(x.status==='queued'||x.status==='downloading'||x.status==='processing'));
  if(!nx){$('upnextbox').style.display='none';return}
  const p=nx.url.toLowerCase();
  const plat=p.includes('pinterest')||p.includes('pin.it')?'Pinterest':p.includes('instagram')?'Instagram':p.includes('youtube')||p.includes('youtu.be')?'YouTube':'Video';
  $('unthumb').style.background=nx.mode==='audio'?'var(--sun)':(p.includes('instagram')?'var(--violet)':p.includes('pinterest')?'var(--green)':'var(--pink)');
  $('unthumb').textContent=nx.mode==='audio'?'♪':nx.mode==='image'?'🖼':'▶';
  $('untitle').textContent=nx.title||nx.url;
  $('unmeta').textContent=`${plat} · ${nx.mode==='audio'?'MP3':nx.mode==='image'?'JPG':'MP4'} · waiting`;
  $('upnextbox').style.display=''}
  catch(e){$('upnextbox').style.display='none'}}
$('keepbtn').onclick=()=>{clearInterval(POLL);show('home')};
$('svclose').onclick=()=>{clearInterval(POLL);show('home')};

/* ---------------- library ---------------- */
let LIB=[],FILT='all',Q='',SORT='new';
const SORTCMP={new:(a,b)=>(b.ts||0)-(a.ts||0),old:(a,b)=>(a.ts||0)-(b.ts||0),
  az:(a,b)=>String(a.name||'').localeCompare(String(b.name||'')),
  za:(a,b)=>String(b.name||'').localeCompare(String(a.name||'')),
  big:(a,b)=>(b.size||0)-(a.size||0),small:(a,b)=>(a.size||0)-(b.size||0)};
function libFiltered(){
  return LIB.filter(it=>{
    if(FILT==='video'&&!(it.mode==='video'))return false;
    if(FILT==='audio'&&!(it.mode==='audio'))return false;
    if(FILT==='frames'&&!IMG_EXTS.includes((it.ext||'').toLowerCase()))return false;
    if(window._collFilter&&it.collection!==window._collFilter)return false;
    if(Q&&!(it.name||'').toLowerCase().includes(Q))return false;
    return true})}
async function loadLib(){
  try{const d=await(await fetch('/api/library')).json();
  LIB=d.items;
  $('cAll').textContent=LIB.length;
  $('ssize').textContent=fmtMB(d.total_size);
  $('sfill').style.width=(d.disk&&d.disk.total?Math.max(1.5,Math.min(100,(d.disk.total-d.disk.free)/d.disk.total*100)):0)+'%';
  renderLib()}
  catch(e){$('liblist').innerHTML='<div class="empty">Could not load the library.</div>'}}
function renderLib(){
  const items=libFiltered().sort(SORTCMP[SORT]||SORTCMP.new);
  if(window._collFilter){
    const bar=document.createElement('div');bar.className='fchips';
    bar.innerHTML=`<button class="fchip on" onclick="window._collFilter=null;renderLib()">✕ ${window._collFilter}</button>`;
    $('liblist').innerHTML='';$('liblist').appendChild(bar);
  }
  const html=items.map(it=>{
    const col=it.platform==='youtube'?'var(--pink)':it.platform==='instagram'?'var(--violet)':it.platform==='pinterest'?'var(--green)':'var(--sun)';
    const glyph=it.mode==='audio'?'♪':'▶';
    const plat=it.platform==='youtube'?'YouTube':it.platform==='instagram'?'Instagram':it.platform==='pinterest'?'Pinterest':'File';
    const q=(it.height?' '+it.height+'p':'');
    const ext=(it.ext||'').toUpperCase();
    const fresh=it.ts&&(Date.now()/1000-it.ts<21600);
    return `<div class="card litem">
      <a class="lthumb" style="background:${col};text-decoration:none;color:${it.platform==='youtube'||it.platform==='instagram'?'#fff':'var(--ink)'}" href="/api/file/${it.id}" title="Save file">
        ${it.thumb?`<img src="${it.thumb}" alt="">`:glyph}</a>
      <a class="lmain" href="/api/file/${it.id}" style="text-decoration:none;color:inherit">
        <div class="lname">${esc(it.name)}</div>
        <div class="lmeta">${plat} · ${ext}${q} · ${fmtMB(it.size)}</div>
        ${fresh?'<span class="justsaved">JUST SAVED</span>':''}
      </a>
      <a class="lmore" href="/api/file/${it.id}" title="Save file">⋮</a>
    </div>`}).join('');
  const empty='<div class="empty">Nothing here yet. Paste a link on Home and your clips land here.</div>';
  if(window._collFilter){
    $('liblist').innerHTML+=items.length?html:empty;
  }else{
    $('liblist').innerHTML=items.length?html:empty;
  }
  if(!window._collFilter)$('storagebox').style.display='';
}
function esc(s){return String(s).replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]))}
$$('#fchips .fchip').forEach(b=>b.onclick=()=>{FILT=b.dataset.f;window._collFilter=null;
  $$('#fchips .fchip').forEach(x=>x.classList.toggle('on',x===b));renderLib()});
$('sortsel').onchange=()=>{SORT=$('sortsel').value;renderLib()};
$('searchbtn').onclick=()=>{const r=$('searchrow');r.classList.toggle('on');if(r.classList.contains('on'))$('q').focus();else{$('q').value='';Q='';renderLib()}};
$('q').addEventListener('input',()=>{Q=$('q').value.trim().toLowerCase();renderLib()});

/* ---------------- queue ---------------- */
async function loadQueue(){
  try{const d=await(await fetch('/api/jobs')).json();
  const js=d.jobs;
  if(!js.length){$('qlist').innerHTML='<div class="empty">Nothing in the queue yet. Paste a link on Home and it shows up here.</div>';return}
  $('qlist').innerHTML=js.map(j=>{
    const active=['queued','downloading','processing'].includes(j.status);
    const stat=j.status==='done'?'<span class="qstat done">Saved</span>':
      j.status==='error'?'<span class="qstat err">Failed</span>':
      j.status==='processing'?'<span class="qstat">Joining</span>':
      j.status==='queued'?'<span class="qstat wait">Waiting</span>':'<span class="qstat">'+Math.round(j.percent||0)+'%</span>';
    const meta=[j.mode==='audio'?'MP3':j.mode==='image'?'JPG':'MP4',j.collection?('→ '+j.collection):''].filter(Boolean).join(' · ');
    return `<div class="card qcard">
      <div class="qtop"><div class="qname">${esc(j.title||j.url||'')}</div>${stat}</div>
      <p class="qmeta">${meta}</p>
      ${active?`<div class="qbar"><div style="width:${j.percent||0}%"></div></div><div class="qpct">${Math.round(j.percent||0)}%</div>`:''}
      ${j.error?`<div class="qerr">${esc(j.error)}</div>`:''}
      ${j.status==='done'?`<a class="qsave" href="/api/file/${j.job_id}">⬇ Save file</a>`:''}
    </div>`}).join('')}
  catch(e){$('qlist').innerHTML='<div class="empty">Could not load the queue.</div>'}}

/* ---------------- settings ---------------- */
async function loadSettings(){
  try{const s=await(await fetch('/api/settings')).json();
  $('setYtdlp').textContent=s.ytdlp;
  const f=$('setFfmpeg');f.textContent=s.ffmpeg?'installed':'missing';f.className='tag'+(s.ffmpeg?'':' off');
  const c=$('setCookies');c.textContent=s.cookies_set?'set':'not set';c.className='tag'+(s.cookies_set?'':' off');
  $('setDir').textContent=s.download_dir;
  $('setSize').textContent=fmtMB(s.size)}
  catch(e){}}

/* ---------------- boot ---------------- */
const pend=sessionStorage.getItem('rs_pending');
if(pend){sessionStorage.removeItem('rs_pending');
  try{const {url,info}=JSON.parse(pend);$('url').value=url;INFO=info;CUR_URL=url;
    MODE=((INFO.platform||'')==='pinterest'&&(INFO.modes||[]).includes('image'))?'image':((INFO.modes||['video']).includes('video')?'video':'image');SEL_H='';
    renderReady();show('ready')}
  catch(e){show('home')}}
else if(location.hash==='#library')show('library');
else if(location.hash==='#queue')show('queue');
else show('home');
</script></body></html>"""


PAGE_LIBRARY = r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<link rel="icon" href="data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 48 48'%3E%3Crect width='48' height='48' rx='11' fill='%23FFD21F'/%3E%3Cpath d='M13 11h22l-11 19z' fill='%23FF4F7B' stroke='%23111111' stroke-width='3' stroke-linejoin='round'/%3E%3Crect x='13' y='35' width='22' height='4' rx='2' fill='%23111111'/%3E%3C/svg%3E">
<title>Reeldrop Library — Your Saved Videos, Audio and Pins</title>
<meta name="description" content="Browse, search and play everything you have saved with Reeldrop — videos, MP3 audio and photo pins from YouTube, Instagram and Pinterest, sorted into one library.">
<meta name="keywords" content="video library, saved videos, downloaded reels, mp3 collection, media library, photo pins">
<meta name="robots" content="index, follow">
<link rel="canonical" href="{{BASE}}/library">
<meta property="og:type" content="website">
<meta property="og:site_name" content="Reeldrop">
<meta property="og:title" content="Reeldrop Library — Your Saved Videos, Audio and Pins">
<meta property="og:description" content="Everything you save with Reeldrop, sorted into videos, audios and pins.">
<meta property="og:url" content="{{BASE}}/library">
<link rel="preconnect" href="https://fonts.googleapis.com"><link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Space+Grotesk:wght@400;500;700&display=swap" rel="stylesheet">
<style>
:root{--paper:#FFFDF8;--ink:#111111;--sun:#FFD21F;--pink:#FF4F7B;--violet:#9B87FF;--green:#3CC73C;
--line:3px solid var(--ink);--sh:4px 4px 0 var(--ink)}
*{box-sizing:border-box}
body{margin:0;background:var(--paper);color:var(--ink);font:16px/1.5 "Space Grotesk",system-ui,sans-serif}
h1,h2,h3{letter-spacing:-.02em;font-weight:700}
button,input,select{font-family:inherit}
a{color:inherit}
.ic{width:20px;height:20px;display:block}
.layout{display:flex;min-height:100vh}
/* sidebar */
.side{width:300px;flex:0 0 300px;background:var(--sun);border-right:var(--line);padding:26px 22px;
display:flex;flex-direction:column;gap:18px;position:sticky;top:0;height:100vh}
.logo{display:flex;align-items:center;gap:11px;font-weight:700;font-size:21px}
.logomark{width:44px;height:44px;background:#fff;border:var(--line);border-radius:12px;box-shadow:3px 3px 0 var(--ink);
display:grid;place-items:center;flex:0 0 44px;overflow:hidden}
.logomark svg{width:100%;height:100%;display:block}
.newbtn{display:flex;align-items:center;justify-content:center;gap:9px;background:var(--pink);color:#fff;
border:var(--line);border-radius:14px;padding:14px;font-weight:700;font-size:16px;box-shadow:var(--sh);
cursor:pointer;text-decoration:none}
.newbtn:active{transform:translate(2px,2px);box-shadow:1px 1px 0 var(--ink)}
.sidelabel{font-size:12.5px;font-weight:700;letter-spacing:.08em;margin-top:6px}
.trow{position:relative;display:flex;align-items:center;gap:12px;background:transparent;border:0;border-radius:13px;
padding:13px 14px;cursor:pointer;text-align:left;font-weight:700;font-size:16px;color:var(--ink);width:100%}
.trow .tic{width:34px;height:34px;border:2.5px solid var(--ink);border-radius:9px;display:grid;place-items:center;
background:#fff;flex:0 0 34px}
.trow .tic .ic{width:18px;height:18px}
.trow .cnt{margin-left:auto;font-size:14px;font-weight:700}
.trow.on{background:#fff;border:var(--line);box-shadow:3px 3px 0 var(--ink)}
.storage{margin-top:auto;background:#fff;border:var(--line);border-radius:14px;box-shadow:var(--sh);padding:14px 16px}
.ghbtn{display:inline-flex;align-items:center;justify-content:center;width:44px;height:44px;background:#fff;
  border:var(--line);border-radius:12px;box-shadow:3px 3px 0 var(--ink);margin-top:16px;align-self:flex-start}
.ghbtn svg{width:22px;height:22px;fill:var(--ink);display:block}
.ghbtn:active{transform:translate(2px,2px);box-shadow:1px 1px 0 var(--ink)}
.srow{display:flex;justify-content:space-between;font-weight:700;font-size:14.5px}
.sbar{height:15px;background:var(--paper);border:2.5px solid var(--ink);border-radius:999px;overflow:hidden;margin-top:9px}
.sbar div{height:100%;background:var(--ink);width:0}
/* main */
.main{flex:1;min-width:0;padding:30px 38px 60px;max-width:1180px}
.topbar{display:flex;gap:14px;align-items:center}
.search{flex:1;display:flex;align-items:center;gap:11px;background:#fff;border:var(--line);border-radius:14px;
box-shadow:var(--sh);padding:0 16px;min-width:0}
.search .ic{flex:0 0 20px;opacity:.7}
.search input{flex:1;min-width:0;border:0;background:transparent;padding:15px 0;font-size:15.5px;outline:none}
.pastebtn{display:flex;align-items:center;gap:9px;background:#fff;border:var(--line);border-radius:14px;
box-shadow:var(--sh);padding:15px 20px;font-weight:700;font-size:15px;cursor:pointer;text-decoration:none;color:var(--ink);white-space:nowrap}
.pastebtn:active{transform:translate(2px,2px);box-shadow:1px 1px 0 var(--ink)}
h1.head{font-size:clamp(40px,5vw,58px);margin:34px 0 4px}
.subhead{color:#4a505c;font-size:16px;margin:0 0 6px;font-weight:500}
.fchips{display:flex;gap:9px;margin:20px 0 8px;flex-wrap:wrap;align-items:center}
.fchip{background:#fff;border:var(--line);border-radius:999px;padding:9px 18px;font-weight:700;font-size:14px;
cursor:pointer;box-shadow:2px 2px 0 var(--ink);color:var(--ink)}
.fchip.on{background:var(--ink);color:#fff}
.sortchip{margin-left:auto;background:#fff;border:var(--line);border-radius:999px;padding:9px 18px;font-weight:700;
font-size:14px;box-shadow:2px 2px 0 var(--ink);display:flex;align-items:center;gap:8px;cursor:pointer}
.sortchip select{border:0;background:transparent;font:700 14px "Space Grotesk",sans-serif;color:var(--ink);
  cursor:pointer;outline:none;padding:0}
/* cards grid */
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(280px,1fr));gap:22px;margin-top:18px}
.gcard{background:#fff;border:var(--line);border-radius:16px;box-shadow:var(--sh);overflow:hidden;text-decoration:none;
display:flex;flex-direction:column}
.gcard:active{transform:translate(2px,2px);box-shadow:1px 1px 0 var(--ink)}
.gthumb{position:relative;height:170px;border-bottom:var(--line);overflow:hidden;display:grid;place-items:center}
.gthumb img{position:absolute;inset:0;width:100%;height:100%;object-fit:cover}
.gthumb .shape{position:absolute;border:var(--line)}
.gplay{position:relative;width:52px;height:52px;border-radius:50%;background:#fff;border:var(--line);display:grid;
place-items:center;z-index:2}
.gdur{position:absolute;right:12px;bottom:12px;background:var(--ink);color:#fff;font-size:12.5px;font-weight:700;
padding:4px 10px;border-radius:8px;z-index:2}
.gbody{padding:15px 17px 17px}
.gname{font-weight:700;font-size:16px;line-height:1.3}
.gmeta{font-size:13.5px;color:#4a505c;margin-top:5px;display:flex;align-items:center;gap:8px;flex-wrap:wrap}
.badge-new{background:var(--pink);color:#fff;font-size:10.5px;font-weight:700;padding:3px 8px;border-radius:6px}
/* downloading banner */
.dlbar{display:none;align-items:center;gap:20px;background:var(--sun);border:var(--line);border-radius:16px;
box-shadow:var(--sh);padding:18px 22px;margin-top:26px}
.dlbar.on{display:flex}
.dlinfo{min-width:0}
.dltitle{font-weight:700;font-size:17px}
.dlmeta{font-size:14px;color:#3a3f4a;margin-top:3px}
.dlprog{flex:1;min-width:180px;display:flex;align-items:center;gap:14px}
.pbar{flex:1;height:24px;background:#fff;border:var(--line);border-radius:999px;overflow:hidden}
.pbar div{height:100%;width:0;background:var(--green);transition:width .3s}
.dpct{font-weight:700;font-size:16px;flex:0 0 auto;min-width:52px;text-align:right}
.empty{background:#fff;border:var(--line);border-radius:16px;box-shadow:var(--sh);padding:44px 24px;text-align:center;
margin-top:20px;color:#4a505c;font-weight:500}
/* modal */
.ovl{position:fixed;inset:0;background:rgba(17,17,17,.55);display:none;place-items:center;z-index:60;padding:20px}
.ovl.on{display:grid}
.modal{background:var(--paper);border:var(--line);border-radius:20px;box-shadow:8px 8px 0 var(--ink);
width:min(560px,100%);max-height:92vh;overflow:auto;padding:26px 28px 28px;position:relative}
.mclose{position:absolute;top:16px;right:16px;width:40px;height:40px;background:#fff;border:var(--line);
border-radius:11px;box-shadow:2px 2px 0 var(--ink);cursor:pointer;display:grid;place-items:center;color:var(--ink)}
.modal h2{margin:0 0 16px;font-size:26px}
/* settings */
.card{background:#fff;border:var(--line);border-radius:16px;box-shadow:var(--sh)}
.setcard{padding:18px;margin-top:16px}
.setcard h3{margin:0 0 8px;font-size:16.5px}
.setcard p{margin:4px 0;font-size:14px;color:#3a3f4a;word-break:break-all}
.tag{display:inline-block;font-size:12px;font-weight:700;border:2.5px solid var(--ink);border-radius:999px;padding:3px 11px;
background:var(--green);color:var(--ink)}
.tag.off{background:var(--pink);color:#fff}
.frow{display:flex;gap:11px}
.frow input{flex:1;min-width:0;border:var(--line);border-radius:13px;padding:15px 16px;font-size:15.5px;background:#fff;outline:none}
.frow input:focus{outline:2px solid var(--violet)}
.btn{display:inline-flex;align-items:center;justify-content:center;gap:9px;border:var(--line);border-radius:13px;
background:var(--sun);padding:15px 24px;font-weight:700;font-size:15.5px;box-shadow:var(--sh);cursor:pointer;
color:var(--ink);font-family:inherit;text-decoration:none}
.btn:active{transform:translate(2px,2px);box-shadow:1px 1px 0 var(--ink)}
.btn.pink{background:var(--pink);color:#fff}
.btn.dark{background:var(--ink);color:#fff}
.btn:disabled{opacity:.55;cursor:default}
.btn.full{width:100%;margin-top:22px}
.fmeta{display:flex;gap:10px;margin-top:13px;flex-wrap:wrap;align-items:center}
.tchip{border:var(--line);border-radius:999px;padding:5px 13px;font-weight:700;font-size:13px;background:#fff}
.tchip.y{background:var(--sun)}
.tnote{font-size:13px;font-weight:500;color:#555}
.msg{margin-top:12px;font-size:14.5px;font-weight:600;min-height:18px}
.msg.err{color:#D81B4F}
/* ready state inside modal */
.preview{position:relative;background:var(--violet);border:var(--line);border-radius:16px;box-shadow:var(--sh);
height:200px;overflow:hidden;margin-bottom:16px}
.preview img{position:absolute;inset:0;width:100%;height:100%;object-fit:cover}
.preview .pc{position:absolute;left:-55px;bottom:-75px;width:210px;height:210px;border-radius:50%;background:var(--pink)}
.preview .ys{position:absolute;right:24px;top:24px;width:95px;height:95px;border:var(--line);border-radius:19px;
background:var(--sun);transform:rotate(8deg)}
.preview .play{position:absolute;left:50%;top:50%;transform:translate(-50%,-50%);width:56px;height:56px;border-radius:50%;
background:#fff;border:var(--line);display:grid;place-items:center}
.pbadge{position:absolute;left:13px;top:13px;background:#fff;border:var(--line);border-radius:999px;padding:5px 13px;
font-weight:700;font-size:12.5px;box-shadow:2px 2px 0 var(--ink);z-index:2}
.pdur{position:absolute;right:13px;bottom:13px;background:var(--ink);color:#fff;font-size:12.5px;font-weight:700;
padding:4px 10px;border-radius:8px;z-index:2}
.ptitle{font-weight:700;font-size:19px;margin:4px 0 3px}
.pmeta{color:#4a505c;font-size:14px;margin:0 0 4px}
.lbl{font-weight:700;font-size:14px;margin:20px 0 9px}
.seg{display:flex;border:var(--line);border-radius:14px;overflow:hidden;box-shadow:var(--sh);background:#fff}
.seg button{flex:1;background:#fff;border:0;padding:14px 8px;font-weight:700;font-size:15px;cursor:pointer;display:flex;
align-items:center;justify-content:center;gap:8px;color:var(--ink)}
.seg button+button{border-left:var(--line)}
.seg button.on{background:var(--sun)}
.qchips{display:flex;gap:9px;flex-wrap:wrap}
.qchip{background:#fff;border:var(--line);border-radius:999px;padding:9px 18px;font-weight:700;font-size:14px;
cursor:pointer;box-shadow:2px 2px 0 var(--ink);color:var(--ink)}
.qchip.on{background:var(--sun);box-shadow:3px 3px 0 var(--ink)}
.selwrap{position:relative}
.selwrap select{width:100%;appearance:none;border:var(--line);border-radius:14px;background:#fff;padding:14px 44px 14px 16px;
font-weight:700;font-size:15px;box-shadow:var(--sh);cursor:pointer;color:var(--ink)}
.selwrap .chev{position:absolute;right:16px;top:50%;transform:translateY(-50%);pointer-events:none}
.note{font-size:12.5px;color:#6a707c;text-align:center;margin:14px 0 0}
.rmsg{margin-top:12px;font-size:14.5px;font-weight:600;color:#D81B4F;min-height:6px}
/* saving state */
.pct{font-weight:700;font-size:58px;line-height:1;margin:16px 0 12px}
.pct span{font-size:24px}
.prow{display:flex;justify-content:space-between;font-size:13.5px;font-weight:700;margin-top:9px}
.ckcard{border:var(--line);border-radius:16px;box-shadow:var(--sh);background:#fff;padding:4px 16px;margin-top:18px}
.ck{display:flex;align-items:center;gap:12px;padding:13px 0;font-weight:700;font-size:14.5px}
.ck+.ck{border-top:2px solid var(--ink)}
.cki{width:26px;height:26px;border-radius:50%;flex:0 0 26px;display:grid;place-items:center;font-size:13px;
border:2.5px dashed var(--ink);background:#fff}
.ck .cks{margin-left:auto;font-weight:500;font-size:13px;color:#4a505c}
.ck.st-done .cki{background:var(--green);border:2.5px solid var(--ink);color:var(--ink)}
.ck.st-now .cki{background:#fff;border:2.5px solid var(--ink);position:relative}
.ck.st-now .cki:after{content:'';width:8px;height:8px;background:var(--ink);border-radius:50%}
.ck.st-done .cks{color:#15803d}
.errcard{padding:14px 16px;margin-top:14px;border:var(--line);border-radius:14px;background:#fff;border-color:#D81B4F;
color:#D81B4F;font-weight:700;font-size:14.5px;box-shadow:4px 4px 0 #D81B4F;display:none}
@media(max-width:900px){
  .layout{flex-direction:column}
  .side{width:100%;flex:none;height:auto;position:static;border-right:0;border-bottom:var(--line);
    flex-direction:row;flex-wrap:wrap;align-items:center;gap:12px;padding:16px 18px}
  .side .sidelabel,.side .trow .cnt{display:none}
  .side .storage{display:none}
  .side .trow{width:auto;padding:10px 12px}
  .main{padding:22px 18px 50px}
}
</style></head><body>

<svg style="display:none" aria-hidden="true">
<symbol id="i-search" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round"><circle cx="11" cy="11" r="7"/><path d="M20 20l-4-4"/></symbol>
<symbol id="i-link" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round"><path d="M10 13a5 5 0 0 0 7.5.5l3-3a5 5 0 0 0-7-7l-1.7 1.7"/><path d="M14 11a5 5 0 0 0-7.5-.5l-3 3a5 5 0 0 0 7 7l1.7-1.7"/></symbol>
<symbol id="i-plus" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="3" stroke-linecap="round"><path d="M12 5v14M5 12h14"/></symbol>
<symbol id="i-vid" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="6" width="13" height="12" rx="2.5"/><path d="M16 10.5l5-3v9l-5-3"/></symbol>
<symbol id="i-mus" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><path d="M9 18V6l10-2.5V16"/><circle cx="6.5" cy="18" r="2.5"/><circle cx="16.5" cy="16" r="2.5"/></symbol>
<symbol id="i-img" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="5" width="18" height="14" rx="2.5"/><circle cx="9" cy="10" r="1.6"/><path d="M5 17l5-4.5 3.5 3.5 2.5-2.5L20 17"/></symbol>
<symbol id="i-play" viewBox="0 0 24 24" fill="currentColor"><path d="M8 5.5v13l11-6.5z"/></symbol>
<symbol id="i-chev-d" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.6" stroke-linecap="round" stroke-linejoin="round"><path d="M6 9l6 6 6-6"/></symbol>
<symbol id="i-sort" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"><path d="M7 4v16m0 0l-3-3m3 3l3-3M17 20V4m0 0l-3 3m3-3l3 3"/></symbol>
<symbol id="i-dl" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="3" stroke-linecap="round" stroke-linejoin="round"><path d="M12 3v12m0 0l-5-5m5 5l5-5M4 21h16"/></symbol>
<symbol id="i-x" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.8" stroke-linecap="round"><path d="M6 6l12 12M18 6L6 18"/></symbol>
<symbol id="i-sliders" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><path d="M4 7h9M17 7h3M4 17h3M11 17h9"/><circle cx="15" cy="7" r="2"/><circle cx="9" cy="17" r="2"/></symbol>
</svg>

<div class="layout">
  <!-- ============ SIDEBAR ============ -->
  <aside class="side">
    <a class="logo" href="/" title="Home" style="text-decoration:none;color:inherit">
      <span class="logomark"><svg viewBox="0 0 48 48" fill="none"><rect width="48" height="48" rx="11" fill="#FFD21F"/><path d="M13 11h22l-11 19z" fill="#FF4F7B" stroke="#111111" stroke-width="3" stroke-linejoin="round"/><rect x="13" y="35" width="22" height="4" rx="2" fill="#111111"/></svg></span>
      Reeldrop
    </a>
    <a class="newbtn" href="/" id="newdl"><svg class="ic" style="width:19px;height:19px"><use href="#i-plus"/></svg> New download</a>
    <div class="sidelabel">LIBRARY</div>
    <button class="trow on" data-f="video">
      <span class="tic" style="background:var(--violet)"><svg class="ic"><use href="#i-vid"/></svg></span>
      Videos <span class="cnt" id="cntV">0</span>
    </button>
    <button class="trow" data-f="audio">
      <span class="tic" style="background:var(--sun)"><svg class="ic"><use href="#i-mus"/></svg></span>
      Audios <span class="cnt" id="cntA">0</span>
    </button>
    <button class="trow" data-f="frames">
      <span class="tic" style="background:var(--green)"><svg class="ic"><use href="#i-img"/></svg></span>
      Pins <span class="cnt" id="cntF">0</span>
    </button>
    <button class="trow" id="setbtn">
      <span class="tic" style="background:var(--violet)"><svg class="ic"><use href="#i-sliders"/></svg></span>
      Settings
    </button>
    <div class="storage">
      <div class="srow"><span>Storage</span><span id="ssize">0 MB</span></div>
      <div class="sbar"><div id="sfill"></div></div>
    </div>
    <a class="ghbtn" href="https://github.com/Yuragi-z" target="_blank" rel="noopener" aria-label="GitHub" title="GitHub">
      <svg viewBox="0 0 16 16" aria-hidden="true"><path d="M8 0C3.58 0 0 3.58 0 8c0 3.54 2.29 6.53 5.47 7.59.4.07.55-.17.55-.38 0-.19-.01-.82-.01-1.49-2.01.37-2.53-.49-2.69-.94-.09-.23-.48-.94-.82-1.13-.28-.15-.68-.52-.01-.53.63-.01 1.08.58 1.23.82.72 1.21 1.87.87 2.33.66.07-.52.28-.87.51-1.07-1.78-.2-3.64-.89-3.64-3.95 0-.87.31-1.59.82-2.15-.08-.2-.36-1.02.08-2.12 0 0 .67-.21 2.2.82.64-.18 1.32-.27 2-.27s1.36.09 2 .27c1.53-1.04 2.2-.82 2.2-.82.44 1.1.16 1.92.08 2.12.51.56.82 1.27.82 2.15 0 3.07-1.87 3.75-3.65 3.95.29.25.54.73.54 1.48 0 1.07-.01 1.93-.01 2.2 0 .21.15.46.55.38A8.01 8.01 0 0 0 16 8c0-4.42-3.58-8-8-8z"/></svg>
    </a>
  </aside>

  <!-- ============ MAIN ============ -->
  <main class="main">
    <div class="topbar">
      <div class="search">
        <svg class="ic"><use href="#i-search"/></svg>
        <input id="q" type="text" placeholder="Search your library">
      </div>
      <a class="pastebtn" href="/"><svg class="ic" style="width:18px;height:18px"><use href="#i-link"/></svg> Paste a link</a>
    </div>

    <h1 class="head" id="head">Videos</h1>
    <p class="subhead" id="subhead">…</p>

    <div class="fchips" id="fchips">
      <button class="fchip" data-t="all">All</button>
      <button class="fchip on" data-t="video">Videos</button>
      <button class="fchip" data-t="audio">Audios</button>
      <button class="fchip" data-t="frames">Pins</button>
      <button class="fchip on" data-p="all">Any platform</button>
      <button class="fchip" data-p="youtube">YouTube</button>
      <button class="fchip" data-p="instagram">Instagram</button>
      <button class="fchip" data-p="pinterest">Pinterest</button>
      <label class="sortchip" title="Sort library">
        <svg class="ic" style="width:15px;height:15px"><use href="#i-sort"/></svg>
        <select id="sortsel">
          <option value="new">Newest first</option>
          <option value="old">Oldest first</option>
          <option value="az">Name A–Z</option>
          <option value="za">Name Z–A</option>
          <option value="big">Biggest first</option>
          <option value="small">Smallest first</option>
        </select>
      </label>
    </div>

    <div class="grid" id="grid"></div>
    <div class="empty" id="empty" style="display:none">Nothing here yet. Paste a link and your clips land here.</div>

    <div class="dlbar" id="dlbar">
      <div class="dlinfo">
        <div class="dltitle" id="dltitle">…</div>
        <div class="dlmeta" id="dlmeta">…</div>
      </div>
      <div class="dlprog">
        <div class="pbar"><div id="dlfill"></div></div>
        <div class="dpct" id="dlpct">0%</div>
      </div>
    </div>
  </main>
</div>

<!-- ============ FETCH MODAL ============ -->
<div class="ovl" id="ovl">
  <div class="modal">
    <button class="mclose" id="mclose"><svg class="ic"><use href="#i-x"/></svg></button>

    <div id="mform">
      <h2>Paste a link</h2>
      <div class="frow">
        <input id="murl" type="text" placeholder="Paste a video, reel or pin link…" autofocus>
        <button class="btn pink" id="mgo">Fetch</button>
      </div>
      <div class="fmeta">
        <span class="tchip y">Video MP4</span><span class="tchip">Audio MP3</span><span class="tchip">Pins JPG</span>
        <span class="tnote">Pick quality after you fetch</span>
      </div>
      <div class="msg" id="mmsg"></div>
    </div>

    <div id="mready" style="display:none">
      <h2>Ready to save</h2>
      <div class="preview" id="mprev">
        <span class="pbadge" id="mpbadge">Video</span>
        <div class="pc" id="mshape1"></div><div class="ys" id="mshape2"></div>
        <div class="play" id="mshape3"><svg class="ic" style="width:24px;height:24px"><use href="#i-play"/></svg></div>
        <span class="pdur" id="mpdur">0:00</span>
        <img id="mpthumb" style="display:none" alt="">
      </div>
      <div class="ptitle" id="mptitle">…</div>
      <p class="pmeta" id="mpmeta"></p>
      <div class="lbl">Format</div>
      <div class="seg">
        <button id="mmv" class="on"><svg class="ic"><use href="#i-vid"/></svg> Video MP4</button>
        <button id="mma"><svg class="ic"><use href="#i-mus"/></svg> Audio MP3</button>
        <button id="mmi"><svg class="ic"><use href="#i-img"/></svg> Pins JPG</button>
      </div>
      <div id="mqblock">
        <div class="lbl">Quality</div>
        <div class="qchips" id="mqchips"></div>
      </div>
      <div class="lbl">Save to</div>
      <div class="selwrap">
        <select id="mcoll"></select>
        <span class="chev"><svg class="ic"><use href="#i-chev-d"/></svg></span>
      </div>
      <button class="btn pink full" id="mdl"><svg class="ic" style="width:17px;height:17px"><use href="#i-dl"/></svg> Download</button>
      <div class="rmsg" id="mrmsg"></div>
      <p class="note">Only save clips you own, have permission to use, or that are licensed for reuse.</p>
    </div>

    <div id="msaving" style="display:none">
      <h2>Saving your clip</h2>
      <div class="ptitle" id="mstitle">…</div>
      <p class="pmeta" id="msmeta"></p>
      <div class="pct"><span id="mpct">0</span><span>%</span></div>
      <div class="pbar"><div id="mfill"></div></div>
      <div class="prow"><span id="mbytes">0 MB of —</span><span id="meta"></span></div>
      <div class="ckcard">
        <div class="ck st-done" id="mck1"><span class="cki">✓</span><span>Link checked</span><span class="cks">Done</span></div>
        <div class="ck st-next" id="mck2"><span class="cki"></span><span id="mck2l">Downloading video</span><span class="cks" id="mck2s">Next</span></div>
        <div class="ck st-next" id="mck3"><span class="cki"></span><span id="mck3l">Joining video and audio</span><span class="cks" id="mck3s">Next</span></div>
        <div class="ck st-last" id="mck4"><span class="cki"></span><span id="mck4l">Saved to Unsorted</span><span class="cks" id="mck4s">Last</span></div>
      </div>
      <div class="errcard" id="merrcard"></div>
      <a class="btn dark full" id="msavebtn" style="display:none" href="#">⬇ Save file</a>
      <button class="btn full" id="mkeepbtn">Keep going in the background →</button>
    </div>
  </div>
</div>

<!-- ============ SETTINGS MODAL ============ -->
<div class="ovl" id="setovl">
  <div class="modal">
    <button class="mclose" id="setclose"><svg class="ic"><use href="#i-x"/></svg></button>
    <h2>Settings</h2>
    <div class="card setcard">
      <h3>About</h3>
      <p>Reeldrop — local downloader for YouTube, Instagram and Pinterest.</p>
      <p>yt-dlp <b id="setYtdlp">…</b> · ffmpeg <span class="tag" id="setFfmpeg">…</span></p>
    </div>
    <div class="card setcard">
      <h3>Instagram cookies</h3>
      <p>Many private or login-walled reels need your browser cookies. Export a
        <b>cookies.txt</b> file next to app.py (<b>COOKIES_FILE=cookies.txt</b>), or paste its
        contents into a <b>COOKIES_TXT</b> environment variable on your host (e.g. Render → Environment).</p>
      <p>Status: <span class="tag" id="setCookies">…</span></p>
    </div>
    <div class="card setcard">
      <h3>Storage</h3>
      <p id="setDir">…</p>
      <p>Used: <b id="setSize">…</b></p>
    </div>
    <div class="card setcard">
      <h3>Use it right</h3>
      <p>Only save clips you own, have permission to use, or that are licensed for reuse.
        Platforms have their own rules and creators own their work.</p>
      <p style="color:#6a707c">Not affiliated with YouTube, Instagram or Pinterest.</p>
    </div>
  </div>
</div>

<script>
const $=i=>document.getElementById(i);
const $$=i=>document.querySelectorAll(i);
const IMG_EXTS=['png','jpg','jpeg','webp','gif'];
const PLATFORM={youtube:'YouTube video',instagram:'Instagram Reel',pinterest:'Pinterest pin'};
const PCOLOR={youtube:'var(--pink)',instagram:'var(--violet)',pinterest:'var(--green)'};
let LIB=[],FILT='video',PLAT='all',Q='',SORT='new';
const SORTCMP={new:(a,b)=>(b.ts||0)-(a.ts||0),old:(a,b)=>(a.ts||0)-(b.ts||0),
  az:(a,b)=>String(a.name||'').localeCompare(String(b.name||'')),
  za:(a,b)=>String(b.name||'').localeCompare(String(a.name||'')),
  big:(a,b)=>(b.size||0)-(a.size||0),small:(a,b)=>(a.size||0)-(b.size||0)};
let INFO=null,CUR_URL='',MODE='video',SEL_H='',COLL='Unsorted',JOB=null,POLL=null;
const fmtT=s=>(s==null?'':`${Math.floor(s/60)}:${String(Math.floor(s%60)).padStart(2,'0')}`);
const fmtMB=b=>b>=1073741824?(b/1073741824).toFixed(1)+' GB':b>=1048576?(b/1048576).toFixed(b<10485760?1:0)+' MB':Math.max(1,Math.round(b/1024))+' KB';
const esc=s=>String(s).replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
async function post(u,b){const c=new AbortController();const t=setTimeout(()=>c.abort(),45000);
try{const r=await fetch(u,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(b),signal:c.signal});
const j=await r.json();if(!r.ok)throw new Error(j.error||'Something went wrong');return j}
catch(e){if(e.name==='AbortError')throw new Error('This is taking too long — the site may be blocking us. Try again in a minute, or add cookies in Settings.');throw e}
finally{clearTimeout(t)}}
const isType=it=>FILT==='all'||(FILT==='frames'?IMG_EXTS.includes((it.ext||'').toLowerCase()):it.mode===FILT);

/* ---------------- library ---------------- */
async function loadLib(){
  try{const d=await(await fetch('/api/library')).json();
  LIB=d.items;
  $('cntV').textContent=LIB.filter(x=>x.mode==='video').length;
  $('cntA').textContent=LIB.filter(x=>x.mode==='audio').length;
  $('cntF').textContent=LIB.filter(x=>IMG_EXTS.includes((x.ext||'').toLowerCase())).length;
  $('ssize').textContent=fmtMB(d.total_size);
  $('sfill').style.width=(d.disk&&d.disk.total?Math.max(1.5,Math.min(100,(d.disk.total-d.disk.free)/d.disk.total*100)):0)+'%';
  render()}
  catch(e){$('grid').innerHTML='';$('empty').style.display='';$('empty').textContent='Could not load the library.'}}
function render(){
  const names={all:'Everything',video:'Videos',audio:'Audios',frames:'Pins'};
  const items=LIB.filter(it=>{
    if(!isType(it))return false;
    if(PLAT!=='all'&&it.platform!==PLAT)return false;
    if(Q&&!(it.name||'').toLowerCase().includes(Q))return false;
    return true}).sort(SORTCMP[SORT]||SORTCMP.new);
  const typeItems=LIB.filter(isType);
  const totalSize=typeItems.reduce((a,b)=>a+b.size,0);
  $('head').textContent=names[FILT]||'Everything';
  $('subhead').textContent=FILT==='all'
    ? `${typeItems.length} item${typeItems.length===1?'':'s'} · ${fmtMB(totalSize)}`
    : `${typeItems.length} ${names[FILT].toLowerCase()} · ${fmtMB(totalSize)}`;
  const html=items.map((it,i)=>{
    const col=it.platform==='youtube'?'var(--pink)':it.platform==='instagram'?'var(--violet)':it.platform==='pinterest'?'var(--green)':'var(--sun)';
    const plat=it.platform==='youtube'?'YouTube':it.platform==='instagram'?'Instagram':it.platform==='pinterest'?'Pinterest':'File';
    const q=(it.height?' '+it.height+'p':'');
    const ext=(it.ext||'').toUpperCase();
    const fresh=it.ts&&(Date.now()/1000-it.ts<21600);
    const dur=it.duration?fmtT(it.duration):'';
    /* decorative shapes vary by index */
    const shapes=[
      `<span class="shape" style="left:-40px;bottom:-60px;width:170px;height:170px;border-radius:50%;background:var(--pink)"></span><span class="shape" style="right:24px;top:22px;width:76px;height:76px;border-radius:16px;background:var(--sun);transform:rotate(8deg)"></span>`,
      `<span class="shape" style="left:26px;top:24px;width:84px;height:84px;border-radius:50%;background:var(--sun)"></span><span class="shape" style="right:-30px;bottom:-40px;width:150px;height:150px;border-radius:26px;background:var(--green);transform:rotate(-10deg)"></span>`,
      `<span class="shape" style="left:-30px;top:-40px;width:150px;height:150px;border-radius:50%;background:var(--violet)"></span><span class="shape" style="right:28px;bottom:26px;width:80px;height:80px;border-radius:50%;background:var(--pink)"></span>`
    ][i%3];
    const light=(it.platform==='pinterest');
    return `<a class="gcard" href="/api/file/${it.id}" title="Save file">
      <div class="gthumb" style="background:${col};color:${light?'var(--ink)':'#fff'}">
        ${it.thumb?`<img src="${it.thumb}" alt="">`:shapes}
        <span class="gplay" style="color:var(--ink)"><svg class="ic" style="width:22px;height:22px"><use href="#i-play"/></svg></span>
        ${dur?`<span class="gdur">${dur}</span>`:''}
      </div>
      <div class="gbody">
        <div class="gname">${esc(it.name)}</div>
        <div class="gmeta"><span>${plat} · ${ext}${q} · ${fmtMB(it.size)}</span>${fresh?'<span class="badge-new">NEW</span>':''}</div>
      </div>
    </a>`}).join('');
  $('grid').innerHTML=html;
  $('empty').style.display=items.length?'none':'';
  if(!items.length)$('empty').textContent=LIB.length?'Nothing matches this filter.':'Nothing here yet. Paste a link and your clips land here.';
}
function setType(f){
  FILT=f;
  $$('.side .trow[data-f]').forEach(x=>x.classList.toggle('on',x.dataset.f===f));
  $$('#fchips .fchip[data-t]').forEach(x=>x.classList.toggle('on',x.dataset.t===f));
  render()}
$$('.side .trow[data-f]').forEach(b=>b.onclick=()=>setType(b.dataset.f));
$$('#fchips .fchip[data-t]').forEach(b=>b.onclick=()=>setType(b.dataset.t));
$$('#fchips .fchip[data-p]').forEach(b=>b.onclick=()=>{PLAT=b.dataset.p;
  $$('#fchips .fchip[data-p]').forEach(x=>x.classList.toggle('on',x===b));render()});
$('sortsel').onchange=()=>{SORT=$('sortsel').value;render()};
$('q').addEventListener('input',()=>{Q=$('q').value.trim().toLowerCase();render()});

/* ---------------- downloading banner ---------------- */
async function pollJobs(){
  try{const d=await(await fetch('/api/jobs')).json();
  const act=d.jobs.find(j=>['queued','downloading','processing'].includes(j.status));
  if(!act){$('dlbar').classList.remove('on');return}
  $('dlbar').classList.add('on');
  $('dltitle').textContent=act.title||act.url||'Downloading…';
  const p=(act.url||'').toLowerCase();
  const plat=p.includes('pinterest')||p.includes('pin.it')?'Pinterest':p.includes('instagram')?'Instagram':(p.includes('youtube')||p.includes('youtu.be'))?'YouTube':'Video';
  $('dlmeta').textContent=`${plat} · ${act.mode==='audio'?'MP3':act.mode==='image'?'JPG':'MP4'}${act.height?' '+act.height+'p':''} · ${act.status==='processing'?'Joining video and audio':act.status==='queued'?'Waiting':'Downloading'}`;
  let pct=act.percent||0,speedTxt='';
  try{const pr=await(await fetch('/api/progress/'+act.job_id)).json();
    const dl=pr.downloaded||0,tot=pr.total||0;
    if(tot&&dl){const rem=(tot-dl);
      pct=pr.percent||pct;
      if(act._last&&dl>act._last.b){const dt=(Date.now()-act._last.t)/1000;if(dt>.5)act._last.speed=(dl-act._last.b)/dt}
      act._last={t:Date.now(),b:dl,speed:act._last?act._last.speed:0};
      if(act._last.speed>0){const eta=rem/act._last.speed;
        speedTxt=` · ${fmtMB(act._last.speed)}/s · ${eta<60?Math.max(1,Math.round(eta))+' s left':Math.round(eta/60)+' min left'}`}
    }}catch(e){}
  $('dlfill').style.width=pct+'%';
  $('dlpct').textContent=Math.round(pct)+'%';
  if(speedTxt)$('dlmeta').textContent+=speedTxt;
  }catch(e){$('dlbar').classList.remove('on')}}
setInterval(pollJobs,1200);pollJobs();

/* ---------------- fetch modal ---------------- */
function openModal(){$('ovl').classList.add('on');setTimeout(()=>$('murl').focus(),60)}
function closeModal(){ $('ovl').classList.remove('on');clearInterval(POLL);POLL=null;
  $('mform').style.display='';$('mready').style.display='none';$('msaving').style.display='none';
  $('murl').value='';$('mmsg').textContent='';$('mmsg').className='msg'}
$('newdl').onclick=e=>{e.preventDefault();openModal()};
$('mclose').onclick=closeModal;
$('ovl').onclick=e=>{if(e.target===$('ovl'))closeModal()};
document.addEventListener('keydown',e=>{if(e.key==='Escape')closeModal()});

async function doFetch(){
  const url=$('murl').value.trim();const m=$('mmsg');m.className='msg';m.textContent='Fetching…';$('mgo').disabled=true;
  try{const info=await post('/api/info',{url});
    INFO=info;CUR_URL=url;MODE=((INFO.platform||'')==='pinterest'&&(INFO.modes||[]).includes('image'))?'image':((INFO.modes||['video']).includes('video')?'video':'image');SEL_H='';$('mrmsg').textContent='';
    m.textContent='';renderReady();$('mform').style.display='none';$('mready').style.display=''}
  catch(e){m.className='msg err';m.textContent=e.message}
  $('mgo').disabled=false}
$('mgo').onclick=doFetch;
$('murl').addEventListener('keydown',e=>{if(e.key==='Enter')doFetch()});

/* ---------------- settings modal ---------------- */
async function loadSettings(){
  try{const s=await(await fetch('/api/settings')).json();
  $('setYtdlp').textContent=s.ytdlp;
  const f=$('setFfmpeg');f.textContent=s.ffmpeg?'installed':'missing';f.className='tag'+(s.ffmpeg?'':' off');
  const c=$('setCookies');c.textContent=s.cookies_set?'set':'not set';c.className='tag'+(s.cookies_set?'':' off');
  $('setDir').textContent=s.download_dir;
  $('setSize').textContent=fmtMB(s.size)}
  catch(e){}}
function openSettings(){$('setovl').classList.add('on');loadSettings()}
function closeSettings(){$('setovl').classList.remove('on')}
$('setbtn').onclick=openSettings;
$('setclose').onclick=closeSettings;
$('setovl').onclick=e=>{if(e.target===$('setovl'))closeSettings()};
document.addEventListener('keydown',e=>{if(e.key==='Escape')closeSettings()});

function renderReady(){
  const p=INFO.platform||'';
  $('mpbadge').textContent=PLATFORM[p]||'Video';
  $('mptitle').textContent=INFO.title||'Untitled';
  const bits=[];
  if(INFO.uploader)bits.push('@'+INFO.uploader);
  if(INFO.width&&INFO.height)bits.push(INFO.width+' x '+INFO.height);
  if(INFO.fps)bits.push(Math.round(INFO.fps)+' fps');
  if(!INFO.width&&INFO.duration)bits.push(fmtT(INFO.duration));
  if(INFO.image_count)bits.push(INFO.image_count+(INFO.image_count===1?' photo':' photos'));
  $('mpmeta').textContent=bits.join(' · ');
  $('mpdur').textContent=fmtT(INFO.duration);
  const img=$('mpthumb');
  if(INFO.thumbnail){img.src=INFO.thumbnail;img.style.display='';['mshape1','mshape2','mshape3'].forEach(i=>$(i).style.display='none')}
  else{img.style.display='none';['mshape1','mshape2','mshape3'].forEach(i=>$(i).style.display='')}
  buildQ();updateSeg();updateSize();loadCollSelect();
}
function buildQ(){
  const heights=INFO.heights||[];
  let cand=[1080,720,480].filter(h=>heights.includes(h));
  if(!cand.length)cand=heights.slice(0,3);
  if(!SEL_H)SEL_H=cand.includes(1080)?'1080':(cand.length?String(cand[0]):'');
  $('mqchips').innerHTML=cand.map(h=>`<button class="qchip" data-h="${h}">${h}p</button>`).join('')
    +`<button class="qchip" data-h="">Best</button>`;
  $$('#mqchips .qchip').forEach(b=>b.onclick=()=>{SEL_H=b.dataset.h;
    $$('#mqchips .qchip').forEach(x=>x.classList.toggle('on',x===b));updateSize()});
  $$('#mqchips .qchip').forEach(x=>x.classList.toggle('on',x.dataset.h===String(SEL_H)));
}
function updateSeg(){
  const modes=INFO.modes||['video','audio'];
  $('mmv').style.display=(modes.includes('video')||MODE==='video')?'':'none';
  $('mma').style.display=(modes.includes('audio')||MODE==='audio')?'':'none';
  $('mmi').style.display=(modes.includes('image')||MODE==='image')?'':'none';
  $('mmv').classList.toggle('on',MODE==='video');
  $('mma').classList.toggle('on',MODE==='audio');
  $('mmi').classList.toggle('on',MODE==='image');
  $('mqblock').style.display=MODE==='video'?'':'none';
  const sv=$('mcoll');
  if(sv&&[...sv.options].some(o=>o.value===MODE))sv.value=MODE; // Save-to follows the seg
}
$('mmv').onclick=()=>{MODE='video';updateSeg();updateSize()};
$('mma').onclick=()=>{MODE='audio';updateSeg();updateSize()};
$('mmi').onclick=()=>{MODE='image';updateSeg();updateSize()};
function updateSize(){
  let label='Download';
  const S=INFO.sizes||{};
  if(MODE==='image'){
    if(INFO.image_count>1)label='Download · '+INFO.image_count+' images';
  }else if(MODE==='audio'){if(INFO.audio_size)label='Download · about '+fmtMB(INFO.audio_size)}
  else{let v=S[String(SEL_H)]||0;
    if(!v){const nums=Object.values(S);v=nums.length?Math.max(...nums):0}
    if(v){const tot=v+(INFO.audio_size||0);label='Download · about '+fmtMB(tot)}}
  $('mdl').innerHTML=`<svg class="ic" style="width:17px;height:17px"><use href="#i-dl"/></svg> ${label}`;
}
function loadCollSelect(){
  // Save-to always lists Videos / Audios / Frames, like the library filters.
  // A link that can't supply one of them still offers it: Frames falls back
  // to the video's own frame, so nothing is ever missing from this menu.
  const opts=[['video','Videos'],['audio','Audios'],['image','Frames']];
  if(!opts.some(([m])=>m===MODE))MODE=opts[0][0];
  $('mcoll').innerHTML=opts.map(([m,l])=>
    `<option value="${m}"${m===MODE?' selected':''}>${l}</option>`).join('');
}
$('mcoll').onchange=()=>{MODE=$('mcoll').value;updateSeg();updateSize()};
$('mdl').onclick=async()=>{
  $('mdl').disabled=true;$('mrmsg').textContent='';
  try{const {job_id}=await post('/api/download',{url:CUR_URL,mode:MODE,height:MODE==='image'?null:SEL_H,collection:COLL||'Unsorted'});
    JOB=job_id;startSaving()}
  catch(e){$('mrmsg').textContent=e.message}
  $('mdl').disabled=false};

/* ---------------- saving ---------------- */
function setRow(n,state,text){const el=$('mck'+n);el.className='ck st-'+state;
  if(text!==undefined)$('mck'+n+'s').textContent=text}
function startSaving(){
  const p=INFO.platform||'';
  $('mstitle').textContent=INFO.title||'Untitled';
  const both=MODE==='video'&&INFO&&INFO.image_count>0; // mixed carousel: clip + photo slides
  $('msmeta').textContent=`${PLATFORM[p]||'Video'} · ${MODE==='audio'?'MP3':MODE==='image'?'JPG':both?'MP4 + JPG':'MP4'}${MODE==='video'&&SEL_H?' '+SEL_H+'p':''}`;
  $('mck2l').textContent=MODE==='audio'?'Downloading audio':MODE==='image'?'Downloading images':'Downloading video';
  $('mck3l').textContent=MODE==='audio'?'Converting to MP3':MODE==='image'?'Adding to library':both?'Saving video + photos':'Joining video and audio';
  $('mck4l').textContent='Saved to '+(COLL||'Unsorted');
  setRow(2,'next','Next');setRow(3,'next','Next');setRow(4,'last','Last');
  $('mpct').textContent='0';$('mfill').style.width='0%';$('mbytes').textContent='0 MB of —';$('meta').textContent='';
  $('merrcard').style.display='none';
  $('msavebtn').style.display='none';$('mkeepbtn').style.display='';
  $('mkeepbtn').textContent='Keep going in the background →';
  $('mready').style.display='none';$('msaving').style.display='';
  let last={t:0,b:0,speed:0},ticks=0;
  clearInterval(POLL);
  POLL=setInterval(async()=>{
    let j;try{j=await(await fetch('/api/progress/'+JOB)).json()}catch(e){return}
    $('mpct').textContent=Math.round(j.percent||0);
    $('mfill').style.width=(j.percent||0)+'%';
    const dl=j.downloaded||0,tot=j.total||0;
    if(tot)$('mbytes').textContent=fmtMB(dl)+' of '+fmtMB(tot);
    const now=Date.now();
    if(last.t&&dl>last.b){const dt=(now-last.t)/1000;if(dt>.5)last.speed=(dl-last.b)/dt}
    if(dl)last={t:now,b:dl,speed:last.speed};
    if(last.speed>0&&tot&&dl<tot){const eta=(tot-dl)/last.speed;
      $('meta').textContent=fmtMB(last.speed)+'/s · '+(eta<60?Math.max(1,Math.round(eta))+' s':Math.round(eta/60)+' min')+' left'}
    if(j.status==='queued')setRow(2,'next','Waiting');
    if(j.status==='downloading'){setRow(2,'now','Now');setRow(3,'next','Next');setRow(4,'last','Last')}
    if(j.status==='processing'){setRow(2,'done','Done');setRow(3,'now','Now');setRow(4,'last','Last')}
    if(j.status==='done'){setRow(2,'done','Done');setRow(3,'done','Done');setRow(4,'done','Done');
      clearInterval(POLL);POLL=null;
      $('mfill').style.width='100%';$('mpct').textContent='100';
      $('msavebtn').href='/api/file/'+JOB;$('msavebtn').style.display='';
      $('mkeepbtn').textContent='Back to library →';
      loadLib()}
    if(j.status==='error'){clearInterval(POLL);POLL=null;
      const e=$('merrcard');e.style.display='';e.textContent=j.error||'Something went wrong.';
      setRow(2,'next','Failed');$('mkeepbtn').textContent='Back to library →'}
  },800);
}
$('mkeepbtn').onclick=()=>{clearInterval(POLL);POLL=null;closeModal();loadLib()};

/* ---------------- boot ---------------- */
loadLib();
const params=new URLSearchParams(location.search);
const pend=sessionStorage.getItem('rs_pending');
if(pend){sessionStorage.removeItem('rs_pending');
  try{const {url,info}=JSON.parse(pend);INFO=info;CUR_URL=url;
    MODE=((INFO.platform||'')==='pinterest'&&(INFO.modes||[]).includes('image'))?'image':((INFO.modes||['video']).includes('video')?'video':'image');SEL_H='';
    openModal();renderReady();$('mform').style.display='none';$('mready').style.display=''}
  catch(e){openModal()}}
else if(params.get('new')==='1')openModal();
</script></body></html>"""



MOBILE_RE = re.compile(
    r"ip(hone|od)|android.+mobile|windows phone|iemobile|opera mini|blackberry|webos",
    re.I,
)


def _wants_app():
    """Phone -> app UI, PC/tablet -> website UI. ?ui=app / ?ui=web overrides."""
    ui = request.args.get("ui")
    if ui == "app":
        return True
    if ui == "web":
        return False
    ua = request.headers.get("User-Agent", "")
    return bool(MOBILE_RE.search(ua))


def base_url():
    """Absolute origin of this request — https://host behind Render's proxy."""
    return request.url_root.rstrip("/")


# ---------------------------------------------------------------- seo
@app.get("/robots.txt")
def robots_txt():
    body = (
        "User-agent: *\n"
        "Allow: /\n"
        "Disallow: /api/\n"
        "Disallow: /app\n\n"
        f"Sitemap: {base_url()}/sitemap.xml\n"
    )
    return Response(body, mimetype="text/plain")


@app.get("/sitemap.xml")
def sitemap_xml():
    urls = [
        ("/", "daily", "1.0"),
        ("/library", "weekly", "0.8"),
    ]
    rows = []
    for path, freq, pri in urls:
        rows.append(
            "  <url><loc>%s%s</loc><changefreq>%s</changefreq>"
            "<priority>%s</priority></url>" % (base_url(), path, freq, pri)
        )
    xml = ('<?xml version="1.0" encoding="UTF-8"?>\n'
           '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
           + "\n".join(rows) + "\n</urlset>\n")
    return Response(xml, mimetype="application/xml")


@app.get("/favicon.ico")
def favicon():
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "favicon.ico")
    if not os.path.exists(path):
        abort(404)
    return send_file(path, mimetype="image/x-icon")


@app.get("/og-image.png")
def og_image():
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "og-image.png")
    if not os.path.exists(path):
        abort(404)
    resp = send_file(path, mimetype="image/png")
    resp.headers["Cache-Control"] = "public, max-age=86400"
    return resp


def render_page(page, status=200):
    """Fill the {{BASE}} placeholders (canonical/OG/sitemap URLs) and serve."""
    html = page.replace("{{BASE}}", base_url())
    return Response(html, status=status, mimetype="text/html",
                    headers={"Vary": "User-Agent"})


@app.get("/")
def index():
    if _wants_app():
        # Phones get the app UI, computers get the landing page. Tell crawlers
        # the body varies by device so the two aren't seen as one thin page.
        return render_page(PAGE_APP)
    return render_page(PAGE_LANDING)


@app.get("/app")
def app_page():
    return render_page(PAGE_APP)


@app.get("/library")
def library_page():
    return render_page(PAGE_LIBRARY)


if __name__ == "__main__":
    # Bound to localhost only: this is a personal tool, not a public server.
    app.run(host="127.0.0.1", port=5000, debug=False)
