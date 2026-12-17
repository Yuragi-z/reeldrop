"""
Reel & Video Saver - a small local app for downloading videos/reels/audio
from YouTube, Instagram and Pinterest using yt-dlp.

Run:  python app.py   then open http://127.0.0.1:5000  (landing page)
                                     http://127.0.0.1:5000/app (the app UI)
Needs: Python 3.9+, ffmpeg installed (for merging video+audio and MP3).

Only download content you own, have permission to use, or that is
licensed for reuse. Respect each platform's terms and creators' rights.
"""
import http.cookiejar
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import uuid
import urllib.parse
import urllib.request
from urllib.parse import urlparse

# Windows consoles use cp1252 — a title with an emoji (or an error message
# containing one) would otherwise crash a request with UnicodeEncodeError.
if os.name == "nt":
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

from flask import Flask, jsonify, request, send_file, abort, Response, session
import yt_dlp

# Optional: instaloader for Instagram (works without cookies for public content)
try:
    import instaloader
    HAS_INSTALOADER = True
except ImportError:
    HAS_INSTALOADER = False

app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY", os.urandom(24).hex())


def get_user_id():
    """Get or create a unique user ID for library isolation."""
    if "user_id" not in session:
        session["user_id"] = uuid.uuid4().hex[:16]
    return session["user_id"]
DOWNLOAD_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "downloads")
os.makedirs(DOWNLOAD_DIR, exist_ok=True)
INDEX_FILE = os.path.join(DOWNLOAD_DIR, "index.json")
INDEX_LOCK = threading.Lock()
SEED_COLLECTIONS = ["Motion refs", "B-roll", "Sound and music", "Unsorted"]
for _c in SEED_COLLECTIONS:
    os.makedirs(os.path.join(DOWNLOAD_DIR, _c), exist_ok=True)

# Optional: cookies for platforms that block server IPs (YouTube
# bot-check, Pinterest login wall). COOKIES_FILE is a path to a cookies.txt;
# on Render there is no file to point at, so COOKIES_TXT takes the file's
# CONTENTS (pasted into the env var) and we write it out at boot.
# Both Netscape text and JSON exports (EditThisCookie etc.) are accepted.
COOKIES_FILE = os.environ.get("COOKIES_FILE", "")
COOKIES_SOURCE = "path" if COOKIES_FILE else ""


def _write_cookies_txt(content):
    """Turn pasted cookie data into a real cookies.txt on disk.
    Returns the path, or "" if it can't be parsed."""
    text = content.replace("\ufeff", "").strip()
    if "\n" not in text and "\\n" in text:
        text = text.replace("\\n", "\n").strip()
    if "\t" not in text and "\\t" in text:
        text = text.replace("\\t", "\t")
    if not text:
        return ""
    rows = []
    if text[:1] in "[{":
        # JSON export (EditThisCookie etc.) — convert to Netscape lines.
        try:
            for r in json.loads(text):
                dom = str(r.get("domain") or "")
                if not dom or not r.get("name"):
                    continue
                rows.append("\t".join([
                    dom, "TRUE" if dom.startswith(".") else "FALSE",
                    str(r.get("path") or "/"),
                    "TRUE" if r.get("secure") else "FALSE",
                    str(int(r.get("expirationDate") or 0)),
                    str(r.get("name")), str(r.get("value") or ""),
                ]))
        except Exception as ex:
            print("COOKIES_TXT looks like JSON but failed to parse:", ex)
            return ""
    else:
        rows = [ln for ln in text.splitlines()
                if ln.strip() and not ln.lstrip().startswith("#")]
    if not rows:
        return ""
    path = os.path.join(tempfile.gettempdir(), "reeldrop-cookies.txt")
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write("# Netscape HTTP Cookie File\n" + "\n".join(rows) + "\n")
    return path


if not COOKIES_FILE and os.environ.get("COOKIES_TXT", "").strip():
    try:
        COOKIES_FILE = _write_cookies_txt(os.environ["COOKIES_TXT"])
        COOKIES_SOURCE = "env-content" if COOKIES_FILE else "env-error"
    except Exception as ex:
        print("COOKIES_TXT could not be used:", ex)
        COOKIES_SOURCE = "env-error"


def _cookie_header(host):
    """Netscape cookies.txt -> "name=value; name2=value2" for requests to
    host, so the plain-urllib fetches (Pinterest JSON, page fallbacks) send
    the logged-in session too. Empty string when no cookies are configured."""
    if not (COOKIES_FILE and os.path.exists(COOKIES_FILE)):
        return ""
    try:
        jar = http.cookiejar.MozillaCookieJar(COOKIES_FILE)
        jar.load(ignore_discard=True, ignore_expires=True)
    except Exception:
        return ""
    host = (host or "").lower()
    out = []
    for c in jar:
        dom = (c.domain or "").lstrip(".").lower()
        if dom and (host == dom or host.endswith("." + dom)):
            out.append(f"{c.name}={c.value}")
    return "; ".join(out)

jobs = {}  # job_id -> dict(status, percent, filename, error, title)


def allowed(url: str) -> bool:
    """Allow any http/https URL - user can download from any website."""
    try:
        p = urlparse(url)
    except Exception:
        return False
    return p.scheme in ("http", "https") and bool(p.hostname)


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


# YouTube player-client variants. Server IPs (Render) often get
# "Sign in to confirm you're not a bot" from the web player — the tv and
# visionos clients usually avoid that, so we try several in order.
# Every client here was verified to return formats with yt-dlp 2026.12.06
# under this app's format string; the old android/tv/ios picks now fail
# ("Requested format is not available" / "The page needs to be reloaded").
_YT_CLIENT_VARIANTS = (
    ("default",),
    ("tv_embedded",),
    ("tv_samsung",),
    ("visionos",),
    ("web_embedded",),
    ("mweb",),
    ("android_vr",),
)

BROWSERS = ("chrome", "firefox", "edge", "brave", "opera", "safari")


def _browser_profiles_exist():
    """True if an installed browser profile might exist on this machine.
    On a server (Render Linux) there are none — skip cookie attempts so we
    don't waste time or spam logs with 'could not find cookies database'."""
    home = os.path.expanduser("~")
    if os.name == "nt":
        la = os.environ.get("LOCALAPPDATA", "")
        ro = os.environ.get("APPDATA", "")
        candidates = [
            os.path.join(la, "Google", "Chrome", "User Data"),
            os.path.join(la, "Google", "Chrome SxS", "User Data"),
            os.path.join(la, "Microsoft", "Edge", "User Data"),
            os.path.join(la, "BraveSoftware", "Brave-Browser", "User Data"),
            os.path.join(ro, "Mozilla", "Firefox", "Profiles"),
            os.path.join(ro, "Opera Software", "Opera Stable"),
        ]
    elif sys.platform == "darwin":
        candidates = [
            os.path.join(home, "Library", "Application Support", "Google", "Chrome"),
            os.path.join(home, "Library", "Application Support", "Firefox"),
            os.path.join(home, "Library", "Application Support", "Microsoft Edge"),
            os.path.join(home, "Library", "Application Support", "BraveSoftware", "Brave-Browser"),
            os.path.join(home, "Library", "Application Support", "Opera"),
        ]
    else:  # linux (incl. Render)
        candidates = [
            os.path.join(home, ".config", "google-chrome"),
            os.path.join(home, ".config", "chromium"),
            os.path.join(home, ".config", "microsoft-edge"),
            os.path.join(home, ".config", "BraveSoftware", "Brave-Browser"),
            os.path.join(home, ".mozilla", "firefox"),
            os.path.join(home, ".config", "opera"),
        ]
    return any(os.path.isdir(p) for p in candidates)


def base_opts(browser="chrome", variant=0):
    opts = {
        "quiet": True, "no_warnings": True, "noplaylist": True,
        # yt-dlp needs a JS runtime (deno/node) to use YouTube's
        # tv_samsung/web clients; without one only the jsless visionos
        # client is used and server IPs get "Sign in to confirm you're
        # not a bot". Whichever runtime exists on this machine is picked up.
        "js_runtimes": {"deno": {}, "node": {}},
        # Challenge-solver scripts: the yt-dlp-ejs pip package when it
        # matches, otherwise downloaded from the yt-dlp/ejs GitHub release
        # that matches this yt-dlp version.
        "remote_components": ("ejs:github",),
        "extractor_args": {"youtube": {
            "player_client": list(_YT_CLIENT_VARIANTS[variant % len(_YT_CLIENT_VARIANTS)]),
        }},
    }
    if COOKIES_FILE and os.path.exists(COOKIES_FILE):
        opts["cookiefile"] = COOKIES_FILE
    elif browser:
        opts["cookiesfrombrowser"] = (browser, None, None, None)
    return opts


# Errors that describe the content itself (private, blocked, rate-limited) —
# these are the ones worth reporting if every attempt fails.
_CONTENT_ERR_KEYS = (
    "empty media response", "no video formats", "private", "sign in",
    "login", "rate-limit", "rate limit", "unavailable", "not available",
    "removed", "confirm your age", "not a bot", "checkpoint",
)


def _attempt_factories(ydl_opts_factory, platform):
    """Build the ordered list of extraction attempts for a platform.
    factory(browser, variant) -> opts. browser=None means no browser cookies."""
    # If a cookies.txt is configured it applies to every attempt anyway,
    # so don't bother trying each browser as well.
    use_browser_cookies = _browser_profiles_exist() and not (
        COOKIES_FILE and os.path.exists(COOKIES_FILE))
    variants = len(_YT_CLIENT_VARIANTS) if platform == "youtube" else 1
    no_cookie = [lambda v=v: ydl_opts_factory(None, v) for v in range(variants)]
    cookie = []
    if use_browser_cookies:
        cookie = [lambda b=b: ydl_opts_factory(b, 0) for b in BROWSERS]
    if platform == "youtube":
        # Browser cookies are the usual cause of YouTube's
        # "sign in to confirm" — try cookie-less first, cookies last.
        return no_cookie + cookie
    # Instagram/Pinterest: a logged-in session avoids anonymous rate-limits,
    # so try cookies first, then anonymous.
    return cookie + no_cookie


def _is_botcheck(e):
    """True if the error looks like YouTube's transient server-IP bot check."""
    low = str(e).lower()
    return ("sign in to confirm" in low or "not a bot" in low
            or "page needs to be reloaded" in low)


def extract_with_fallback(ydl_opts_factory, url, download, platform="",
                          rounds=None):
    """Try every extraction strategy and return the first success.
    Never aborts on the first content error — a later attempt may succeed
    (e.g. YouTube bot-check with cookies, then works without them).
    YouTube bot-checks are usually transient: if every attempt hits one,
    wait and run the whole list again (20s, then 40s) before giving up.
    If everything fails, raise the most meaningful error."""
    if rounds is None:
        rounds = 3 if platform == "youtube" else 1
    attempts = _attempt_factories(ydl_opts_factory, platform)
    errors = []
    for rnd in range(rounds):
        if rnd:
            time.sleep(20 * rnd)
        errors = []
        for make in attempts:
            try:
                with yt_dlp.YoutubeDL(make()) as ydl:
                    return ydl.extract_info(url, download=download)
            except Exception as e:
                errors.append(e)
                continue
        # Only a bot-check is worth waiting out — content errors
        # (private, removed, age-restricted) will fail again next round.
        if not (platform == "youtube" and any(_is_botcheck(e) for e in errors)):
            break
    if not errors:
        raise RuntimeError("Extraction failed.")
    content = [e for e in errors if any(k in str(e).lower() for k in _CONTENT_ERR_KEYS)]
    raise (content[-1] if content else errors[-1])


def instagram_opts(browser="chrome", variant=0):
    """Special options for Instagram - handles carousels, reels, stories."""
    opts = base_opts(browser, variant)
    opts.update({
        "noplaylist": False,  # Instagram carousels are playlists
        "extract_flat": False,
    })
    return opts


def pinterest_opts(browser="chrome", variant=0):
    """Special options for Pinterest."""
    opts = base_opts(browser, variant)
    opts.update({
        "extractor_args": {"pinterest": {"quality": "best"}},
    })
    return opts


def platform_opts(platform, browser="chrome", variant=0):
    """Return the right opts for a platform."""
    if platform == "instagram":
        return instagram_opts(browser, variant)
    if platform == "pinterest":
        return pinterest_opts(browser, variant)
    return base_opts(browser, variant)


# ---------------------------------------------------------------- library index
def index_read() -> list:
    try:
        with open(INDEX_FILE, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, list) else []
    except Exception:
        return []


def index_add(rec: dict, user_id=None):
    # NOTE: never call get_user_id() here — run_job executes in a background
    # thread with no Flask request context, so session is unavailable.
    # The caller (inside a request) must pass the user_id explicitly.
    try:
        with INDEX_LOCK:
            data = index_read()
            rec["user_id"] = user_id or ""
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
    msg = msg.replace("ERROR: ", "")
    low = msg.lower()
    # Instagram anonymous rate-limit (per-IP, resets after a while)
    if "rate-limit" in low or "rate limit" in low or "exceeded the rate" in low:
        return ("Instagram is rate-limiting anonymous downloads from this "
                "server right now. Wait a few minutes and retry — public "
                "reels do work. For reliable access paste your cookies.txt "
                "into the COOKIES_TXT env var.")
    # YouTube bot-check from a server IP
    if "sign in to confirm" in low or "not a bot" in low \
            or "page needs to be reloaded" in low:
        if "youtube" in low or "[youtube]" in low:
            return ("YouTube is bot-checking this server's IP — it already "
                    "retried for about a minute. Fix: export a cookies.txt "
                    "from your logged-in browser and paste its contents into "
                    "the COOKIES_TXT env var (steps in Settings).")
        return "This content requires login. Only public content can be downloaded."
    # Pinterest demands a login from server IPs (redirect to /login)
    if "pinterest" in low and ("/login" in low or "unsupported url" in low):
        return ("Pinterest is demanding a login from this server's IP. "
                "Paste your cookies.txt into the COOKIES_TXT env var "
                "(steps in Settings) — that fixes it.")
    # Provide helpful messages for common errors
    if "empty media response" in msg or "No video formats found" in msg:
        if "instagram" in low:
            return ("Instagram requires login cookies to download. "
                    "Paste your cookies.txt into the COOKIES_TXT env var, "
                    "or try a public reel/video instead of a carousel.")
        elif "pinterest" in low:
            return ("This Pinterest pin has no video (it's an image pin). "
                    "It will download as frames — press Download.")
        return "No video found. The content may be private, an image-only post, or unavailable."
    if "Private video" in msg or "Login required" in msg:
        return "This content is private. Only public content can be downloaded."
    if "Video unavailable" in msg:
        return "This video is unavailable or has been removed."
    if "DPAPI" in msg or "Could not copy" in msg or "cookiesfrombrowser" in msg:
        return ("Could not read browser cookies. "
                "Export cookies manually to a cookies.txt file and set COOKIES_FILE.")
    return msg[:300]


def fetch_image_fallback(url, out_dir):
    """Fallback: download image directly from Pinterest/Instagram page HTML."""
    import urllib.request
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                      "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    }
    ch = _cookie_header(urllib.parse.urlparse(url).hostname or "")
    if ch:
        headers["Cookie"] = ch
    req = urllib.request.Request(url, headers=headers)
    resp = urllib.request.urlopen(req, timeout=30)
    html = resp.read().decode("utf-8", errors="ignore")

    # Multi-slide content that we can only grab one image from would be a
    # silent lie — the user asked for every slide (and the reel). Fail with
    # an actionable message instead of returning one picture as "done".
    if "instagram.com" in url and re.search(
            r'"edge_sidecar_to_children"|"GraphSidecar"|"carousel_media"',
            html):
        raise RuntimeError(
            "This Instagram post is a carousel with multiple slides, but only "
            "one image was reachable — Instagram is rate-limiting this "
            "server. Wait a few minutes and retry, or paste your login "
            "cookies into the COOKIES_TXT env var for reliable access.")
    if "pinterest." in url and re.search(
            r'"carousel_slots"|"carousel_data"', html):
        raise RuntimeError(
            "This pin has multiple slides, but only one image was reachable. "
            "Retry in a minute — if it keeps failing, the pin may be "
            "login-only.")

    candidates = []
    m = re.findall(r'property="og:image"[^>]*content="([^"]+)"', html)
    candidates += m
    m = re.findall(r'https://i\.pinimg\.com/[^"\s]+\.(?:jpg|jpeg|png|webp)[^"\s]*', html)
    candidates += m
    m = re.findall(r'https://[^"\s]*cdninstagram[^"\s]*\.(?:jpg|jpeg|png|webp)[^"\s]*', html)
    candidates += m
    m = re.findall(r'"display_url"\s*:\s*"([^"]+\.(?:jpg|jpeg|png|webp)[^"]*)"', html)
    candidates += m
    m = re.findall(r'"url"\s*:\s*"(https://[^"]+\.(?:jpg|jpeg|png|webp)[^"]*)"', html)
    candidates += m

    good = []
    for c in candidates:
        c = c.replace("\\u002F", "/").replace("\\/", "/")
        if any(x in c.lower() for x in ("logo", "icon", "favicon", "sprite", "avatar", "profile")):
            continue
        if "144x144" in c or "32x32" in c or "48x48" in c or "150x150" in c:
            continue
        good.append(c)

    if not good:
        raise RuntimeError("Could not find an image URL on this page.")

    # Try to download the largest image by trying each candidate
    # and keeping the biggest file
    best_path = None
    best_size = 0
    best_fn = None
    tried = set()
    for img_url in good[:8]:  # try up to 8 candidates
        if img_url in tried:
            continue
        tried.add(img_url)
        ext = "jpg"
        for e in ("png", "webp", "jpeg"):
            if f".{e}" in img_url.lower():
                ext = e
                break
        filename = f"image.{ext}"
        path = os.path.join(out_dir, filename)
        try:
            img_req = urllib.request.Request(img_url, headers=headers)
            img_data = urllib.request.urlopen(img_req, timeout=20).read()
            if len(img_data) > best_size and len(img_data) > 1000:  # at least 1KB
                # Remove previous best if any (but not if it's the same path we're about to overwrite)
                if best_path and best_path != path and os.path.exists(best_path):
                    os.remove(best_path)
                with open(path, "wb") as f:
                    f.write(img_data)
                best_path = path
                best_size = len(img_data)
                best_fn = filename
            else:
                # Too small — only remove if it isn't the current best file
                if path != best_path and os.path.exists(path):
                    os.remove(path)
        except Exception:
            # Only clean up if this path isn't the current best
            if path != best_path and os.path.exists(path):
                os.remove(path)
            continue

    if not best_fn:
        raise RuntimeError("Could not download a valid image.")
    return best_fn


# ---------------------------------------------------------------------------
# Pinterest: yt-dlp only understands video pins; image pins and multi-image
# slides pins fail with "No video formats found". Pinterest's own PinResource
# JSON API (the same one yt-dlp uses for metadata) contains videos AND every
# carousel slide, so we parse it directly.
# ---------------------------------------------------------------------------

def _pin_id_of(url):
    m = re.search(r"/pin/(?:[\w-]+--)?(\d+)", url)
    if m:
        return m.group(1)
    # pin.it short link — the page contains the canonical pin URL
    if "pin.it" in url:
        hdrs = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                          "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"}
        # From a server IP pin.it may bounce to the login page — send the
        # Pinterest session (carried across the redirect) when available.
        ch = _cookie_header("pinterest.com")
        if ch:
            hdrs["Cookie"] = ch
        req = urllib.request.Request(url, headers=hdrs)
        resp = urllib.request.urlopen(req, timeout=25)
        body = resp.read().decode("utf-8", errors="ignore")
        # The pin ID survives even a login redirect: it sits URL-encoded
        # in ?next=%2Fpin%2F<id>... — check the raw and unquoted forms.
        final = resp.geturl()
        for candidate in (final, urllib.parse.unquote(final), body,
                          urllib.parse.unquote(body)):
            m = re.search(r"/pin/(?:[\w-]+--)?(\d+)", candidate)
            if m:
                return m.group(1)
    return None


def pinterest_pin_data(url):
    """Fetch the raw PinResource JSON for a pin URL (works anonymously)."""
    pin_id = _pin_id_of(url)
    if not pin_id:
        raise RuntimeError("Could not find the Pinterest pin ID.")
    query = urllib.parse.urlencode({"data": json.dumps({
        "options": {"field_set_key": "unauth_react_main_pin", "id": pin_id}})})
    hdrs = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                      "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
        "X-Pinterest-PWS-Handler": "www/[username].js",
        "Accept": "application/json",
    }
    # Server IPs get login-walled by Pinterest — attach the session cookie
    # (COOKIES_FILE / COOKIES_TXT) when configured.
    ch = _cookie_header("pinterest.com")
    if ch:
        hdrs["Cookie"] = ch
    req = urllib.request.Request(
        f"https://www.pinterest.com/resource/PinResource/get/?{query}",
        headers=hdrs)
    resp = urllib.request.urlopen(req, timeout=25)
    data = json.loads(resp.read().decode("utf-8", errors="ignore"))
    pin = (data.get("resource_response") or {}).get("data") or {}
    if not pin:
        raise RuntimeError("Pinterest returned no data for this pin.")
    return pin


def _best_image_url(images):
    """Pick the highest-quality URL from a Pinterest 'images' size map."""
    if not isinstance(images, dict):
        return None
    for key in ("orig", "originals", "736x", "564x", "474x"):
        v = images.get(key)
        if isinstance(v, dict) and v.get("url"):
            return v["url"]
    best, best_px = None, -1
    for v in images.values():
        if isinstance(v, dict) and v.get("url"):
            try:
                px = int(str(v.get("width") or 0))
            except (TypeError, ValueError):
                px = 0
            if px > best_px:
                best, best_px = v["url"], px
    return best


def _best_video_url(video_list):
    """Pick the largest non-HLS rendition from a Pinterest 'video_list'."""
    if not isinstance(video_list, dict):
        return None
    best = None
    for fmt in video_list.values():
        if not isinstance(fmt, dict):
            continue
        u = fmt.get("url")
        if not u or ".m3u8" in u:
            continue
        score = (int(fmt.get("height") or 0), int(fmt.get("width") or 0))
        if best is None or score > best[0]:
            best = (score, u)
    return best[1] if best else None


def pinterest_media(url):
    """Return {'videos': [urls], 'images': [slide urls], 'has_slides': bool,
    'title': str, 'thumb': url} for a pin — videos for video pins and every
    video slide of a mixed pin, all slides for carousel/story pins, the
    single image for image pins."""
    pin = pinterest_pin_data(url)
    title = (pin.get("title") or pin.get("grid_title")
             or pin.get("description") or "").strip() or "Pinterest pin"
    thumb = _best_image_url(pin.get("images") or {})

    videos = []
    video_lists = []
    vl = ((pin.get("videos") or {}).get("video_list"))
    if isinstance(vl, dict):
        video_lists.append(vl)
    pages = ((pin.get("story_pin_data") or {}).get("pages")) or []
    for page in pages:
        for block in ((page or {}).get("blocks") or []):
            inner = ((block or {}).get("video") or {}).get("video_list")
            if isinstance(inner, dict):
                video_lists.append(inner)
    for vl in video_lists:
        u = _best_video_url(vl)
        if u and u not in videos:
            videos.append(u)

    images = []
    slots = ((pin.get("carousel_data") or {}).get("carousel_slots")) or []
    for slot in slots:
        # A slide can be a video itself (mixed pin) — count it as video.
        sv = ((slot or {}).get("videos") or {}).get("video_list")
        if isinstance(sv, dict):
            u = _best_video_url(sv)
            if u and u not in videos:
                videos.append(u)
            continue
        u = _best_image_url((slot or {}).get("images") or {})
        if u:
            images.append(u)
    has_slides = bool(slots) or len(pages) > 1
    # Story/idea pins: every page is a slide — images for image pages
    # (video pages already contributed their video above).
    for page in pages:
        has_vid = bool((page or {}).get("video")) or any(
            (b or {}).get("video") for b in ((page or {}).get("blocks") or []))
        if has_vid:
            continue
        img = (page or {}).get("image")
        if isinstance(img, dict):
            u = _best_image_url(img.get("images") or {})
            if u:
                images.append(u)
    if not images and pin.get("images"):
        u = _best_image_url(pin["images"])
        if u:
            images.append(u)
    # de-dup, keep order
    images = list(dict.fromkeys(images))
    return {"videos": videos, "images": images, "has_slides": has_slides,
            "title": title, "thumb": thumb}


def _safe_filename(name, max_len=70):
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "", str(name or "pinterest")).strip()
    name = re.sub(r"\s+", " ", name).strip(" .")
    return (name or "pinterest")[:max_len]


def pinterest_direct_download(url, out_dir, mode, progress_cb=None):
    """Download a Pinterest pin straight from its JSON data: video pins as
    mp4 (mp3 for audio mode when ffmpeg exists), image/slides pins as ALL
    slides at original quality. Returns {'files': [...], 'title', 'thumb'}."""
    media = pinterest_media(url)
    files = []
    title = _safe_filename(media["title"])

    def tick(done, total_bytes=0):
        if progress_cb:
            progress_cb({"status": "downloading",
                         "downloaded_bytes": done, "total_bytes": total_bytes})

    def fetch_to(url_, path):
        hdrs = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                          "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
            "Referer": "https://www.pinterest.com/"}
        ch = _cookie_header(urllib.parse.urlparse(url_).hostname or "")
        if ch:
            hdrs["Cookie"] = ch
        req = urllib.request.Request(url_, headers=hdrs)
        with urllib.request.urlopen(req, timeout=60) as resp, open(path, "wb") as f:
            shutil.copyfileobj(resp, f)
        if os.path.getsize(path) < 1024:
            os.remove(path)
            raise RuntimeError("Downloaded file too small — rejected.")

    pin_id = _pin_id_of(url) or uuid.uuid4().hex[:8]

    # Video first: video pins, and every video slide of a mixed pin.
    if media["videos"]:
        n_vids = len(media["videos"])
        for vi, video_url in enumerate(media["videos"], 1):
            suffix = "" if n_vids == 1 else f" ({vi})"
            path = os.path.join(out_dir, f"{title} [{pin_id}]{suffix}.mp4")
            fetch_to(video_url, path)
            files.append(os.path.basename(path))
            if mode == "audio" and shutil.which("ffmpeg"):
                mp3 = os.path.splitext(path)[0] + ".mp3"
                import subprocess
                try:
                    subprocess.run(
                        ["ffmpeg", "-y", "-i", path, "-vn", "-c:a", "libmp3lame",
                         "-q:a", "2", mp3],
                        check=True, capture_output=True, timeout=300)
                    os.remove(path)
                    files[-1] = os.path.basename(mp3)
                except Exception:
                    pass  # keep the mp4
        # Audio mode is sound only; a plain video pin has no slides to add.
        if mode == "audio" or not media.get("has_slides"):
            if progress_cb:
                progress_cb({"status": "finished"})
            return {"files": files, "title": media["title"],
                    "thumb": media["thumb"]}

    # All-image pins, and every slide of a mixed (video + slides) pin.
    if media["images"]:
        total = len(media["images"])
        for i, img_url in enumerate(media["images"], 1):
            path = os.path.join(
                out_dir,
                f"{title} [{pin_id}]{'' if total == 1 else f' ({i})'}.jpg")
            fetch_to(img_url, path)
            files.append(os.path.basename(path))
            tick(i)

    if not files:
        raise RuntimeError("No downloadable media found on this pin.")
    if progress_cb:
        progress_cb({"status": "finished"})
    return {"files": files, "title": media["title"], "thumb": media["thumb"]}


def _ig_is_sidecar(post):
    """instaloader removed Post.is_sidecar in 4.16 — detect carousels via
    typename instead so the fallback works on old and new versions."""
    if hasattr(post, "is_sidecar"):
        return bool(post.is_sidecar)
    return getattr(post, "typename", "") in ("GraphSidecar", "carousel_container")


def instaloader_download(url, out_dir, mode="video"):
    """Download Instagram content using instaloader (works without cookies)."""
    if not HAS_INSTALOADER:
        raise RuntimeError("instaloader not installed.")
    import urllib.request

    # Extract shortcode from URL
    m = re.search(r'instagram\.com/(?:p|reel|tv)/([A-Za-z0-9_-]+)', url)
    if not m:
        raise RuntimeError("Not a valid Instagram post URL.")
    shortcode = m.group(1)

    L = instaloader.Instaloader(
        quiet=True,
        download_video_thumbnails=False,
        save_metadata=False,
        compress_json=False,
        download_pictures=False,
        download_videos=False,
    )
    post = instaloader.Post.from_shortcode(L.context, shortcode)

    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                      "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    }

    downloaded = []

    if _ig_is_sidecar(post):
        # Carousel - download all items (the reel AND every slide)
        for i, node in enumerate(post.get_sidecar_nodes()):
            if node.is_video:
                if not node.video_url:
                    raise RuntimeError(
                        "Instagram didn't serve the video inside this "
                        "carousel (rate-limited). Wait a few minutes and "
                        "retry.")
                media_url = node.video_url
                ext = "mp4"
            elif node.display_url:
                media_url = node.display_url
                ext = "jpg"
            else:
                continue
            fn = f"slide_{i+1}.{ext}"
            path = os.path.join(out_dir, fn)
            req = urllib.request.Request(media_url, headers=headers)
            data = urllib.request.urlopen(req, timeout=60).read()
            with open(path, "wb") as f:
                f.write(data)
            downloaded.append(fn)
    elif post.is_video and post.video_url:
        # Single video
        fn = f"video.mp4"
        path = os.path.join(out_dir, fn)
        req = urllib.request.Request(post.video_url, headers=headers)
        data = urllib.request.urlopen(req, timeout=120).read()
        with open(path, "wb") as f:
            f.write(data)
        downloaded.append(fn)
    elif post.url:
        # Single image
        fn = f"image.jpg"
        path = os.path.join(out_dir, fn)
        req = urllib.request.Request(post.url, headers=headers)
        data = urllib.request.urlopen(req, timeout=60).read()
        with open(path, "wb") as f:
            f.write(data)
        downloaded.append(fn)

    if not downloaded:
        raise RuntimeError("No media found in this Instagram post.")

    return {
        "files": downloaded,
        "title": (post.caption or "")[:80] or shortcode,
        "is_video": post.is_video,
        "is_carousel": _ig_is_sidecar(post),
        "thumb": post.url if not post.is_video else None,
    }


def instaloader_info(url):
    """Get Instagram post info using instaloader."""
    if not HAS_INSTALOADER:
        raise RuntimeError("instaloader not installed.")

    m = re.search(r'instagram\.com/(?:p|reel|tv)/([A-Za-z0-9_-]+)', url)
    if not m:
        raise RuntimeError("Not a valid Instagram post URL.")
    shortcode = m.group(1)

    L = instaloader.Instaloader(
        quiet=True,
        download_video_thumbnails=False,
        save_metadata=False,
        compress_json=False,
        download_pictures=False,
        download_videos=False,
    )
    post = instaloader.Post.from_shortcode(L.context, shortcode)

    sidecar = _ig_is_sidecar(post)
    nodes = list(post.get_sidecar_nodes()) if sidecar else []
    # An all-image carousel should download as frames, not "video"
    all_images = bool(nodes) and not any(getattr(n, "is_video", False)
                                         for n in nodes)
    return {
        "title": (post.caption or "")[:80] or shortcode,
        "thumbnail": post.url,
        "uploader": post.owner_username,
        "duration": None,
        "heights": [720, 480, 360] if post.is_video else [],
        "sizes": {},
        "audio_size": 0,
        "platform": "instagram",
        "is_carousel": sidecar,
        "is_video": post.is_video,
        "is_image": all_images or (not post.is_video and not sidecar),
        "count": len(nodes) if sidecar else 1,
    }


# ---------------------------------------------------------------------- api
@app.post("/api/info")
def info():
    url = (request.json or {}).get("url", "").strip()
    if not allowed(url):
        return jsonify(error="Please paste a valid video link."), 400
    try:
        platform = platform_of(url)
        try:
            d = extract_with_fallback(
                lambda bc, v=0: platform_opts(platform, bc, v),
                url, download=False, platform=platform, rounds=2)
        except Exception as extract_err:
            err_msg = str(extract_err)
            # Pinterest: yt-dlp only understands video pins — image pins and
            # multi-image slides pins fail. PinResource JSON has everything.
            if platform == "pinterest":
                try:
                    media = pinterest_media(url)
                    base = dict(
                        title=media["title"], thumbnail=media["thumb"],
                        uploader=None, duration=None, heights=[],
                        sizes={}, audio_size=0, platform="pinterest")
                    if media["videos"]:
                        # Mixed pins (video + slides): total slide count is
                        # videos + images. A plain video pin keeps count=1
                        # (its cover image is not a slide).
                        base["count"] = (
                            len(media["videos"]) + len(media["images"])
                            if media.get("has_slides") else 1)
                        return jsonify(**base)
                    base["is_image"] = True
                    base["count"] = len(media["images"])
                    return jsonify(**base)
                except Exception as pm_err:
                    # Surface which Pinterest step failed for server logs —
                    # the yt-dlp error alone hides login-wall causes.
                    print("pinterest_media failed:", pm_err)
                    return jsonify(error=clean_err(extract_err)), 400
            # Instagram: any failure → try instaloader (works without cookies
            # for public posts), else return a clear, actionable message.
            if platform == "instagram":
                if HAS_INSTALOADER:
                    try:
                        return jsonify(**instaloader_info(url))
                    except Exception:
                        pass
                return jsonify(error=clean_err(extract_err)), 400
            # Image-only content on other sites (Instagram photo, etc.)
            if "No video formats found" in err_msg or "empty media response" in err_msg:
                # Try to get thumbnail via a lighter extraction
                try:
                    lite_opts = {"quiet": True, "no_warnings": True, "skip_download": True}
                    if COOKIES_FILE and os.path.exists(COOKIES_FILE):
                        lite_opts["cookiefile"] = COOKIES_FILE
                    with yt_dlp.YoutubeDL(lite_opts) as ydl2:
                        d2 = ydl2.extract_info(url, download=False)
                    thumb = d2.get("thumbnail")
                    if thumb:
                        return jsonify(
                            title=d2.get("title") or "Image",
                            thumbnail=thumb,
                            uploader=d2.get("uploader"),
                            duration=None,
                            heights=[],
                            sizes={},
                            audio_size=0,
                            platform=platform,
                            is_image=True,
                        )
                except Exception:
                    pass
                return jsonify(error="This is an image-only post. "
                                     "It will download as frames — press Download."), 400
            raise
        # Handle playlists (Instagram carousels)
        if d and d.get("_type") == "playlist":
            entries = d.get("entries", [])
            if not entries:
                return jsonify(error="No content found in this post."), 400
            # Use first entry for info
            first = entries[0]
            heights = sorted({f["height"] for f in first.get("formats", []) if f.get("height")}, reverse=True)
            sizes, audio_size = {}, 0
            for f in first.get("formats") or []:
                sz = f.get("filesize") or f.get("filesize_approx") or 0
                if not sz:
                    continue
                if f.get("height"):
                    sizes[f["height"]] = max(sizes.get(f["height"], 0), sz)
                if f.get("vcodec") in (None, "none"):
                    audio_size = max(audio_size, sz)
            return jsonify(
                title=d.get("title") or "Carousel",
                thumbnail=d.get("thumbnail") or first.get("thumbnail"),
                uploader=d.get("uploader") or first.get("uploader"),
                duration=first.get("duration"),
                heights=heights,
                sizes={str(k): v for k, v in sizes.items()},
                audio_size=audio_size,
                platform=platform_of(url),
                is_carousel=True,
                count=len(entries),
            )
        
        heights = sorted({f["height"] for f in d.get("formats", []) if f.get("height")}, reverse=True)
        
        # If no video formats, check if there's a thumbnail (image-only content)
        if not heights and not d.get("formats"):
            thumb = d.get("thumbnail")
            if thumb:
                return jsonify(
                    title=d.get("title") or "Image",
                    thumbnail=thumb,
                    uploader=d.get("uploader"),
                    duration=None,
                    heights=[],
                    sizes={},
                    audio_size=0,
                    platform=platform_of(url),
                    is_image=True,
                )
            if platform_of(url) == "instagram":
                return jsonify(error=(
                    "Instagram requires login to access this post. "
                    "Paste your cookies.txt contents into the "
                    "COOKIES_TXT environment variable."
                )), 400
            return jsonify(error="No downloadable content found. "
                                 "The content may be private or require login."), 400
        
        sizes, audio_size = {}, 0
        for f in d.get("formats") or []:
            sz = f.get("filesize") or f.get("filesize_approx") or 0
            if not sz:
                continue
            if f.get("height"):
                sizes[f["height"]] = max(sizes.get(f["height"], 0), sz)
            if f.get("vcodec") in (None, "none"):
                audio_size = max(audio_size, sz)
        return jsonify(
            title=d.get("title") or "Untitled",
            thumbnail=d.get("thumbnail"),
            uploader=d.get("uploader"),
            duration=d.get("duration"),
            heights=heights,
            sizes={str(k): v for k, v in sizes.items()},
            audio_size=audio_size,
            platform=platform_of(url),
        )
    except Exception as e:
        return jsonify(error=clean_err(e)), 400


def run_job(job_id, url, mode, height, collection=""):
    job = jobs[job_id]
    uid = job.get("user_id") or ""  # set by /api/download inside request context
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

    platform = platform_of(url)

    try:
        job["status"] = "downloading"
        # Build opts factory that includes output template and progress hooks
        def make_opts(bc, v=0):
            o = platform_opts(platform, bc, v)
            o.update({
                "outtmpl": os.path.join(out_dir, "%(title).80B [%(id)s].%(ext)s"),
                "progress_hooks": [hook],
                "restrictfilenames": False,
                "windowsfilenames": True,
            })
            # Apply format mode
            if mode == "audio":
                o["format"] = "bestaudio/best"
                o["postprocessors"] = [{
                    "key": "FFmpegExtractAudio", "preferredcodec": "mp3", "preferredquality": "192",
                }]
            elif mode == "frames":
                o["format"] = "best"
                o["merge_output_format"] = "jpg"
            else:
                hh = f"[height<={height}]" if height else ""
                if platform == "instagram":
                    o["format"] = f"bestvideo{hh}+bestaudio/best{hh}/best/best"
                else:
                    o["format"] = f"bestvideo{hh}+bestaudio/best{hh}/best"
                o["merge_output_format"] = "mp4"
            return o
        d = extract_with_fallback(make_opts, url, download=True, platform=platform)
        job["title"] = d.get("title")
        
        # Handle playlists (Instagram carousels return multiple entries)
        if d and d.get("_type") == "playlist":
            entries = d.get("entries", [])
            if not entries:
                raise RuntimeError("Empty playlist.")
            # Download all entries
            files = [f for f in os.listdir(out_dir) if not f.endswith((".part", ".ytdl"))]
            if not files:
                raise RuntimeError("Nothing was downloaded.")
            job["filename"] = files[0]
            job["files"] = list(files)
            job["status"] = "done"
            # Add all files to library
            total_size = 0
            for fn in files:
                path = os.path.join(out_dir, fn)
                # Playlists can mix videos and image slides — categorize
                # each file by what it actually is.
                ext = os.path.splitext(fn)[1].lower()
                if ext in (".jpg", ".jpeg", ".png", ".webp"):
                    rec_mode = "frames"
                elif ext in (".mp3", ".m4a", ".aac", ".opus", ".wav"):
                    rec_mode = "audio"
                else:
                    rec_mode = mode
                try:
                    sz = os.path.getsize(path)
                    total_size += sz
                except OSError:
                    sz = 0
                index_add({
                    "job_id": job_id,
                    "file": os.path.relpath(path, DOWNLOAD_DIR).replace("\\", "/"),
                    "title": f"{d.get('title', 'Carousel')} - {fn}",
                    "url": url,
                    "platform": platform_of(url),
                    "mode": rec_mode,
                    "height": height,
                    "collection": collection or "Unsorted",
                    "size": sz,
                    "thumb": (d or {}).get("thumbnail"),
                    "ts": int(time.time()),
                }, user_id=uid)
        else:
            # Single video
            files = [f for f in os.listdir(out_dir) if not f.endswith((".part", ".ytdl"))]
            if not files:
                raise RuntimeError("Nothing was downloaded.")
            job["filename"] = files[0]
            job["files"] = list(files)
            job["status"] = "done"
            path = os.path.join(out_dir, files[0])
            try:
                size = os.path.getsize(path)
            except OSError:
                size = 0
            index_add({
                "job_id": job_id,
                "file": os.path.relpath(path, DOWNLOAD_DIR).replace("\\", "/"),
                "title": job.get("title") or files[0],
                "url": url,
                "platform": platform_of(url),
                "mode": mode,
                "height": height,
                "collection": collection or "Unsorted",
                "size": size,
                "thumb": (d or {}).get("thumbnail"),
                "ts": int(time.time()),
            }, user_id=uid)
    except Exception as e:
        err_msg = str(e)
        # Most specific error from a fallback below, if any — reported
        # instead of the original one (it tells the user what to do).
        fb_err = None
        # Pinterest: yt-dlp can't handle image pins / multi-image slides —
        # PinResource JSON can (videos, single images, every carousel slide).
        if platform == "pinterest":
            try:
                job["status"] = "downloading"
                job["percent"] = 10
                result = pinterest_direct_download(url, out_dir, mode,
                                                   progress_cb=hook)
                files = result.get("files") or []
                if not files:
                    raise RuntimeError("Nothing was downloaded.")
                job["title"] = result.get("title") or job.get("title")
                job["filename"] = files[0]
                job["files"] = list(files)
                job["status"] = "done"
                job["percent"] = 100
                for fn in files:
                    path = os.path.join(out_dir, fn)
                    # Mixed pins carry a video AND slides — each file is
                    # categorized by what it actually is.
                    ext = os.path.splitext(fn)[1].lower()
                    if ext in (".jpg", ".jpeg", ".png", ".webp"):
                        rec_mode = "frames"
                    elif ext in (".mp3", ".m4a", ".aac", ".opus", ".wav"):
                        rec_mode = "audio"
                    else:
                        rec_mode = "video"
                    try:
                        sz = os.path.getsize(path)
                    except OSError:
                        sz = 0
                    index_add({
                        "job_id": job_id,
                        "file": os.path.relpath(path, DOWNLOAD_DIR).replace("\\", "/"),
                        "title": (f"{result.get('title', 'Pinterest')} - {fn}"
                                  if len(files) > 1 else (result.get("title") or fn)),
                        "url": url,
                        "platform": "pinterest",
                        "mode": rec_mode,
                        "height": height,
                        "collection": collection or "Unsorted",
                        "size": sz,
                        "thumb": result.get("thumb"),
                        "ts": int(time.time()),
                    }, user_id=uid)
                return
            except Exception as ex:
                fb_err = ex
                pass  # fall through to the generic fallbacks below
        # If "No video formats found" and mode was video, retry as frames (image download)
        # (Pinterest is handled above — yt-dlp will fail the same way again.)
        if ("No video formats found" in err_msg or "empty media response" in err_msg) \
                and mode != "frames" and platform != "pinterest":
            try:
                job["status"] = "downloading"
                job["percent"] = 0
                def make_img_opts(bc, v=0):
                    o = platform_opts(platform, bc, v)
                    o.update({
                        "outtmpl": os.path.join(out_dir, "%(title).80B [%(id)s].%(ext)s"),
                        "progress_hooks": [hook],
                        "restrictfilenames": False,
                        "windowsfilenames": True,
                        "format": "best",
                    })
                    return o
                d2 = extract_with_fallback(make_img_opts, url, download=True,
                                           platform=platform)
                job["title"] = d2.get("title") or job.get("title")
                files = [f for f in os.listdir(out_dir) if not f.endswith((".part", ".ytdl"))]
                if files:
                    job["filename"] = files[0]
                    job["files"] = list(files)
                    job["status"] = "done"
                    for fn in files:
                        path = os.path.join(out_dir, fn)
                        try:
                            sz = os.path.getsize(path)
                        except OSError:
                            sz = 0
                        index_add({
                            "job_id": job_id,
                            "file": os.path.relpath(path, DOWNLOAD_DIR).replace("\\", "/"),
                            "title": job.get("title") or fn,
                            "url": url,
                            "platform": platform_of(url),
                            "mode": "frames",
                            "height": height,
                            "collection": collection or "Unsorted",
                            "size": sz,
                            "thumb": (d2 or {}).get("thumbnail"),
                            "ts": int(time.time()),
                        }, user_id=uid)
                    return
            except Exception as ex:
                fb_err = ex
                pass  # fall through to instaloader / image fallback below
        # Instagram fallback: use instaloader (works without cookies)
        if platform == "instagram" and HAS_INSTALOADER and (
                "No video formats found" in err_msg or "empty media response" in err_msg):
            try:
                job["status"] = "downloading"
                job["percent"] = 30
                result = instaloader_download(url, out_dir, mode)
                job["title"] = result["title"]
                job["percent"] = 90
                files = result["files"]
                job["filename"] = files[0]
                job["files"] = list(files)
                job["status"] = "done"
                job["percent"] = 100
                for fn in files:
                    path = os.path.join(out_dir, fn)
                    # Mixed carousels deliver a reel AND image slides —
                    # categorize each file by what it actually is.
                    ext = os.path.splitext(fn)[1].lower()
                    if ext in (".jpg", ".jpeg", ".png", ".webp"):
                        rec_mode = "frames"
                    elif ext in (".mp3", ".m4a", ".aac", ".opus", ".wav"):
                        rec_mode = "audio"
                    else:
                        rec_mode = mode
                    try:
                        sz = os.path.getsize(path)
                    except OSError:
                        sz = 0
                    index_add({
                        "job_id": job_id,
                        "file": os.path.relpath(path, DOWNLOAD_DIR).replace("\\", "/"),
                        "title": f"{result['title']} - {fn}" if len(files) > 1 else result["title"],
                        "url": url,
                        "platform": "instagram",
                        "mode": rec_mode,
                        "height": height,
                        "collection": collection or "Unsorted",
                        "size": sz,
                        "thumb": result.get("thumb"),
                        "ts": int(time.time()),
                    }, user_id=uid)
                return
            except Exception as ex:
                fb_err = ex
                pass  # fall through to image fallback below
        # Last resort: raw HTTP image download (Pinterest image pins, etc.)
        if "No video formats found" in err_msg or "empty media response" in err_msg:
            try:
                job["status"] = "downloading"
                job["percent"] = 50
                fn = fetch_image_fallback(url, out_dir)
                job["filename"] = fn
                job["files"] = [fn]
                job["status"] = "done"
                job["percent"] = 100
                path = os.path.join(out_dir, fn)
                try:
                    sz = os.path.getsize(path)
                except OSError:
                    sz = 0
                index_add({
                    "job_id": job_id,
                    "file": os.path.relpath(path, DOWNLOAD_DIR).replace("\\", "/"),
                    "title": job.get("title") or fn,
                    "url": url,
                    "platform": platform_of(url),
                    "mode": "frames",
                    "height": height,
                    "collection": collection or "Unsorted",
                    "size": sz,
                    "thumb": None,
                    "ts": int(time.time()),
                }, user_id=uid)
                return
            except Exception as ex:
                fb_err = ex
                pass  # fall through to original error
        job["status"] = "error"
        job["error"] = clean_err(fb_err or e)


@app.post("/api/download")
def download():
    data = request.json or {}
    url = data.get("url", "").strip()
    mode = data.get("mode", "video")
    height = data.get("height")
    collection = safe_collection(data.get("collection"))
    if not allowed(url):
        return jsonify(error="Please enter a valid video URL."), 400
    if mode not in ("video", "audio", "frames"):
        return jsonify(error="Bad mode."), 400
    try:
        height = int(height) if height else None
    except ValueError:
        height = None
    job_id = uuid.uuid4().hex[:12]
    jobs[job_id] = {
        "status": "queued", "percent": 0, "mode": mode, "height": height,
        "collection": collection or "Unsorted", "url": url, "created": time.time(),
        "user_id": get_user_id(),
    }
    threading.Thread(target=run_job, args=(job_id, url, mode, height, collection), daemon=True).start()
    return jsonify(job_id=job_id)


@app.get("/api/progress/<job_id>")
def progress(job_id):
    job = jobs.get(job_id)
    if not job:
        abort(404)
    # Strict ownership check
    if job.get("user_id") != get_user_id():
        abort(403)
    return jsonify(job)


@app.get("/api/file/<job_id>")
def get_file(job_id):
    user_id = get_user_id()
    want = (request.args.get("f") or "").strip().replace("\\", "/")
    if want:
        # Multi-file downloads: serve ONE specific file so every slide
        # has its own working save link (library entries use this).
        if ".." in want.split("/"):
            abort(400)
        for rec in index_read():
            if (rec.get("file") == want and rec.get("user_id") == user_id
                    and os.path.basename(
                        os.path.dirname(rec.get("file") or "")) == job_id):
                path = os.path.join(DOWNLOAD_DIR, rec["file"])
                if os.path.isfile(path):
                    return send_file(path, as_attachment=True,
                                     download_name=os.path.basename(path))
        abort(404)
    if (request.args.get("zip") or "") == "1":
        # Whole job as one ZIP — every slide of a carousel in a single
        # download. Ownership is enforced per index record.
        import io
        import zipfile
        rels = []
        seen = set()
        for rec in index_read():
            f = rec.get("file") or ""
            if (rec.get("job_id") == job_id and rec.get("user_id") == user_id
                    and f and f not in seen
                    and os.path.isfile(os.path.join(DOWNLOAD_DIR, f))):
                seen.add(f)
                rels.append(f)
        if not rels:
            abort(404)
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
            for f in rels:
                zf.write(os.path.join(DOWNLOAD_DIR, f),
                         arcname=os.path.basename(f))
        buf.seek(0)
        j = jobs.get(job_id) or {}
        base = _safe_filename(j.get("title") or job_id)
        return send_file(buf, as_attachment=True, download_name=f"{base}.zip")
    job = jobs.get(job_id)
    if job and job.get("status") == "done" and job.get("filename"):
        # Strict ownership check
        if job.get("user_id") != user_id:
            abort(403)
        out_dir = job.get("dir") or os.path.join(DOWNLOAD_DIR, job_id)
        path = os.path.join(out_dir, job["filename"])
        if os.path.isfile(path):
            return send_file(path, as_attachment=True, download_name=job["filename"])
    # fall back to the saved library index (files survive server restarts)
    for rec in index_read():
        if rec.get("job_id") == job_id:
            # Strict ownership check
            if rec.get("user_id") != user_id:
                continue
            path = os.path.join(DOWNLOAD_DIR, rec.get("file", ""))
            if os.path.isfile(path):
                return send_file(path, as_attachment=True,
                                 download_name=os.path.basename(path))
    # NOTE: no anonymous filesystem fallback here — files without an index
    # record have no owner and must not be served to anyone.
    abort(404)


@app.get("/api/library")
def library():
    user_id = get_user_id()
    idx = {r.get("job_id"): r for r in index_read()}
    # Multi-file jobs share one job_id — match each file to its own
    # record by exact path so every slide shows its real name.
    idx_path = {r.get("file"): r for r in index_read() if r.get("file")}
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
            rel = os.path.relpath(path, DOWNLOAD_DIR).replace("\\", "/")
            rec = idx_path.get(rel) or idx.get(job_id, {})
            # Only include items belonging to this user (strict: records
            # without a user_id are orphaned/legacy and visible to nobody)
            if rec.get("user_id") != user_id:
                continue
            ext = fn.rsplit(".", 1)[-1].lower() if "." in fn else ""
            items.append({
                "id": job_id,
                "name": rec.get("title") or fn,
                "filename": fn,
                "file": os.path.relpath(path, DOWNLOAD_DIR).replace("\\", "/"),
                "size": size,
                "ext": ext,
                "platform": rec.get("platform") or "",
                "mode": rec.get("mode") or ("audio" if ext in ("mp3", "m4a", "aac", "opus", "wav") else "frames" if ext in ("jpg", "jpeg", "png", "webp") else "video"),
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
    user_id = get_user_id()
    # Count ONLY this user's files, grouped by their saved collection.
    # The index is the source of truth — never walk shared folders, or one
    # user's files would be counted into another user's collections.
    counts = {}
    for r in index_read():
        if r.get("user_id") != user_id:
            continue
        name = r.get("collection") or "Unsorted"
        c, s = counts.get(name, (0, 0))
        counts[name] = (c + 1, s + int(r.get("size", 0) or 0))
    out = []
    seen = set()
    for name in SEED_COLLECTIONS:
        c, s = counts.get(name, (0, 0))
        out.append({"name": name, "count": c, "size": s})
        seen.add(name)
    # Custom collections this user has actually saved into
    for name in sorted(n for n in counts if n not in seen):
        c, s = counts[name]
        out.append({"name": name, "count": c, "size": s})
    return jsonify(collections=out)


@app.get("/api/jobs")
def jobs_list():
    user_id = get_user_id()
    items = []
    for jid, j in jobs.items():
        # Strict: only include jobs belonging to this user
        if j.get("user_id") != user_id:
            continue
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
            "files": j.get("files"),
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
    # Only show this user's stats
    user_id = get_user_id()
    idx = index_read()
    user_items = [r for r in idx if r.get("user_id") == user_id]
    _count = len(user_items)
    _size = sum(r.get("size", 0) for r in user_items)
    # JS runtimes + challenge solver. Without node/deno yt-dlp falls back
    # to jsless clients and datacenter IPs get "Sign in to confirm you're
    # not a bot" — expose all three so a deployed build can be diagnosed.
    runtimes = {}
    for _name in ("node", "deno"):
        runtimes[_name] = None
        if shutil.which(_name):
            try:
                _p = subprocess.run([_name, "--version"], capture_output=True,
                                    text=True, timeout=10)
                _tok = (_p.stdout or _p.stderr or "").strip().split()
                runtimes[_name] = _tok[0] if _tok else "found"
            except Exception:
                runtimes[_name] = "found"
    try:
        from importlib.metadata import version as _dver
        ejs = _dver("yt-dlp-ejs")
    except Exception:
        ejs = None
    return jsonify(
        ytdlp=ver,
        ffmpeg=bool(shutil.which("ffmpeg")),
        cookies_set=bool(COOKIES_FILE and os.path.exists(COOKIES_FILE)),
        cookies_file=COOKIES_FILE or "",
        cookies_source=COOKIES_SOURCE,
        node=runtimes["node"],
        deno=runtimes["deno"],
        ejs=ejs,
        download_dir=DOWNLOAD_DIR,
        size=_size,
    )


# ====================================================================== pages
PAGE_LANDING = r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<link rel="icon" href="data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 48 48'%3E%3Crect width='48' height='48' rx='11' fill='%23FFD21F'/%3E%3Cpath d='M13 11h22l-11 19z' fill='%23FF4F7B' stroke='%23111111' stroke-width='3' stroke-linejoin='round'/%3E%3Crect x='13' y='35' width='22' height='4' rx='2' fill='%23111111'/%3E%3C/svg%3E">
<title>Reeldrop — Paste a link. Save the clip.</title>
<link rel="preconnect" href="https://fonts.googleapis.com"><link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Space+Grotesk:wght@400;500;700&display=swap" rel="stylesheet">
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
.hgrid{position:relative;display:grid;grid-template-columns:1.15fr .85fr;gap:44px;align-items:center;padding:52px 0 60px}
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
/* mockup */
.mock{background:#fff;border:var(--line);border-radius:18px;box-shadow:7px 7px 0 var(--ink);padding:14px;transform:rotate(1.2deg);max-width:400px;justify-self:end}
.mockmedia{position:relative;background:var(--violet);border:var(--line);border-radius:12px;height:190px;overflow:hidden}
.mockmedia .pc{position:absolute;left:-50px;bottom:-70px;width:190px;height:190px;border-radius:50%;background:var(--pink)}
.mockmedia .ys{position:absolute;right:22px;top:24px;width:92px;height:92px;border:var(--line);border-radius:18px;background:var(--sun);transform:rotate(8deg)}
.mockmedia .play{position:absolute;left:50%;top:50%;transform:translate(-50%,-50%);width:56px;height:56px;border-radius:50%;background:#fff;border:var(--line);display:grid;place-items:center;font-size:20px}
.mockmedia .dur{position:absolute;right:12px;bottom:12px;background:var(--ink);color:#fff;font-size:12px;font-weight:700;padding:3px 9px;border-radius:7px}
.mock h3{margin:12px 0 2px;font-size:16px}
.mock .mm{font-size:13px;color:#555;margin:0 0 10px}
.mock .qrow{display:flex;gap:8px;margin-bottom:12px}
.mock .q{border:var(--line);border-radius:999px;font-size:12px;font-weight:700;padding:4px 11px;background:#fff}
.mock .q.on{background:var(--sun)}
.mock .dl{display:flex;align-items:center;justify-content:center;gap:8px;background:var(--green);border:var(--line);border-radius:12px;padding:11px;font-weight:700;font-size:14px;box-shadow:3px 3px 0 var(--ink)}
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
@media(max-width:880px){.hgrid{grid-template-columns:1fr;gap:30px}.mock{justify-self:start;transform:none}
.steps,.feats,.right{grid-template-columns:1fr}nav a:not(.btn){display:none}}
</style></head><body>

<header><div class="wrap hrow">
  <div class="logo">
    <a href="/" style="text-decoration:none;color:inherit;display:flex;align-items:center;gap:10px">
      <svg class="logomark" viewBox="0 0 48 48" fill="none" aria-hidden="true">
        <rect x="6" y="6" width="40" height="40" rx="10" fill="#111111"/>
        <rect class="lbox" x="2" y="2" width="40" height="40" rx="10" stroke="#111111" stroke-width="3"/>
        <path d="M13 10h18l-9 16z" fill="#FF4F7B" stroke="#111111" stroke-width="3" stroke-linejoin="round"/>
        <rect x="13" y="30" width="18" height="4" rx="2" fill="#111111"/>
      </svg>
      Reeldrop
    </a>
  </div>
  <nav>
    <a href="#how">How it works</a><a href="#features">Features</a><a href="#right">Use it right</a>
    <a class="btn" href="/library">Open library</a>
    <a href="https://github.com/yuragi-z" target="_blank" rel="noopener noreferrer" title="GitHub" style="display:flex;align-items:center;gap:6px;text-decoration:none;color:inherit">
      <svg width="24" height="24" viewBox="0 0 24 24" fill="currentColor"><path d="M12 0C5.37 0 0 5.37 0 12c0 5.31 3.435 9.795 8.205 11.385.6.105.825-.255.825-.57 0-.285-.015-1.23-.015-2.235-3.015.555-3.795-.735-4.035-1.41-.135-.345-.72-1.41-1.23-1.695-.42-.225-1.02-.78-.015-.795.945-.015 1.62.87 1.845 1.23 1.08 1.815 2.805 1.305 3.495.99.105-.78.42-1.305.765-1.605-2.67-.3-5.46-1.335-5.46-5.925 0-1.305.465-2.385 1.23-3.225-.12-.3-.54-1.53.12-3.18 0 0 1.005-.315 3.3 1.23.96-.27 1.98-.405 3-.405s2.04.135 3 .405c2.295-1.56 3.3-1.23 3.3-1.23.66 1.65.24 2.88.12 3.18.765.84 1.23 1.905 1.23 3.225 0 4.605-2.805 5.625-5.475 5.925.435.375.81 1.095.81 2.22 0 1.605-.015 2.895-.015 3.3 0 .315.225.69.825.57A12.02 12.02 0 0024 12c0-6.63-5.37-12-12-12z"/></svg>
    </a>
  </nav>
</div></header>

<div class="hero"><div class="wrap hgrid">
  <div>
    <span class="badge">YouTube · Instagram · Pinterest</span>
    <h1>Paste a link.<br>Save the clip.</h1>
    <p class="lead">Pull reels, videos and audio into your own library, in the quality you choose, with no editing tricks and no clutter.</p>
    <div class="fetchcard">
      <div class="frow">
        <input id="lurl" type="text" placeholder="Paste a video, reel or pin link…" autofocus>
        <button class="btn pink" id="lgo">Fetch</button>
      </div>
      <div class="fmeta">
        <span class="tchip y">Video MP4</span><span class="tchip">Audio MP3</span><span class="tchip">Frames</span>
        <span class="tnote">Pick quality after you fetch</span>
      </div>
      <div class="msg" id="lmsg"></div>
    </div>
  </div>
</div></div>

<div class="strip"><div class="wrap">
  <span>Video MP4</span><span>Audio MP3</span><span>Up to 1080p</span><span>Frames</span><span>Reels, videos, pins</span>
</div></div>

<section class="pad" id="how"><div class="wrap">
  <h2>Three taps from link to library.</h2>
  <div class="steps">
    <div class="step"><div class="stepn y">1</div><h3>Paste</h3>
      <p>Drop in a link from YouTube, Instagram or Pinterest. We check it and show you what is there.</p></div>
    <div class="step"><div class="stepn p">2</div><h3>Pick</h3>
      <p>Choose video or audio, then the quality that suits the job. File size is shown before you commit.</p></div>
    <div class="step"><div class="stepn v">3</div><h3>Save</h3>
      <p>Your file lands in Videos, Audios or Frames, ready to drag into your timeline or reference board.</p></div>
  </div>
</div></section>

<section class="pad" id="features" style="padding-top:0"><div class="wrap">
  <h2>Made for people who collect references.</h2>
  <div class="feats">
    <div class="feat pu"><div class="ic">🎬</div><div><h3>Quality you choose</h3>
      <p>From 480p drafts to 1080p masters. Video and sound are joined into one MP4 for you.</p></div></div>
    <div class="feat ye"><div class="ic">🎵</div><div><h3>Audio on its own</h3>
      <p>Need just the sound? Save a clean MP3 for timing, mood boards or rough cuts.</p></div></div>
    <div class="feat gr"><div class="ic">📁</div><div><h3>Videos, audios, frames</h3>
      <p>Everything sorts itself into Videos, Audios or Frames the moment it finishes saving.</p></div></div>
    <div class="feat pk"><div class="ic">⇄</div><div><h3>A queue that keeps going</h3>
      <p>Line up several links. Progress, speed and what comes next stay visible the whole time.</p></div></div>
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
        <a href="/" style="text-decoration:none;color:inherit;display:flex;align-items:center;gap:10px">
          <svg class="logomark" viewBox="0 0 48 48" fill="none" aria-hidden="true">
            <rect x="6" y="6" width="40" height="40" rx="10" fill="#111111"/>
            <rect class="lbox" x="2" y="2" width="40" height="40" rx="10" stroke="#111111" stroke-width="3"/>
            <path d="M13 10h18l-9 16z" fill="#FF4F7B" stroke="#111111" stroke-width="3" stroke-linejoin="round"/>
            <rect x="13" y="30" width="18" height="4" rx="2" fill="#111111"/>
          </svg>
          Reeldrop
        </a>
      </div>
      <p class="ftag">Paste a link. Pick a format. Save the clip.</p>
    </div>
    <div class="flinks">
      <a href="#how">How it works</a><a href="#features">Features</a><a href="#right">Use it right</a><a href="/library">Library</a>
      <a href="https://github.com/yuragi-z" target="_blank" rel="noopener noreferrer" title="GitHub" style="display:flex;align-items:center;gap:6px;text-decoration:none;color:inherit">
        <svg width="20" height="20" viewBox="0 0 24 24" fill="currentColor"><path d="M12 0C5.37 0 0 5.37 0 12c0 5.31 3.435 9.795 8.205 11.385.6.105.825-.255.825-.57 0-.285-.015-1.23-.015-2.235-3.015.555-3.795-.735-4.035-1.41-.135-.345-.72-1.41-1.23-1.695-.42-.225-1.02-.78-.015-.795.945-.015 1.62.87 1.845 1.23 1.08 1.815 2.805 1.305 3.495.99.105-.78.42-1.305.765-1.605-2.67-.3-5.46-1.335-5.46-5.925 0-1.305.465-2.385 1.23-3.225-.12-.3-.54-1.53.12-3.18 0 0 1.005-.315 3.3 1.23.96-.27 1.98-.405 3-.405s2.04.135 3 .405c2.295-1.56 3.3-1.23 3.3-1.23.66 1.65.24 2.88.12 3.18.765.84 1.23 1.905 1.23 3.225 0 4.605-2.805 5.625-5.475 5.925.435.375.81 1.095.81 2.22 0 1.605-.015 2.895-.015 3.3 0 .315.225.69.825.57A12.02 12.02 0 0024 12c0-6.63-5.37-12-12-12z"/></svg>
        GitHub
      </a>
    </div>
  </div>
  <p class="fnote">Not affiliated with YouTube, Instagram or Pinterest.</p>
</div></footer>

<script>
const $=i=>document.getElementById(i);
async function post(u,b){const r=await fetch(u,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(b)});
const j=await r.json();if(!r.ok)throw new Error(j.error||'Something went wrong');return j}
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
<title>Reeldrop</title>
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
    <a href="/" style="text-decoration:none;color:inherit;display:flex;align-items:center;gap:12px">
      <span class="logomark"><svg viewBox="0 0 48 48" fill="none"><rect width="48" height="48" rx="11" fill="#FFD21F"/><path d="M13 11h22l-11 19z" fill="#FF4F7B" stroke="#111111" stroke-width="3" stroke-linejoin="round"/><rect x="13" y="35" width="22" height="4" rx="2" fill="#111111"/></svg></span>
      <span class="brand">Reeldrop</span>
    </a>
    <div class="tbtns">
      <a href="https://github.com/yuragi-z" target="_blank" rel="noopener noreferrer" title="GitHub" class="ibtn" style="display:grid;place-items:center;text-decoration:none;color:var(--ink)"><svg width="20" height="20" viewBox="0 0 24 24" fill="currentColor"><path d="M12 0C5.37 0 0 5.37 0 12c0 5.31 3.435 9.795 8.205 11.385.6.105.825-.255.825-.57 0-.285-.015-1.23-.015-2.235-3.015.555-3.795-.735-4.035-1.41-.135-.345-.72-1.41-1.23-1.695-.42-.225-1.02-.78-.015-.795.945-.015 1.62.87 1.845 1.23 1.08 1.815 2.805 1.305 3.495.99.105-.78.42-1.305.765-1.605-2.67-.3-5.46-1.335-5.46-5.925 0-1.305.465-2.385 1.23-3.225-.12-.3-.54-1.53.12-3.18 0 0 1.005-.315 3.3 1.23.96-.27 1.98-.405 3-.405s2.04.135 3 .405c2.295-1.56 3.3-1.23 3.3-1.23.66 1.65.24 2.88.12 3.18.765.84 1.23 1.905 1.23 3.225 0 4.605-2.805 5.625-5.475 5.925.435.375.81 1.095.81 2.22 0 1.605-.015 2.895-.015 3.3 0 .315.225.69.825.57A12.02 12.02 0 0024 12c0-6.63-5.37-12-12-12z"/></svg></a>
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
    <button id="mf"><svg class="ic"><use href="#i-img"/></svg> Frames</button>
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
    <button class="fchip" data-f="frames">Frames</button>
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
    <h3>Cookies (YouTube · Pinterest · Instagram)</h3>
    <p>Server IPs get bot-checked by YouTube and login-walled by Pinterest.
      Export a <b>cookies.txt</b> from your logged-in browser (Netscape
      format), then either paste its contents into the <b>COOKIES_TXT</b>
      environment variable (Render) or set <b>COOKIES_FILE=cookies.txt</b>
      next to app.py (local). Exports from YouTube, Pinterest and Instagram
      can be combined into one file.</p>
    <p>Status: <span class="tag" id="setCookies">…</span></p>
    <p>JS runtime: <span class="tag" id="setNode">…</span> · challenge
      solver ejs: <span class="tag" id="setEjs">…</span></p>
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
async function post(u,b){const r=await fetch(u,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(b)});
const j=await r.json();if(!r.ok)throw new Error(j.error||'Something went wrong');return j}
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
    ['frames','Frames',fc,'var(--green)','i-img']];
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
    INFO=info;CUR_URL=url;MODE=info.is_image?'frames':'video';SEL_H='';$('rmsg').textContent='';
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
  if(INFO.count>1)bits.push(INFO.count+' slides');
  if(INFO.width&&INFO.height)bits.push(INFO.width+' x '+INFO.height);
  if(INFO.fps)bits.push(Math.round(INFO.fps)+' fps');
  if(!INFO.width&&INFO.duration)bits.push(fmtT(INFO.duration));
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
  $('mv').classList.toggle('on',MODE==='video');
  $('ma').classList.toggle('on',MODE==='audio');
  $('mf').classList.toggle('on',MODE==='frames');
  $('qblock').style.display=MODE==='video'?'':'none';
}
$('mv').onclick=()=>{MODE='video';updateSeg();updateSize()};
$('ma').onclick=()=>{MODE='audio';updateSeg();updateSize()};
$('mf').onclick=()=>{MODE='frames';updateSeg();updateSize()};
function updateSize(){
  let label='Download';
  const S=INFO.sizes||{};
  if(MODE==='audio'){
    if(INFO.audio_size)label='Download · about '+fmtMB(INFO.audio_size);
  }else if(MODE==='frames'){
    label='Download Frames';
  }else{
    let v=S[String(SEL_H)]||0;
    if(!v){const nums=Object.values(S);v=nums.length?Math.max(...nums):0}
    if(v){const tot=v+(INFO.audio_size||0);label='Download · about '+fmtMB(tot)}
  }
  $('dl').innerHTML=`<svg class="ic" style="width:17px;height:17px"><use href="#i-dl"/></svg> ${label}`;
}
async function loadCollSelect(){
  const categories=['Videos','Audios','Frames','Unsorted'];
  if(!categories.includes(COLL))COLL='Unsorted';
  $('coll').innerHTML=categories.map(n=>`<option${n===COLL?' selected':''}>${n}</option>`).join('');
}
$('coll').onchange=()=>{COLL=$('coll').value};
$('dl').onclick=async()=>{
  $('dl').disabled=true;$('rmsg').textContent='';
  try{const {job_id}=await post('/api/download',{url:CUR_URL,mode:MODE,height:SEL_H,collection:$('coll').value});
    JOB=job_id;startSaving()}
  catch(e){$('rmsg').textContent=e.message}
  $('dl').disabled=false};

/* ---------------- saving ---------------- */
function setRow(n,state,text){const el=$('ck'+n);el.className='ck st-'+state;
  if(text!==undefined)$('ck'+n+'s').textContent=text}
function startSaving(){
  const p=INFO.platform||'';
  $('svtitle').textContent=INFO.title||'Untitled';
  $('svmeta').textContent=`${PLATFORM[p]||'Video'} · ${MODE==='audio'?'MP3':'MP4'}${MODE==='video'&&SEL_H?' '+SEL_H+'p':''}`;
  const th=$('svthumb');th.style.background=PCOLOR[p]||'var(--violet)';
  th.innerHTML=INFO.thumbnail?`<img src="${INFO.thumbnail}" alt="">`:(MODE==='audio'?'♪':'<svg class="ic"><use href="#i-play"/></svg>');
  $('ck2l').textContent=MODE==='audio'?'Downloading audio':'Downloading video';
  $('ck3l').textContent=MODE==='audio'?'Converting to MP3':'Joining video and audio';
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
      const nf=(j.files||[]).length;
      $('savebtn').href='/api/file/'+JOB+(nf>1?'?zip=1':'');
      $('savebtn').textContent=nf>1?('⬇ Save all '+nf+' files (ZIP)'):'⬇ Save file';
      $('savebtn').style.display='';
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
  $('unthumb').style.background=nx.mode==='audio'?'var(--sun)':nx.mode==='frames'?'var(--green)':(p.includes('instagram')?'var(--violet)':p.includes('pinterest')?'var(--green)':'var(--pink)');
  $('unthumb').textContent=nx.mode==='audio'?'♪':nx.mode==='frames'?'🖼':'▶';
  $('untitle').textContent=nx.title||nx.url;
  $('unmeta').textContent=`${plat} · ${nx.mode==='audio'?'MP3':nx.mode==='frames'?'Frames':'MP4'} · waiting`;
  $('upnextbox').style.display=''}
  catch(e){$('upnextbox').style.display='none'}}
$('keepbtn').onclick=()=>{clearInterval(POLL);show('home')};
$('svclose').onclick=()=>{clearInterval(POLL);show('home')};

/* ---------------- library ---------------- */
let LIB=[],FILT='all',Q='';
function libFiltered(){
  return LIB.filter(it=>{
    if(FILT==='video'&&!(it.mode==='video'))return false;
    if(FILT==='audio'&&!(it.mode==='audio'))return false;
    if(FILT==='frames'&&!(it.mode==='frames'))return false;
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
  const items=libFiltered();
  if(window._collFilter){
    const bar=document.createElement('div');bar.className='fchips';
    bar.innerHTML=`<button class="fchip on" onclick="window._collFilter=null;renderLib()">✕ ${window._collFilter}</button>`;
    $('liblist').innerHTML='';$('liblist').appendChild(bar);
  }
  const html=items.map(it=>{
    const col=it.platform==='youtube'?'var(--pink)':it.platform==='instagram'?'var(--violet)':it.platform==='pinterest'?'var(--green)':'var(--sun)';
    const glyph=it.mode==='audio'?'♪':it.mode==='frames'?'🖼':'▶';
    const plat=it.platform==='youtube'?'YouTube':it.platform==='instagram'?'Instagram':it.platform==='pinterest'?'Pinterest':'File';
    const q=(it.height?' '+it.height+'p':'');
    const ext=(it.ext||'').toUpperCase();
    const fresh=it.ts&&(Date.now()/1000-it.ts<21600);
    return `<div class="card litem">
      <a class="lthumb" style="background:${col};text-decoration:none;color:${it.platform==='youtube'||it.platform==='instagram'?'#fff':'var(--ink)'}" href="/api/file/${it.id}?f=${encodeURIComponent(it.file)}" title="Save file">
        ${it.thumb?`<img src="${it.thumb}" alt="">`:glyph}</a>
      <a class="lmain" href="/api/file/${it.id}?f=${encodeURIComponent(it.file)}" style="text-decoration:none;color:inherit">
        <div class="lname">${esc(it.name)}</div>
        <div class="lmeta">${plat} · ${ext}${q} · ${fmtMB(it.size)}</div>
        ${fresh?'<span class="justsaved">JUST SAVED</span>':''}
      </a>
      <a class="lmore" href="/api/file/${it.id}?f=${encodeURIComponent(it.file)}" title="Save file">⋮</a>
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
    const meta=[j.mode==='audio'?'MP3':j.mode==='frames'?'Frames':'MP4',j.collection?('→ '+j.collection):''].filter(Boolean).join(' · ');
    return `<div class="card qcard">
      <div class="qtop"><div class="qname">${esc(j.title||j.url||'')}</div>${stat}</div>
      <p class="qmeta">${meta}</p>
      ${active?`<div class="qbar"><div style="width:${j.percent||0}%"></div></div><div class="qpct">${Math.round(j.percent||0)}%</div>`:''}
      ${j.error?`<div class="qerr">${esc(j.error)}</div>`:''}
      ${j.status==='done'?`<a class="qsave" href="/api/file/${j.job_id}${(j.files||[]).length>1?'?zip=1':''}">⬇ Save${(j.files||[]).length>1?' all ('+(j.files).length+')':' file'}</a>`:''}
    </div>`}).join('')}
  catch(e){$('qlist').innerHTML='<div class="empty">Could not load the queue.</div>'}}

/* ---------------- settings ---------------- */
async function loadSettings(){
  try{const s=await(await fetch('/api/settings')).json();
  $('setYtdlp').textContent=s.ytdlp;
  const f=$('setFfmpeg');f.textContent=s.ffmpeg?'installed':'missing';f.className='tag'+(s.ffmpeg?'':' off');
  const c=$('setCookies');c.textContent=s.cookies_set?(s.cookies_source==='path'?'set (file)':'set (env)'):'not set';c.className='tag'+(s.cookies_set?'':' off');
  const n=$('setNode');n.textContent=s.node?('node '+s.node):(s.deno?('deno '+s.deno):'missing');n.className='tag'+((s.node||s.deno)?'':' off');
  const e=$('setEjs');e.textContent=s.ejs||'missing';e.className='tag'+(s.ejs?'':' off');
  $('setDir').textContent=s.download_dir;
  $('setSize').textContent=fmtMB(s.size)}
  catch(e){}}

/* ---------------- boot ---------------- */
const pend=sessionStorage.getItem('rs_pending');
if(pend){sessionStorage.removeItem('rs_pending');
  try{const {url,info}=JSON.parse(pend);$('url').value=url;INFO=info;CUR_URL=url;MODE=info.is_image?'frames':'video';SEL_H='';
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
<title>Reeldrop — Library</title>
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
font-size:14px;box-shadow:2px 2px 0 var(--ink);display:flex;align-items:center;gap:8px}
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
</svg>

<div class="layout">
  <!-- ============ SIDEBAR ============ -->
  <aside class="side">
    <div class="logo">
      <a href="/" style="text-decoration:none;color:inherit;display:flex;align-items:center;gap:10px">
        <span class="logomark"><svg viewBox="0 0 48 48" fill="none"><rect width="48" height="48" rx="11" fill="#FFD21F"/><path d="M13 11h22l-11 19z" fill="#FF4F7B" stroke="#111111" stroke-width="3" stroke-linejoin="round"/><rect x="13" y="35" width="22" height="4" rx="2" fill="#111111"/></svg></span>
        Reeldrop
      </a>
    </div>
    <a href="https://github.com/yuragi-z" target="_blank" rel="noopener noreferrer" title="GitHub" class="newbtn" style="display:flex;align-items:center;gap:8px;text-decoration:none"><svg width="18" height="18" viewBox="0 0 24 24" fill="currentColor"><path d="M12 0C5.37 0 0 5.37 0 12c0 5.31 3.435 9.795 8.205 11.385.6.105.825-.255.825-.57 0-.285-.015-1.23-.015-2.235-3.015.555-3.795-.735-4.035-1.41-.135-.345-.72-1.41-1.23-1.695-.42-.225-1.02-.78-.015-.795.945-.015 1.62.87 1.845 1.23 1.08 1.815 2.805 1.305 3.495.99.105-.78.42-1.305.765-1.605-2.67-.3-5.46-1.335-5.46-5.925 0-1.305.465-2.385 1.23-3.225-.12-.3-.54-1.53.12-3.18 0 0 1.005-.315 3.3 1.23.96-.27 1.98-.405 3-.405s2.04.135 3 .405c2.295-1.56 3.3-1.23 3.3-1.23.66 1.65.24 2.88.12 3.18.765.84 1.23 1.905 1.23 3.225 0 4.605-2.805 5.625-5.475 5.925.435.375.81 1.095.81 2.22 0 1.605-.015 2.895-.015 3.3 0 .315.225.69.825.57A12.02 12.02 0 0024 12c0-6.63-5.37-12-12-12z"/></svg> GitHub</a>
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
      Frames <span class="cnt" id="cntF">0</span>
    </button>
    <div class="storage">
      <div class="srow"><span>Storage</span><span id="ssize">0 MB</span></div>
      <div class="sbar"><div id="sfill"></div></div>
    </div>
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
      <button class="fchip on" data-p="all">All</button>
      <button class="fchip" data-p="youtube">YouTube</button>
      <button class="fchip" data-p="instagram">Instagram</button>
      <button class="fchip" data-p="pinterest">Pinterest</button>
      <span class="sortchip"><svg class="ic" style="width:15px;height:15px"><use href="#i-sort"/></svg> Newest first</span>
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
        <span class="tchip y">Video MP4</span><span class="tchip">Audio MP3</span><span class="tchip">Frames</span>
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
        <button id="mmf"><svg class="ic"><use href="#i-img"/></svg> Frames</button>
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

<script>
const $=i=>document.getElementById(i);
const $$=i=>document.querySelectorAll(i);
const IMG_EXTS=['png','jpg','jpeg','webp','gif'];
const PLATFORM={youtube:'YouTube video',instagram:'Instagram Reel',pinterest:'Pinterest pin'};
const PCOLOR={youtube:'var(--pink)',instagram:'var(--violet)',pinterest:'var(--green)'};
let LIB=[],FILT='video',PLAT='all',Q='';
let INFO=null,CUR_URL='',MODE='video',SEL_H='',COLL='Unsorted',JOB=null,POLL=null;
const fmtT=s=>(s==null?'':`${Math.floor(s/60)}:${String(Math.floor(s%60)).padStart(2,'0')}`);
const fmtMB=b=>b>=1073741824?(b/1073741824).toFixed(1)+' GB':b>=1048576?(b/1048576).toFixed(b<10485760?1:0)+' MB':Math.max(1,Math.round(b/1024))+' KB';
const esc=s=>String(s).replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
async function post(u,b){const r=await fetch(u,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(b)});
const j=await r.json();if(!r.ok)throw new Error(j.error||'Something went wrong');return j}
const isType=it=>FILT==='frames'?IMG_EXTS.includes((it.ext||'').toLowerCase()):it.mode===FILT;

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
  const names={video:'Videos',audio:'Audios',frames:'Frames'};
  const items=LIB.filter(it=>{
    if(!isType(it))return false;
    if(PLAT!=='all'&&it.platform!==PLAT)return false;
    if(Q&&!(it.name||'').toLowerCase().includes(Q))return false;
    return true});
  const typeItems=LIB.filter(isType);
  const totalSize=typeItems.reduce((a,b)=>a+b.size,0);
  $('head').textContent=names[FILT];
  $('subhead').textContent=`${typeItems.length} ${names[FILT].toLowerCase()} · ${fmtMB(totalSize)}`;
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
    return `<a class="gcard" href="/api/file/${it.id}?f=${encodeURIComponent(it.file)}" title="Save file">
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
$$('.side .trow').forEach(b=>b.onclick=()=>{FILT=b.dataset.f;
  $$('.side .trow').forEach(x=>x.classList.toggle('on',x===b));render()});
$$('#fchips .fchip').forEach(b=>b.onclick=()=>{PLAT=b.dataset.p;
  $$('#fchips .fchip').forEach(x=>x.classList.toggle('on',x===b));render()});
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
  $('dlmeta').textContent=`${plat} · ${act.mode==='audio'?'MP3':act.mode==='frames'?'Frames':'MP4'}${act.height?' '+act.height+'p':''} · ${act.status==='processing'?'Joining video and audio':act.status==='queued'?'Waiting':'Downloading'}`;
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
    INFO=info;CUR_URL=url;MODE=info.is_image?'frames':'video';SEL_H='';$('mrmsg').textContent='';
    m.textContent='';renderReady();$('mform').style.display='none';$('mready').style.display=''}
  catch(e){m.className='msg err';m.textContent=e.message}
  $('mgo').disabled=false}
$('mgo').onclick=doFetch;
$('murl').addEventListener('keydown',e=>{if(e.key==='Enter')doFetch()});

function renderReady(){
  const p=INFO.platform||'';
  $('mpbadge').textContent=PLATFORM[p]||'Video';
  $('mptitle').textContent=INFO.title||'Untitled';
  const bits=[];
  if(INFO.uploader)bits.push('@'+INFO.uploader);
  if(INFO.count>1)bits.push(INFO.count+' slides');
  if(INFO.width&&INFO.height)bits.push(INFO.width+' x '+INFO.height);
  if(INFO.fps)bits.push(Math.round(INFO.fps)+' fps');
  if(!INFO.width&&INFO.duration)bits.push(fmtT(INFO.duration));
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
  $('mmv').classList.toggle('on',MODE==='video');
  $('mma').classList.toggle('on',MODE==='audio');
  $('mmf').classList.toggle('on',MODE==='frames');
  $('mqblock').style.display=MODE==='video'?'':'none';
}
$('mmv').onclick=()=>{MODE='video';updateSeg();updateSize()};
$('mma').onclick=()=>{MODE='audio';updateSeg();updateSize()};
$('mmf').onclick=()=>{MODE='frames';updateSeg();updateSize()};
function updateSize(){
  let label='Download';
  const S=INFO.sizes||{};
  if(MODE==='audio'){if(INFO.audio_size)label='Download · about '+fmtMB(INFO.audio_size)}
  else if(MODE==='frames'){label='Download Frames'}
  else{let v=S[String(SEL_H)]||0;
    if(!v){const nums=Object.values(S);v=nums.length?Math.max(...nums):0}
    if(v){const tot=v+(INFO.audio_size||0);label='Download · about '+fmtMB(tot)}}
  $('mdl').innerHTML=`<svg class="ic" style="width:17px;height:17px"><use href="#i-dl"/></svg> ${label}`;
}
async function loadCollSelect(){
  const categories=['Videos','Audios','Frames','Unsorted'];
  if(!categories.includes(COLL))COLL='Unsorted';
  $('mcoll').innerHTML=categories.map(n=>`<option${n===COLL?' selected':''}>${n}</option>`).join('');
}
$('mcoll').onchange=()=>{COLL=$('mcoll').value};
$('mdl').onclick=async()=>{
  $('mdl').disabled=true;$('mrmsg').textContent='';
  try{const {job_id}=await post('/api/download',{url:CUR_URL,mode:MODE,height:SEL_H,collection:$('mcoll').value});
    JOB=job_id;startSaving()}
  catch(e){$('mrmsg').textContent=e.message}
  $('mdl').disabled=false};

/* ---------------- saving ---------------- */
function setRow(n,state,text){const el=$('mck'+n);el.className='ck st-'+state;
  if(text!==undefined)$('mck'+n+'s').textContent=text}
function startSaving(){
  const p=INFO.platform||'';
  $('mstitle').textContent=INFO.title||'Untitled';
  $('msmeta').textContent=`${PLATFORM[p]||'Video'} · ${MODE==='audio'?'MP3':'MP4'}${MODE==='video'&&SEL_H?' '+SEL_H+'p':''}`;
  $('mck2l').textContent=MODE==='audio'?'Downloading audio':'Downloading video';
  $('mck3l').textContent=MODE==='audio'?'Converting to MP3':'Joining video and audio';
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
      const mnf=(j.files||[]).length;
      $('msavebtn').href='/api/file/'+JOB+(mnf>1?'?zip=1':'');
      $('msavebtn').textContent=mnf>1?('⬇ Save all '+mnf+' files (ZIP)'):'⬇ Save file';
      $('msavebtn').style.display='';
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
  try{const {url,info}=JSON.parse(pend);INFO=info;CUR_URL=url;MODE=info.is_image?'frames':'video';SEL_H='';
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


@app.get("/")
def index():
    if _wants_app():
        return Response(PAGE_APP, mimetype="text/html")
    return Response(PAGE_LANDING, mimetype="text/html")


@app.get("/app")
def app_page():
    return Response(PAGE_APP, mimetype="text/html")


@app.get("/googleedb7a78efe60b6d9.html")
def google_verification():
    return Response("google-site-verification: googleedb7a78efe60b6d9.html", mimetype="text/plain")


@app.get("/library")
def library_page():
    return Response(PAGE_LIBRARY, mimetype="text/html")


if __name__ == "__main__":
    # Bound to localhost only: this is a personal tool, not a public server.
    app.run(host="127.0.0.1", port=5000, debug=False)
