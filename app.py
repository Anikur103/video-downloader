"""Video Downloader — real backend (Flask + yt-dlp).

Serves the frontend (index.html) and two API endpoints:
  GET /api/info?url=...     -> title, thumbnail, duration, formats
  GET /api/download?url=...&format_id=... -> streams the file, no long-term storage

Lawful scope only: public videos the requester owns or is licensed /
permitted to download. No login, no private videos, no DRM bypass.
Files are written to a temp dir and deleted after the response finishes.
"""
import logging
import os
import re
import shutil
import tempfile
import uuid

from flask import Flask, jsonify, request, send_from_directory, Response
from flask_cors import CORS
import yt_dlp

import analytics

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
FRONTEND_DIR = os.path.join(BASE_DIR, "frontend")

# --- error logging: console + logs/app.log (created on first run) ---
LOG_DIR = os.path.join(BASE_DIR, "logs")
os.makedirs(LOG_DIR, exist_ok=True)
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    handlers=[logging.StreamHandler(),
              logging.FileHandler(os.path.join(LOG_DIR, "app.log"), encoding="utf-8")],
)
log = logging.getLogger("video-downloader")
analytics.init_db()

app = Flask(__name__, static_folder=FRONTEND_DIR, static_url_path="")
CORS(app)  # frontend may be hosted on Netlify while backend is on Render

MAX_DURATION_SECONDS = 4 * 60 * 60  # 4 hours — reject very long videos
URL_RE = re.compile(r"^https?://[^\s/$.?#].[^\s]*$", re.IGNORECASE)

# Quality buckets shown in the UI, highest first.
TARGET_HEIGHTS = [1080, 720, 480, 360]

BASE_OPTS = {
    "quiet": True,
    "no_warnings": True,
    "noplaylist": True,
    "socket_timeout": 30,
    "retries": 2,
    "extractor_args": {"youtube": {"player_client": ["android", "web"]}},
    # "no-certifi": make yt-dlp use the system CA store instead of
    # certifi's bundle, so plain (non-impersonated) requests also work
    # behind TLS-intercepting egress proxies that use a custom CA.
    # (curl_cffi still needs certifi installed for impersonation.)
    "compat_opts": {"no-certifi"},
}

# --- Login-free bot-check workarounds (no cookies, no accounts) ---
# YouTube and Vimeo bot-check datacenter IPs ("Sign in to confirm you're
# not a bot" / "The web client only works when logged-in"). Tested
# 2026-11-30 with yt-dlp 2026.11.23, no login anywhere:
#   * YouTube: the "android" player client works intermittently on its
#     own; adding TLS impersonation (Chrome 131 on Android 14, via
#     curl_cffi) made it work repeatedly (3/3 + a second video). All
#     other clients (ios/tv/web/web_creator/mweb/android_vr/
#     mediaconnect) failed with the bot-check, with or without
#     impersonation. NOTE: yt-dlp does NOT fall through a player_client
#     list when the first client fails, so the app retries each client
#     in its own YoutubeDL call (see _extract_with_fallback).
#   * Vimeo: the vimeo.com API ("web" client) requires login and the
#     "android" client cannot fetch new OAuth tokens, but the public
#     embed player URL player.vimeo.com/video/<id> works without login
#     — provided the request uses TLS impersonation (without it, the
#     player config intermittently comes back with no formats).
#   * po_token is only used by the web-based YouTube clients; the
#     android client does not need one. Getting one without a login
#     would need a third-party BotGuard-solving service, which we do
#     not use.
try:
    from yt_dlp.networking.impersonate import ImpersonateTarget
    _IMP_CHROME_ANDROID = ImpersonateTarget("chrome", "131", "android", "14")
except Exception:  # noqa: BLE001 - impersonation is optional
    _IMP_CHROME_ANDROID = None


def _is_youtube(url):
    host = re.sub(r"^https?://(www\.)?", "", url.strip().lower()).split("/")[0]
    return "youtube.com" in host or "youtu.be" in host


def _vimeo_player_url(url):
    """Rewrite a plain vimeo.com/<id> link to the public embed player URL,
    which yt-dlp can extract without a login. Returns None for any other
    Vimeo URL shape (channels, albums, unlisted hashes, ...)."""
    m = re.match(r"^https?://(?:www\.)?vimeo\.com/(\d+)(?:[?#].*)?$",
                 url.strip(), re.IGNORECASE)
    if not m:
        return None
    return f"https://player.vimeo.com/video/{m.group(1)}"


def _attempt_opts(player_client=None, impersonate=False):
    """One attempt's yt-dlp options, derived from BASE_OPTS.

    Each attempt is its own retry (retries=0) so a chain of attempts
    stays bounded in time."""
    opts = dict(BASE_OPTS)
    opts["retries"] = 0
    if player_client is not None:
        ea = dict(opts.get("extractor_args") or {})
        yt_ea = dict(ea.get("youtube") or {})
        yt_ea["player_client"] = player_client
        ea["youtube"] = yt_ea
        opts["extractor_args"] = ea
    if impersonate and _IMP_CHROME_ANDROID is not None:
        # Must be an ImpersonateTarget object, not a string: yt-dlp
        # 2026.11.23 asserts on a plain string here.
        opts["impersonate"] = _IMP_CHROME_ANDROID
    return opts


def _extract_with_fallback(url, *, download=False, dl_opts=None):
    """Extract (and optionally download) trying login-free workarounds
    in order until one returns formats.

    Returns (info, filename_or_None); filename is set only when
    download=True (via prepare_filename, as before). Raises the last
    yt-dlp error if every attempt fails, so callers keep their existing
    error mapping. No login, cookies, or account credentials are used
    by any attempt."""
    attempts = []  # (label, effective_url, opts)
    if _is_youtube(url):
        attempts = [
            ("youtube android + impersonation",
             url, _attempt_opts(player_client=["android"], impersonate=True)),
            ("youtube android",
             url, _attempt_opts(player_client=["android"])),
            ("youtube web",
             url, _attempt_opts(player_client=["web"])),
        ]
    else:
        player_url = _vimeo_player_url(url)
        if player_url:
            attempts = [
                # The player config endpoint is TLS-fingerprint gated:
                # without impersonation it intermittently returns no
                # formats; with it, it worked repeatedly.
                ("vimeo player url + impersonation",
                 player_url, _attempt_opts(impersonate=True)),
                ("vimeo player url", player_url, _attempt_opts()),
                ("vimeo original url", url, _attempt_opts()),
            ]
        else:
            attempts = [("default", url, _attempt_opts())]
    # Drop impersonated attempts when impersonation is unavailable
    # (curl_cffi missing), so they don't duplicate a plain attempt.
    attempts = [a for a in attempts
                if "impersonate" in a[2] or "impersonation" not in a[0]]

    last_exc = None
    errors = []
    for label, eff_url, opts in attempts:
        if download and dl_opts:
            opts = dict(opts)
            opts.update(dl_opts)
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(eff_url, download=download)
                if not info:
                    raise RuntimeError("No video found at this link.")
                if not download and not (info.get("formats") or []):
                    raise RuntimeError(
                        "No downloadable formats found for this video.")
                filename = ydl.prepare_filename(info) if download else None
            if eff_url != url:
                info["webpage_url"] = url  # report the user's link
            log.info("extract ok via %s url=%s", label, url)
            return info, filename
        except Exception as exc:  # noqa: BLE001 - try the next attempt
            last_exc = exc
            errors.append(exc)
            log.warning("extract via %s failed url=%s err=%s", label, url, exc)
    # All attempts failed: report the most specific error, not just the
    # last one. (E.g. for Vimeo the final "original url" attempt always
    # fails with login_required, which would hide a more accurate DRM
    # error from the player-url attempts.)
    for exc in errors:
        if _clean_error(exc)[0] != "login_required":
            raise exc
    raise last_exc


def _clean_error(exc):
    """Map yt-dlp errors to a short, user-facing message + error code."""
    msg = str(exc) or "Download failed."
    low = msg.lower()
    # NOTE: use word boundaries — naive substring checks misfire
    # ("webpage" contains "age", "download" contains "load", ...).
    def has(*words):
        return any(re.search(r"\b" + re.escape(w) + r"\b", low) for w in words)
    if "unsupported url" in low or "no video" in low or "not a valid" in low:
        return "unsupported", "This link is not supported. Paste a link to a public video."
    if "no downloadable formats" in low:
        return "unsupported", "No downloadable formats found for this video."
    if "http error 404" in low or "http error 410" in low or has("removed", "deleted"):
        return "unavailable", "This video is unavailable or has been removed."
    if has("private"):
        return "private", "This video is private. Only public videos can be downloaded."
    if has("login", "sign in", "cookies") or re.search(
            r"\bage[- ](?:restricted|check|verification|gate)\b", low):
        return "login_required", "This video needs a login or age check. It cannot be downloaded here."
    if has("drm"):
        return "drm", "This video is DRM-protected and cannot be downloaded."
    if has("unavailable"):
        return "unavailable", "This video is unavailable or has been removed."
    if "too large" in low or "file is too big" in low:
        return "too_large", "This video is too large to download on the free plan."
    # Strip yt-dlp's verbose "ERROR: " prefix and trailing detail.
    msg = re.sub(r"^(ERROR:\s*)", "", msg).strip()
    if len(msg) > 180:
        msg = msg[:177] + "..."
    return "failed", msg or "Download failed. Try another link."


def _platform_name(url):
    """Short platform label from a URL host, for analytics only."""
    host = re.sub(r"^https?://(www\.)?", "", url.strip().lower()).split("/")[0]
    for key, name in [
        ("youtube", "YouTube"), ("youtu.be", "YouTube"),
        ("facebook", "Facebook"), ("instagram", "Instagram"),
        ("tiktok", "TikTok"), ("twitter", "X (Twitter)"), ("x.com", "X (Twitter)"),
        ("vimeo", "Vimeo"), ("dailymotion", "Dailymotion"),
        ("reddit", "Reddit"), ("twitch", "Twitch"), ("soundcloud", "SoundCloud"),
    ]:
        if key in host:
            return name
    return "Any Site"


def _valid_url(url):
    return bool(url) and bool(URL_RE.match(url.strip()))


def _fmt_size(filesize, filesize_approx):
    n = filesize or filesize_approx
    if not n:
        return ""
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024:
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024.0
    return f"{n:.1f} TB"


def _pick_formats(info):
    """Collapse yt-dlp's format list into one combined video+audio entry
    per target height, plus audio-only MP3 entries."""
    formats = info.get("formats") or []
    best_by_height = {}  # height -> (filesize, format_dict)
    audio_only = []
    for f in formats:
        if f.get("vcodec") in (None, "none"):
            # audio-only candidate
            if f.get("acodec") not in (None, "none"):
                audio_only.append(f)
            continue
        h = f.get("height")
        if not h:
            continue
        # Prefer a format that already has audio, then the largest filesize.
        score = (1 if f.get("acodec") not in (None, "none") else 0,
                 f.get("filesize") or f.get("filesize_approx") or 0)
        prev = best_by_height.get(h)
        if prev is None or score > prev[0]:
            best_by_height[h] = (score, f)

    out = []
    for target in TARGET_HEIGHTS:
        # Use the closest available height at or below the target.
        candidates = [(h, v) for h, v in best_by_height.items() if h <= target]
        if not candidates:
            continue
        h, (_, f) = max(candidates, key=lambda kv: kv[0])
        if any(x["label"] == f"{h}p" for x in out):
            continue
        out.append({
            "format_id": f["format_id"],
            "label": f"{h}p",
            "ext": "mp4",
            "kind": "video",
            "height": h,
            "size": _fmt_size(f.get("filesize"), f.get("filesize_approx")),
            "best": h == max(x["height"] for x in out) if out else True,
        })
    # Mark the highest available as best.
    if out:
        top = max(out, key=lambda x: x["height"])
        for x in out:
            x["best"] = (x is top)
    # Audio: one MP3 entry (backend converts bestaudio to mp3).
    if audio_only or out:
        best_audio = max(audio_only or [], key=lambda f: f.get("abr") or 0,
                         default=None)
        abr = int(best_audio.get("abr") or 128) if best_audio else 128
        out.append({
            "format_id": "bestaudio",
            "label": "MP3",
            "ext": "mp3",
            "kind": "audio",
            "height": 0,
            "size": "",
            "abr": min(abr, 320),
            "best": False,
        })
    return out


@app.route("/health")
def health():
    return jsonify({"ok": True})


@app.route("/api/health")
def api_health():
    """Health check for uptime monitors / Render."""
    try:
        stats = analytics.get_stats()
        db_ok = True
    except Exception:  # noqa: BLE001
        db_ok = False
        stats = None
    status = 200 if db_ok else 503
    return jsonify({"ok": db_ok, "db": db_ok,
                    "total_visitors": (stats or {}).get("total_visitors")}), status


@app.route("/robots.txt")
def robots():
    return Response("User-agent: *\nAllow: /\nSitemap: /sitemap.xml\n",
                    mimetype="text/plain")


@app.route("/sitemap.xml")
def sitemap():
    base = request.host_url.rstrip("/")
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
        f'  <url><loc>{base}/</loc><changefreq>weekly</changefreq>'
        '<priority>1.0</priority></url>\n'
        '</urlset>\n'
    )
    return Response(xml, mimetype="application/xml")


@app.route("/api/track", methods=["POST"])
def api_track():
    """Record a page view. Body JSON: {"page": "/", "referrer": "..."}.
    No cookies, no personal data — IP is stored only as a short hash."""
    data = request.get_json(silent=True) or {}
    try:
        analytics.track_pageview(
            page=(data.get("page") or "/")[:200],
            referrer=(data.get("referrer") or "")[:500],
            user_agent=request.headers.get("User-Agent", ""),
            ip=request.headers.get("X-Forwarded-For", request.remote_addr or "").split(",")[0].strip(),
        )
    except Exception:  # noqa: BLE001 - tracking must never break the site
        log.exception("track pageview failed")
    return jsonify({"ok": True})


@app.route("/api/admin/stats")
def api_admin_stats():
    """Visitor + download stats for the Admin Dashboard."""
    try:
        return jsonify({"ok": True, **analytics.get_stats()})
    except Exception:  # noqa: BLE001
        log.exception("admin stats failed")
        return jsonify({"ok": False, "error": "failed",
                        "message": "Stats are unavailable right now."}), 500


@app.route("/")
def index():
    return send_from_directory(FRONTEND_DIR, "index.html")


@app.route("/api/info")
def api_info():
    url = (request.args.get("url") or "").strip()
    if not url:
        return jsonify({"ok": False, "error": "empty",
                        "message": "Please paste a video link first."}), 400
    if not _valid_url(url):
        return jsonify({"ok": False, "error": "invalid",
                        "message": "Please enter a valid link starting with http:// or https://"}), 400
    try:
        info, _ = _extract_with_fallback(url)
    except Exception as exc:  # noqa: BLE001 - surface as clean API error
        code, message = _clean_error(exc)
        log.warning("info failed url=%s code=%s err=%s", url, code, exc)
        return jsonify({"ok": False, "error": code, "message": message}), 422

    if not info:
        return jsonify({"ok": False, "error": "unsupported",
                        "message": "No video found at this link."}), 422
    duration = info.get("duration") or 0
    if duration and duration > MAX_DURATION_SECONDS:
        return jsonify({"ok": False, "error": "too_long",
                        "message": "This video is longer than 4 hours and cannot be downloaded here."}), 422
    formats = _pick_formats(info)
    if not formats:
        return jsonify({"ok": False, "error": "unsupported",
                        "message": "No downloadable formats found for this video."}), 422

    return jsonify({
        "ok": True,
        "title": info.get("title") or "Video",
        "thumbnail": info.get("thumbnail") or "",
        "duration": duration,
        "uploader": info.get("uploader") or info.get("channel") or "",
        "webpage_url": info.get("webpage_url") or url,
        "formats": formats,
    })


@app.route("/api/download")
def api_download():
    url = (request.args.get("url") or "").strip()
    format_id = (request.args.get("format_id") or "").strip()
    if not url:
        return jsonify({"ok": False, "error": "empty",
                        "message": "Please paste a video link first."}), 400
    if not _valid_url(url):
        return jsonify({"ok": False, "error": "invalid",
                        "message": "Please enter a valid link starting with http:// or https://"}), 400
    if not format_id or not re.fullmatch(r"[A-Za-z0-9_\-+]+", format_id):
        return jsonify({"ok": False, "error": "invalid",
                        "message": "Please pick a quality first."}), 400

    tmpdir = tempfile.mkdtemp(prefix="vd-")
    is_audio = format_id == "bestaudio"

    if is_audio:
        fmt = "bestaudio/best"
        postprocessors = [{
            "key": "FFmpegExtractAudio",
            "preferredcodec": "mp3",
            "preferredquality": "192",
        }]
        ext = "mp3"
    else:
        # format_id + bestaudio merges to a single mp4 via ffmpeg.
        fmt = f"{format_id}+bestaudio/best"
        postprocessors = [{
            "key": "FFmpegVideoConvertor",
            "preferedformat": "mp4",
        }]
        ext = "mp4"

    dl_opts = {
        "format": fmt,
        "outtmpl": os.path.join(tmpdir, "%(title).80s.%(ext)s"),
        "postprocessors": postprocessors,
        "restrictfilenames": True,
    }
    if not is_audio:
        dl_opts["merge_output_format"] = "mp4"

    try:
        info, filename = _extract_with_fallback(url, download=True, dl_opts=dl_opts)
        # Post-processing may change the extension (mp4/mp3).
        base, _ = os.path.splitext(filename)
        candidates = [filename, base + "." + ext]
        filepath = next((c for c in candidates if os.path.exists(c)), None)
        if filepath is None:
            files = os.listdir(tmpdir)
            filepath = os.path.join(tmpdir, files[0]) if files else None
        if not filepath or not os.path.exists(filepath):
            raise RuntimeError("Download finished but no file was produced.")
        if os.path.getsize(filepath) == 0:
            raise RuntimeError("Downloaded file is empty.")
    except Exception as exc:  # noqa: BLE001
        shutil.rmtree(tmpdir, ignore_errors=True)
        code, message = _clean_error(exc)
        log.warning("download failed url=%s format=%s code=%s err=%s",
                    url, format_id, code, exc)
        try:
            analytics.track_download(_platform_name(url), format_id,
                                     "audio" if is_audio else "video", "failed")
        except Exception:  # noqa: BLE001
            pass
        return jsonify({"ok": False, "error": code, "message": message}), 422

    download_name = os.path.basename(filepath)
    try:
        analytics.track_download(_platform_name(url), format_id,
                                 "audio" if is_audio else "video", "done")
    except Exception:  # noqa: BLE001
        pass
    log.info("download ok url=%s format=%s file=%s", url, format_id, download_name)

    # Stream the file in chunks and delete the temp dir when streaming
    # finishes (a generator's finally runs after the WSGI server has
    # iterated the whole response — send_file + after-request cleanup
    # deletes the file before it is streamed).
    file_size = os.path.getsize(filepath)

    def _stream():
        try:
            with open(filepath, "rb") as f:
                while True:
                    chunk = f.read(1024 * 1024)
                    if not chunk:
                        break
                    yield chunk
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)

    return Response(
        _stream(),
        mimetype="audio/mpeg" if is_audio else "video/mp4",
        headers={
            "Content-Disposition": f'attachment; filename="{download_name}"',
            "Content-Length": str(file_size),
        },
    )


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "5000"))
    app.run(host="0.0.0.0", port=port)
