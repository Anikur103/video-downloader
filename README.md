# Video Downloader — Real Site

Paste a video link, pick a quality, download the file. Same design as the
approved demo, now wired to a real Python + yt-dlp backend.

## Lawful use

Only download public videos you own or are licensed / permitted to
download. Private videos, login-required videos, age-restricted videos and
DRM-protected videos are rejected by the backend — it does not bypass
privacy, logins, or DRM. Do not use this to download other people's
copyrighted content without permission.

## Project layout

```
real-site/
  app.py              Flask backend (serves frontend + /api/*)
  frontend/index.html Real frontend (same design as the approved demo)
  requirements.txt    flask, flask-cors, yt-dlp, gunicorn
  Procfile            gunicorn start command (Render / Heroku style)
  render.yaml         Render free web service definition
  transform_frontend.py  Regenerates frontend/index.html from the demo file
```

## API

- `GET /health` and `GET /api/health` → `{"ok": true, "db": true, ...}`
  (use `/api/health` for uptime monitors / Render health checks).
- `GET /api/info?url=<video link>` → title, thumbnail, duration, uploader,
  and `formats[]` (`format_id`, `label` like `1080p` / `MP3`, `kind`,
  `height`, `size`, `best`).
- `GET /api/download?url=<link>&format_id=<id>` → streams the file as an
  attachment. Video is merged to MP4 (ffmpeg); audio is converted to MP3.
  Files are written to a temp dir and deleted after the response.
- `POST /api/track` → records a page view (page, referrer; IP stored only
  as a short hash, no cookies).
- `GET /api/admin/stats` → visitor/download stats for the Admin Dashboard:
  total visitors, visitors today, total page views, total downloads,
  downloads today, per-day visitors/downloads for 7 days, top referrers,
  top pages, recent downloads.
- `GET /robots.txt`, `GET /sitemap.xml` (sitemap host follows the request).

Error responses are JSON: `{"ok": false, "error": "<code>", "message": "..."}`
with codes `empty`, `invalid`, `unsupported`, `private`, `login_required`,
`drm`, `unavailable`, `too_long`, `too_large`, `failed`.

Limits: videos over 4 hours are rejected; max 2 workers / 4 threads on the
free Render plan, so concurrent downloads are limited.

## Visitor analytics

Built in, no third-party service needed. The backend stores page views and
downloads in SQLite (`analytics.py`, DB file `analytics.db`, git-ignored).
The Admin Dashboard shows live numbers: total visitors, visitors today,
page views, downloads, a 7-day visitors chart, top referrers, top pages,
and recent downloads. A "visitor" is one IP per day (hashed, no personal
data stored).

Optional Google Analytics: set `window.GA_ID = "G-XXXXXXX"` in the
`<script>` block at the top of `frontend/index.html`. Leave it empty to
disable it.

## SEO

`frontend/index.html` includes: keyword-targeted title and meta
description ("video download", "YouTube video download", "Facebook video
download", "TikTok video download", "Instagram video download"), keywords
meta, Open Graph + Twitter cards, canonical URL (set automatically to the
live origin at runtime), `robots.txt`, `sitemap.xml`, JSON-LD
`WebApplication` structured data, semantic headings, responsive
mobile-friendly layout, and no render-blocking bloat. No ranking position
is promised — ranking is competitive and takes time; these are best
practices. After deploying, set the real domain in the canonical/OG tags
if it differs, and submit the sitemap in Google Search Console.

## Run locally

```bash
cd real-site
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python app.py        # serves http://localhost:5000
```

Open http://localhost:5000, paste a public video link, pick a quality,
download. `ffmpeg` must be installed (used to merge video+audio to MP4
and convert audio to MP3).

## Deploy — free

### 1. Backend on Render (free)

1. Push this `real-site/` folder to a GitHub repo (e.g. `video-downloader`).
2. At https://dashboard.render.com → **New → Web Service** → connect the repo.
3. Render detects `render.yaml` (or set manually):
   - **Build command:** `pip install -r requirements.txt`
   - **Start command:** `gunicorn -w 2 --threads 4 -b 0.0.0.0:$PORT app:app`
   - **Plan:** Free. **Root directory:** the folder containing `app.py`
     (repo root if the repo is only this folder).
4. Deploy. Note the URL, e.g. `https://video-downloader-backend.onrender.com`.
   First request after idle takes ~30–60 s (free plan sleeps after 15 min).

### 2. Frontend on Netlify (free)

1. Open https://app.netlify.com/drop while signed in.
2. Drag the `frontend/` folder onto the page.
3. Netlify gives a URL like `https://<random>.netlify.app`.
4. **Connect it to the backend:** in `frontend/index.html`, before the
   main `<script>`, add:
   ```html
   <script>window.BACKEND_URL = "https://video-downloader-backend.onrender.com";</script>
   ```
   then re-upload the folder (drag the folder again onto the same site in
   Netlify → **Deploys** → drag-and-drop, or use Netlify CLI:
   `netlify deploy --prod --dir frontend`).

   Alternatively, serve the frontend from the Flask backend itself — it
   already serves `frontend/index.html` at `/`, so the Render URL alone is
   a working site with no Netlify step needed.

## Known limits

- YouTube quality from datacenter IPs: YouTube currently only serves the
  360p progressive format to unauthenticated requests from datacenter IPs
  (tested 2026-11-30: android/web/ios/tv/web_creator clients all either
  return only 360p or demand sign-in). The backend returns whatever
  qualities YouTube makes available and merges them to MP4, so on a
  residential IP or Render the same code may offer 720p/1080p. This is a
  YouTube-side limit, not a bug in this code — do not work around it with
  logins or cookies.
- YouTube / Instagram / TikTok / Facebook change their players often;
  if a site stops working, update yt-dlp (`pip install -U yt-dlp`) and
  redeploy — no code change is usually needed.
- Free Render sleeps after 15 min idle (slow first download) and has
  512 MB RAM / shared CPU; large 1080p downloads can take a while.
- Some sites (Instagram, TikTok, Facebook) may block datacenter IPs or
  require login for some videos; those links return `login_required` /
  `unsupported` instead of a file.
- Errors are logged to `logs/app.log` (console + file).

## Bug-test results (2026-11-30, local)

Test link: Big Buck Bunny, public domain, YouTube —
`https://www.youtube.com/watch?v=aqz-KE-bpKQ` (10:35, Blender Foundation).

- `/api/info`: title, thumbnail, uploader "Blender", duration 635 s,
  formats 360p MP4 (27.2 MB) + MP3. ✅
- `/api/download` 360p MP4: HTTP 200, 28,523,658 bytes, valid MP4
  (h264 640×360 + AAC, 634.6 s, verified with ffprobe). ✅
- `/api/download` MP3: HTTP 200, 15,231,614 bytes, valid MP3, 634.6 s. ✅
- Same MP3 download under gunicorn (production server): HTTP 200. ✅
- Empty input → 400 `empty`; invalid URL → 400 `invalid`; 404 page →
  422 `unavailable`; missing/bad `format_id` → 400; video over 4 h →
  422 `too_long` (mocked test). ✅
- Temp files: deleted after every successful download (0 left). ✅
- `/api/health`, `/robots.txt`, `/sitemap.xml`, `/api/track` +
  `/api/admin/stats` (visitor counted, per-day chart, top referrer). ✅
- Frontend: JS syntax checked, no "Demo" text or fake numbers left,
  viewport meta + 6 responsive breakpoints present. Mobile layout was
  code-checked, not browser-tested.
- Bugs found and fixed during testing: (1) error-message classifier
  mislabelled 404 pages as `login_required` (substring "age" matched
  "webpage") — fixed with word-boundary checks and 404-first ordering.
  (2) Download crashed with HTTP 500 (`download_name` used before
  assignment) — fixed. (3) Temp files were not deleted after download
  (cleanup ran before streaming) — fixed with a streaming generator
  that deletes in `finally`.
- Direct sample-MP4 links (Google sample bucket) return HTTP 403 to
  yt-dlp, so all sample buttons now use the working YouTube link.
