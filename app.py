"""Facebook Reel Downloader - MVP (Flask + SQLite + yt-dlp) with live progress."""
import json
import os
import re
import shutil
import sqlite3
import sys
import threading
from datetime import datetime, timedelta
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from flask import Flask, Response, flash, g, jsonify, redirect, render_template, request, send_file, url_for
import yt_dlp
from yt_dlp.networking.common import Request as YDLRequest
from yt_dlp.networking.exceptions import HTTPError as YDLHTTPError

import gdrive
from i18n import COOKIE as LANG_COOKIE, LANGS, _, _n, current_lang


def N_(text: str) -> str:
    """Mark a string for translation without translating it yet (labels in module-level dicts)."""
    return text

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
# Where reel.db and downloads/ live. Defaults to the project folder; Docker sets DATA_DIR=/data (a volume).
DATA_DIR = os.environ.get("DATA_DIR", BASE_DIR)
DB_PATH = os.path.join(DATA_DIR, "reel.db")
DOWNLOAD_DIR = os.path.join(DATA_DIR, "downloads")
os.makedirs(DOWNLOAD_DIR, exist_ok=True)

FB_URL_RE = re.compile(r"^https?://(www\.|m\.|web\.)?(facebook\.com|fb\.watch)/", re.I)
YT_URL_RE = re.compile(r"^https?://(www\.|m\.|music\.)?(youtube\.com|youtu\.be)/", re.I)
PAGE_URL_RE = re.compile(r"^https?://(www\.|m\.)?facebook\.com/", re.I)


def supported_url(u: str) -> bool:
    """True for a Facebook or YouTube link the downloader can handle."""
    return bool(FB_URL_RE.match(u) or YT_URL_RE.match(u))

app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY", "dev-secret-change-me")
app.config["MAX_CONTENT_LENGTH"] = 2 * 1024 * 1024  # uploads (list files) up to 2 MB

# In-memory live progress of running jobs: {item_id: {...}}
PROGRESS: dict[int, dict] = {}
PROGRESS_LOCK = threading.Lock()

MAX_BATCH = 50   # max URLs per paste
MAX_LIST = 500   # max URLs per uploaded list file


class JobLimiter:
    """Like a semaphore, but the limit can be changed at runtime (from Settings)."""

    def __init__(self, limit: int):
        self.limit = limit
        self.active = 0
        self._cond = threading.Condition()

    def set_limit(self, limit: int):
        with self._cond:
            self.limit = limit
            self._cond.notify_all()  # wake queued jobs if the limit went up

    def acquire(self, abort=lambda: False) -> bool:
        """Wait for a free slot. Returns False (without taking a slot) if abort() becomes true."""
        with self._cond:
            while self.active >= self.limit:
                if abort():
                    return False
                self._cond.wait(0.5)  # timeout so a cancelled queued job notices quickly
            if abort():
                return False
            self.active += 1
            return True

    def release(self):
        with self._cond:
            self.active -= 1
            self._cond.notify_all()

    def wake(self):
        with self._cond:
            self._cond.notify_all()

    def __enter__(self):
        self.acquire()

    def __exit__(self, *_exc):
        self.release()


class Cancelled(yt_dlp.utils.DownloadCancelled):
    """Raised from the progress hook to stop a running download."""


CANCELLED: set[int] = set()     # job ids the user cancelled
JOB_FILES: dict[int, set] = {}  # job id -> temp/partial files yt-dlp reported (for cleanup)


# ---------- Settings ----------
QUALITIES = {"best": N_("Best available"), "1080": N_("Up to 1080p"), "720": N_("Up to 720p"),
             "480": N_("Up to 480p (smaller files)")}
PARALLEL_RANGE = range(1, 6)
DEFAULT_SETTINGS = {
    "max_parallel": str(min(max(int(os.environ.get("MAX_PARALLEL", "2")), 1), 5)),
    "quality": "best",
    "drive_enabled": "0",
    "drive_folder": "",
    "site_name": "Reel Downloader",
}

JOB_SLOTS = JobLimiter(int(DEFAULT_SETTINGS["max_parallel"]))


# ---------- Database ----------
def connect():
    db = sqlite3.connect(DB_PATH, timeout=10)
    db.row_factory = sqlite3.Row
    return db


def get_db():
    if "db" not in g:
        g.db = connect()
    return g.db


@app.teardown_appcontext
def close_db(_exc):
    db = g.pop("db", None)
    if db is not None:
        db.close()


def init_db():
    with connect() as db:
        db.execute(
            """CREATE TABLE IF NOT EXISTS downloads (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                url        TEXT NOT NULL,
                video_id   TEXT,
                title      TEXT,
                filename   TEXT,
                filesize   INTEGER,
                status     TEXT NOT NULL,      -- downloading | success | failed
                error      TEXT,
                created_at TEXT NOT NULL,
                drive_file_id TEXT,             -- set once the video is uploaded to Google Drive
                drive_link    TEXT
            )"""
        )
        existing_cols = {r[1] for r in db.execute("PRAGMA table_info(downloads)")}
        for col in ("drive_file_id", "drive_link"):
            if col not in existing_cols:
                db.execute(f"ALTER TABLE downloads ADD COLUMN {col} TEXT")
        db.execute("CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        # Jobs that were running when the server stopped can never finish.
        db.execute(
            "UPDATE downloads SET status = 'failed', error = 'Interrupted (server restarted)'"
            " WHERE status = 'downloading'"
        )
    JOB_SLOTS.set_limit(int(get_setting("max_parallel")))


def get_settings() -> dict:
    """All settings: saved values over defaults. Safe to call from worker threads."""
    db = connect()
    try:
        saved = {r["key"]: r["value"] for r in db.execute("SELECT key, value FROM settings")}
    finally:
        db.close()
    return {**DEFAULT_SETTINGS, **{k: v for k, v in saved.items() if k in DEFAULT_SETTINGS}}


def get_setting(key: str) -> str:
    return get_settings()[key]


def save_settings(values: dict):
    db = connect()
    try:
        db.executemany("INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                       list(values.items()))
        db.commit()
    finally:
        db.close()


# ---------- Downloader ----------
def set_progress(item_id: int, **values):
    with PROGRESS_LOCK:
        PROGRESS.setdefault(item_id, {}).update(values)


def make_progress_hook(item_id: int):
    def hook(d):
        with PROGRESS_LOCK:
            files = JOB_FILES.setdefault(item_id, set())
            for key in ("tmpfilename", "filename"):
                if d.get(key):
                    files.add(d[key])
        if item_id in CANCELLED and d["status"] == "downloading":
            raise Cancelled("Cancelled by user")
        if d["status"] == "downloading":
            done = d.get("downloaded_bytes") or 0
            total = d.get("total_bytes") or d.get("total_bytes_estimate")
            set_progress(
                item_id,
                phase="downloading",
                downloaded=done,
                total=total,
                percent=round(done * 100 / total, 1) if total else None,
                speed=d.get("speed"),
                eta=d.get("eta"),
            )
        elif d["status"] == "finished":
            set_progress(item_id, phase="processing", percent=100.0, eta=0)
    return hook


def format_for(quality: str, has_ffmpeg: bool) -> str:
    """yt-dlp format string for a quality setting.

    With ffmpeg: best video+audio streams merged. Without: a single file that already has audio.
    Facebook's single-file formats are 'hd' and 'sd' (often without height info), hence the fallbacks.
    """
    if quality not in QUALITIES or quality == "best":
        return "bestvideo+bestaudio/best" if has_ffmpeg else "best[ext=mp4]/best"
    h = int(quality)
    if has_ffmpeg:
        return f"bestvideo[height<={h}]+bestaudio/best[height<={h}]/best"
    low = "sd/" if h <= 480 else ""
    return f"best[ext=mp4][height<={h}]/{low}best[ext=mp4]/best"


def download_reel(url: str, progress_hook=None) -> dict:
    """Download a Facebook reel or YouTube video with yt-dlp. Returns info dict incl. local filepath."""
    has_ffmpeg = shutil.which("ffmpeg") is not None
    opts = {
        "outtmpl": os.path.join(DOWNLOAD_DIR, "%(id)s.%(ext)s"),
        "format": format_for(get_setting("quality"), has_ffmpeg),
        "merge_output_format": "mp4",
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "writethumbnail": True,  # saves <id>.jpg next to the video
        "progress_hooks": [progress_hook] if progress_hook else [],
    }
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=True)
        path = info.get("requested_downloads", [{}])[0].get("filepath") or ydl.prepare_filename(info)
    return {
        "video_id": info.get("id"),
        "title": clean_title(info.get("title") or info.get("description") or ""),
        "path": path,
    }


def fetch_thumbnail(url: str):
    """Download only the thumbnail (for videos downloaded before thumbnails were saved)."""
    opts = {
        "outtmpl": os.path.join(DOWNLOAD_DIR, "%(id)s.%(ext)s"),
        "skip_download": True,
        "writethumbnail": True,
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
    }
    with yt_dlp.YoutubeDL(opts) as ydl:
        ydl.extract_info(url, download=True)


class PageScrapeError(Exception):
    """A Facebook page that can't be read without logging in (message shown to the user as-is)."""


REEL_VIDEO_ID_RE = re.compile(r'"video_id":"(\d+)"')
PAGE_SCRAPE_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/120.0 Safari/537.36")


def reels_tab_url(page_url: str) -> str:
    """The page's Reels tab URL, given a plain page/profile link."""
    parts = urlsplit(page_url)
    query = dict(parse_qsl(parts.query))
    if "reels" in parts.path.rstrip("/").split("/") or query.get("sk") == "reels":
        return page_url
    if parts.path.lower().startswith("/profile.php"):
        query["sk"] = "reels"
        return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), ""))
    return urlunsplit((parts.scheme, parts.netloc, parts.path.rstrip("/") + "/reels/", parts.query, ""))


def find_page_reels(page_url: str) -> list[str]:
    """Reel links currently shown on a Facebook page's Reels tab.

    Facebook has no public API for this, so the tab's HTML is scraped directly: unauthenticated requests only
    get the first batch it renders (roughly the newest 10-20 reels), since paging further needs a GraphQL call
    that isn't made here, and some pages answer with a login wall instead of the page at all.
    """
    target = reels_tab_url(page_url)
    opts = {"quiet": True, "no_warnings": True, "skip_download": True}
    with yt_dlp.YoutubeDL(opts) as ydl:
        req = YDLRequest(target, headers={"User-Agent": PAGE_SCRAPE_UA, "Accept-Language": "en-US,en;q=0.9"})
        try:
            urlh = ydl.urlopen(req)
        except YDLHTTPError as exc:
            if exc.status == 404:
                raise PageScrapeError(_("That page wasn't found. Check the link and try again.")) from exc
            raise PageScrapeError(_("Facebook returned an error ({status}) for that page. It may not be a public Page — try its plain facebook.com/<name> link instead.", status=exc.status)) from exc
        data = urlh.read().decode("utf-8", "replace")
        final_url = urlh.geturl()
    if "/login" in urlsplit(final_url).path.lower():
        raise PageScrapeError(_("That page needs you to be logged in to Facebook to view it."))
    ids = list(dict.fromkeys(REEL_VIDEO_ID_RE.findall(data)))
    return [f"https://www.facebook.com/reel/{vid}" for vid in ids]


def find_channel_videos(channel_url: str) -> list[str]:
    """Video URLs in a YouTube channel or playlist, via yt-dlp's own listing support (no scraping needed)."""
    opts = {"quiet": True, "no_warnings": True, "skip_download": True,
            "extract_flat": "in_playlist", "playlistend": MAX_LIST}
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(channel_url, download=False) or {}
    entries = info.get("entries")
    entries = list(entries) if entries is not None else [info]
    ids = list(dict.fromkeys(e["id"] for e in entries if e and e.get("id")))
    return [f"https://www.youtube.com/watch?v={vid}" for vid in ids[:MAX_LIST]]


def clean_ytdlp_error(exc: Exception) -> str:
    """yt-dlp's DownloadError messages start with 'ERROR: '; drop that for display to the user."""
    return re.sub(r"^ERROR:\s*", "", str(exc))[:300]


def run_job(item_id: int, url: str):
    """Background worker: wait for a free slot, download, then store the result in SQLite."""
    set_progress(item_id, phase="queued", percent=None)
    try:
        if not JOB_SLOTS.acquire(abort=lambda: item_id in CANCELLED):
            return  # cancelled while queued; status already set by the cancel route
        try:
            set_progress(item_id, phase="starting", percent=None)
            _run_job(item_id, url)
        finally:
            JOB_SLOTS.release()
    finally:
        with PROGRESS_LOCK:
            PROGRESS.pop(item_id, None)
            JOB_FILES.pop(item_id, None)
        CANCELLED.discard(item_id)


def cleanup_partial_files(item_id: int):
    """Delete yt-dlp's partial files of a cancelled job (never complete videos used by other rows)."""
    with PROGRESS_LOCK:
        files = set(JOB_FILES.get(item_id, ()))
    doomed = set()
    for f in files:
        doomed.update(p for p in (f, f + ".part", f + ".ytdl") if p.endswith((".part", ".ytdl")))
        # yt-dlp writes the thumbnail before the video; drop it unless a finished video uses it
        stem, ext = os.path.splitext(f)
        if ext == ".mp4" and not os.path.exists(f):
            doomed.update(stem + e for e in IMG_EXTS)
    for p in doomed:
        if os.path.exists(p):
            try:
                os.remove(p)
            except OSError:
                pass


def maybe_upload_to_drive(db, item_id: int, local_path: str, filename: str):
    """If Drive storage is on, move a just-finished download there and drop the local copy.

    A Drive upload failure never fails the download itself: the file stays on local disk and can
    be picked up later by the "Upload pending videos" button in Settings.
    """
    folder_id = get_setting("drive_folder")
    if get_setting("drive_enabled") != "1" or not gdrive.is_configured(folder_id):
        return
    try:
        uploaded = gdrive.upload_file(local_path, filename, folder_id)
    except gdrive.DriveError as exc:
        print(f"[drive] upload failed for job {item_id}: {exc}", file=sys.stderr)
        return
    db.execute("UPDATE downloads SET drive_file_id = ?, drive_link = ? WHERE id = ?",
               (uploaded.get("id"), uploaded.get("webViewLink"), item_id))
    if uploaded.get("id") and os.path.exists(local_path):
        os.remove(local_path)


def _run_job(item_id: int, url: str):
    db = connect()
    try:
        if item_id in CANCELLED:
            return
        result = download_reel(url, make_progress_hook(item_id))
        filename = os.path.basename(result["path"])
        size = os.path.getsize(result["path"]) if os.path.exists(result["path"]) else None
        # Finished before the cancel was noticed: the file is complete, so keep it as a success.
        db.execute(
            "UPDATE downloads SET video_id = ?, title = ?, filename = ?, filesize = ?, status = 'success', error = NULL"
            " WHERE id = ?",
            (result["video_id"], result["title"][:200], filename, size, item_id),
        )
        maybe_upload_to_drive(db, item_id, result["path"], filename)
    except Exception as exc:  # noqa: BLE001 - MVP: record any failure
        if item_id in CANCELLED:
            cleanup_partial_files(item_id)  # status was already set to 'cancelled' by the route
        else:
            db.execute("UPDATE downloads SET status = 'failed', error = ? WHERE id = ? AND status = 'downloading'",
                       (str(exc)[:500], item_id))
    finally:
        db.commit()
        db.close()


def start_job(item_id: int, url: str):
    threading.Thread(target=run_job, args=(item_id, url), daemon=True).start()


def clean_title(title: str) -> str:
    """Strip Facebook's '89K views · 1.1K reactions | ' prefix (no-op for other platforms)."""
    title = re.sub(r"^[\d.,]+[KMB]?\s+views?\s*·\s*[\d.,]+[KMB]?\s+reactions?\s*\|\s*", "", title.strip(), flags=re.I)
    return title.strip() or "Video"


# ---------- Helpers ----------
def file_path_for(row):
    """Absolute path of a row's video file, or None if it has none / it's missing on disk."""
    if not row or row["status"] != "success" or not row["filename"]:
        return None
    path = os.path.join(DOWNLOAD_DIR, os.path.basename(row["filename"]))
    return path if os.path.exists(path) else None


IMG_MIMES = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png", ".webp": "image/webp"}
IMG_EXTS = tuple(IMG_MIMES)
THUMB_FAILED: set[int] = set()  # ids whose thumbnail fetch failed (don't retry every page load)
THUMB_LOCK = threading.Lock()


def thumb_path_for(row):
    """Thumbnail saved next to the video (same name, image extension), or None."""
    if not row or not row["filename"]:
        return None
    stem = os.path.splitext(os.path.basename(row["filename"]))[0]
    for ext in IMG_EXTS:
        p = os.path.join(DOWNLOAD_DIR, stem + ext)
        if os.path.exists(p):
            return p
    return None


def playable_videos():
    rows = get_db().execute("SELECT * FROM downloads WHERE status = 'success' ORDER BY id DESC").fetchall()
    return [r for r in rows if file_path_for(r)]


SORTS = {
    "newest": (lambda r: r["id"], True),
    "oldest": (lambda r: r["id"], False),
    "largest": (lambda r: r["filesize"] or 0, True),
    "smallest": (lambda r: r["filesize"] or 0, False),
    "title": (lambda r: (r["title"] or "").casefold(), False),
}
PERIODS = {"all": None, "today": 0, "7d": 7, "30d": 30}


def read_filters(args) -> dict:
    """Normalized filters from query args; only non-default values are kept (for clean URLs)."""
    f = {}
    q = (args.get("q") or "").strip()[:100]
    if q:
        f["q"] = q
    if args.get("sort") in SORTS and args.get("sort") != "newest":
        f["sort"] = args["sort"]
    if args.get("period") in PERIODS and args.get("period") != "all":
        f["period"] = args["period"]
    return f


def filter_videos(items, f: dict):
    q = f.get("q", "").casefold()
    if q:
        items = [r for r in items
                 if any(q in (r[k] or "").casefold() for k in ("title", "url", "video_id"))]
    days = PERIODS.get(f.get("period", "all"))
    if days is not None:
        start = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d")
        items = [r for r in items if r["created_at"][:10] >= start]
    key, reverse = SORTS[f.get("sort", "newest")]
    return sorted(items, key=key, reverse=reverse)


# ---------- History (Download page) ----------
HISTORY_PAGE = 25  # rows per page
# status filter value -> (label, DB statuses)
HISTORY_STATUSES = {
    "all": (N_("All statuses"), None),
    "downloading": (N_("Downloading"), ("downloading",)),
    "success": (N_("Success"), ("success",)),
    "failed": (N_("Failed / cancelled"), ("failed", "cancelled")),
}


def history_filters(args, prefix: str = "") -> dict:
    """Normalized History filters (q, status, page) from query args or a form; defaults dropped."""
    f = {}
    q = (args.get(prefix + "q") or "").strip()[:100]
    if q:
        f["q"] = q
    status = args.get(prefix + "status")
    if status in HISTORY_STATUSES and status != "all":
        f["status"] = status
    page = args.get(prefix + "page") or ""
    if page.isdigit() and int(page) > 1:
        f["page"] = min(int(page), 100000)
    return f


def history_where(f: dict) -> tuple[str, list]:
    clauses, params = [], []
    if f.get("q"):
        like = "%" + re.sub(r"([\\%_])", r"\\\1", f["q"]) + "%"
        clauses.append("(title LIKE ? ESCAPE '\\' OR url LIKE ? ESCAPE '\\' OR video_id LIKE ? ESCAPE '\\')")
        params += [like] * 3
    statuses = HISTORY_STATUSES[f.get("status", "all")][1]
    if statuses:
        clauses.append(f"status IN ({','.join('?' * len(statuses))})")
        params += statuses
    return (" WHERE " + " AND ".join(clauses) if clauses else ""), params


RETURN_PAGES = {"queue", "dashboard"}  # pages (besides Download) whose forms post to cancel/retry


def back_to_index():
    """Redirect back to the page the form was posted from (Queue, Dashboard, or the filtered Download page)."""
    if request.form.get("next") in RETURN_PAGES:
        return redirect(url_for(request.form["next"]))
    return redirect(url_for("index", **history_filters(request.form, "back_")))


@app.context_processor
def inject_counts():
    db = get_db()
    count = db.execute("SELECT COUNT(*) FROM downloads WHERE status = 'success'").fetchone()[0]
    queue_count = db.execute("SELECT COUNT(*) FROM downloads WHERE status = 'downloading'").fetchone()[0]
    return {"video_count": count, "queue_count": queue_count, "max_parallel": JOB_SLOTS.limit, "max_batch": MAX_BATCH,
            "max_list": MAX_LIST, "_": _, "_n": _n, "lang": current_lang(), "langs": LANGS,
            "status_label": STATUS_LABELS, "site_name": get_setting("site_name")}


STATUS_LABELS = {"success": N_("success"), "failed": N_("failed"), "downloading": N_("downloading"),
                 "cancelled": N_("cancelled")}


@app.get("/lang/<code>")
def set_lang(code):
    """Switch UI language (cookie, 1 year) and go back to the page the user was on."""
    nxt = request.args.get("next", "")
    if not nxt.startswith("/") or nxt.startswith("//"):  # only local paths: no open redirect
        nxt = url_for("index")
    resp = redirect(nxt)
    if code in LANGS:
        resp.set_cookie(LANG_COOKIE, code, max_age=365 * 24 * 3600, samesite="Lax")
    return resp


# ---------- Routes ----------
@app.route("/")
def index():
    db = get_db()
    hist = history_filters(request.args)
    where, params = history_where(hist)
    total = db.execute(f"SELECT COUNT(*) FROM downloads{where}", params).fetchone()[0]
    pages = max(1, -(-total // HISTORY_PAGE))
    page = min(hist.get("page", 1), pages)
    if page > 1:
        hist["page"] = page
    else:
        hist.pop("page", None)
    rows = db.execute(f"SELECT * FROM downloads{where} ORDER BY id DESC LIMIT ? OFFSET ?",
                      (*params, HISTORY_PAGE, (page - 1) * HISTORY_PAGE)).fetchall()
    filter_args = {k: v for k, v in hist.items() if k != "page"}

    def page_url(n):
        return url_for("index", **filter_args, **({"page": n} if n > 1 else {}))

    counts = dict(db.execute("SELECT status, COUNT(*) FROM downloads GROUP BY status").fetchall())
    return render_template(
        "index.html", rows=rows, hist=hist, total=total, page=page, pages=pages,
        statuses=HISTORY_STATUSES, filter_args=filter_args,
        newer_url=page_url(page - 1) if page > 1 else None, older_url=page_url(page + 1) if page < pages else None,
        failed_count=counts.get("failed", 0) + counts.get("cancelled", 0),
        active_count=counts.get("downloading", 0), active="download")


@app.get("/videos")
def videos():
    all_items = playable_videos()
    f = read_filters(request.args)
    return render_template("videos.html", items=filter_videos(all_items, f), total=len(all_items),
                           filters=f, active="videos")


@app.get("/play/<int:item_id>")
def play(item_id):
    f = read_filters(request.args)
    all_items = playable_videos()
    items = filter_videos(all_items, f)
    if item_id not in [r["id"] for r in items]:
        # Video exists but is outside the current filter: drop the filter rather than fail
        items, f = filter_videos(all_items, {}), {}
    ids = [r["id"] for r in items]
    if item_id not in ids:
        flash(_("Video not found or file missing."), "error")
        return redirect(url_for("videos"))
    i = ids.index(item_id)
    return render_template(
        "play.html", v=items[i], items=items, filters=f, active="videos",
        prev_id=ids[i - 1] if i > 0 else None,
        next_id=ids[i + 1] if i + 1 < len(ids) else None,
    )


def drive_proxy(file_id: str, download_name: str | None = None):
    """Stream a Drive-stored file through this server, forwarding Range so seeking/downloads work."""
    try:
        resp = gdrive.media_response(file_id, request.headers.get("Range"))
    except gdrive.DriveError:
        return "Not found", 404
    headers = {h: resp.headers[h] for h in ("Content-Type", "Content-Length", "Content-Range") if h in resp.headers}
    headers["Accept-Ranges"] = "bytes"
    if download_name:
        headers["Content-Disposition"] = f'attachment; filename="{download_name}"'

    def generate():
        try:
            yield from resp.iter_content(chunk_size=262144)
        finally:
            resp.close()

    return Response(generate(), status=resp.status_code, headers=headers)


@app.get("/stream/<int:item_id>")
def stream(item_id):
    """Inline video for <video>; supports HTTP Range so seeking works."""
    row = get_db().execute("SELECT * FROM downloads WHERE id = ?", (item_id,)).fetchone()
    path = file_path_for(row)
    if path:
        return send_file(path, mimetype="video/mp4", conditional=True)
    if row and row["drive_file_id"]:
        return drive_proxy(row["drive_file_id"])
    return "Not found", 404


def parse_urls(text: str) -> list[str]:
    """Split pasted text (newlines / spaces / commas) into unique URLs, order kept."""
    seen, out = set(), []
    for part in re.split(r"[\s,]+", text or ""):
        part = part.strip()
        if part and part not in seen:
            seen.add(part)
            out.append(part)
    return out


def urls_from_json(data) -> tuple[list[str], int]:
    """Extract URLs from an uploaded list. Returns (unique urls in order, number of unreadable entries).

    Accepted shapes:
      ["https://...", ...]
      {"urls": [...]}                      (also "list", "videos", "items")
      [{"url": "https://..."}, ...]        (also "link", "href")
    """
    if isinstance(data, dict):
        for key in ("urls", "list", "videos", "items"):
            if isinstance(data.get(key), list):
                data = data[key]
                break
        else:
            raise ValueError('expected a list of URLs or an object with a "urls" list')
    if not isinstance(data, list):
        raise ValueError('expected a list of URLs or an object with a "urls" list')

    seen, out, bad = set(), [], 0
    for item in data:
        if isinstance(item, dict):
            item = next((item[k] for k in ("url", "link", "href") if isinstance(item.get(k), str)), None)
        if not isinstance(item, str) or not item.strip():
            bad += 1
            continue
        u = item.strip()
        if u not in seen:
            seen.add(u)
            out.append(u)
    return out, bad


def queue_urls(urls: list[str]) -> tuple[list[tuple[int, str]], list[str], list[str]]:
    """Validate URLs and start jobs. Returns (jobs [(id, url)], busy urls, invalid urls)."""
    db = get_db()
    invalid = [u for u in urls if not supported_url(u)]
    valid = [u for u in urls if supported_url(u)]
    # Same URL already running: don't start a second job writing to the same file.
    running = {r["url"] for r in db.execute("SELECT url FROM downloads WHERE status = 'downloading'")}
    busy = [u for u in valid if u in running]
    todo = [u for u in valid if u not in running]

    now = datetime.now().isoformat(timespec="seconds")
    jobs = []
    for u in todo:
        cur = db.execute("INSERT INTO downloads (url, status, created_at) VALUES (?, 'downloading', ?)", (u, now))
        jobs.append((cur.lastrowid, u))
    db.commit()
    for item_id, u in jobs:
        start_job(item_id, u)
    return jobs, busy, invalid


def enqueue_urls(urls: list[str], single_messages: bool = True):
    """Start jobs and flash a summary. Used by the paste box and the list upload."""
    jobs, busy, invalid = queue_urls(urls)
    if single_messages and len(urls) == 1 and invalid:
        flash(_("Please enter a valid Facebook or YouTube URL (facebook.com, fb.watch, youtube.com or youtu.be)."), "error")
    elif single_messages and len(urls) == 1 and busy:
        flash(_("This URL is already downloading."), "error")
    else:
        if jobs:
            limit = JOB_SLOTS.limit
            if len(jobs) > limit:
                flash(_n("Started {n} download ({limit} at a time, rest queued).",
                         "Started {n} downloads ({limit} at a time, rest queued).", len(jobs), limit=limit), "success")
            else:
                flash(_n("Started {n} download.", "Started {n} downloads.", len(jobs)), "success")
        if busy:
            flash(_("Skipped {n} already downloading: {urls}", n=len(busy),
                    urls=", ".join(busy[:5]) + (" ..." if len(busy) > 5 else "")), "error")
        if invalid:
            flash(_n("Skipped {n} invalid URL: {urls}", "Skipped {n} invalid URLs: {urls}", len(invalid),
                     urls=", ".join(u[:80] for u in invalid[:5]) + (" ..." if len(invalid) > 5 else "")), "error")


@app.post("/download")
def download():
    # "urls" = textarea (one or many); "url" kept for single-URL clients
    urls = parse_urls(request.form.get("urls") or request.form.get("url") or "")
    if not urls:
        flash(_("Please enter at least one Facebook or YouTube URL."), "error")
    elif len(urls) > MAX_BATCH:
        flash(_("Too many URLs ({n}). Max {max} per batch.", n=len(urls), max=MAX_BATCH), "error")
    else:
        enqueue_urls(urls)
    return redirect(url_for("index"))


@app.post("/upload-list")
def upload_list():
    """Download every URL in an uploaded JSON list (e.g. list_for_download.json)."""
    f = request.files.get("file")
    if not f or not f.filename:
        flash(_("Choose a .json file to upload."), "error")
        return redirect(url_for("index"))
    if not f.filename.lower().endswith(".json"):
        flash(_("“{name}” is not a .json file.", name=f.filename[:60]), "error")
        return redirect(url_for("index"))
    try:
        data = json.loads(f.read().decode("utf-8-sig"))  # -sig: tolerate Windows Notepad BOM
        urls, bad = urls_from_json(data)
    except UnicodeDecodeError:
        flash(_("The file is not UTF-8 text."), "error")
        return redirect(url_for("index"))
    except json.JSONDecodeError as exc:
        flash(_("Invalid JSON in {name}: {msg} (line {line}, column {col}).", name=f.filename[:60], msg=exc.msg,
                line=exc.lineno, col=exc.colno), "error")
        return redirect(url_for("index"))
    except ValueError as exc:
        flash(_("Unsupported list format: {error}.", error=exc), "error")
        return redirect(url_for("index"))

    if not urls:
        flash(_("No URLs found in {name}.", name=f.filename[:60]), "error")
        return redirect(url_for("index"))
    if len(urls) > MAX_LIST:
        flash(_("Too many URLs in the list ({n}). Max {max} per file.", n=len(urls), max=MAX_LIST), "error")
        return redirect(url_for("index"))
    if bad:
        flash(_n("Loaded {n} URL from {name} ({bad} unreadable entries ignored).",
                 "Loaded {n} URLs from {name} ({bad} unreadable entries ignored).", len(urls),
                 name=f.filename[:60], bad=bad), "success")
    else:
        flash(_n("Loaded {n} URL from {name}.", "Loaded {n} URLs from {name}.", len(urls), name=f.filename[:60]),
              "success")
    enqueue_urls(urls, single_messages=False)
    return redirect(url_for("index"))


@app.get("/list-template.json")
def list_template():
    """Sample list_for_download.json users can fill in."""
    sample = {"urls": ["https://www.facebook.com/reel/1703420091390637", "https://fb.watch/xxxxxxxx/",
                       "https://www.youtube.com/watch?v=xxxxxxxxxxx"]}
    resp = app.response_class(json.dumps(sample, indent=2) + "\n", mimetype="application/json")
    resp.headers["Content-Disposition"] = "attachment; filename=list_for_download.json"
    return resp


@app.errorhandler(413)
def too_large(_exc):
    flash(_("File too large (max {mb} MB).", mb=app.config["MAX_CONTENT_LENGTH"] // 1024 // 1024), "error")
    return redirect(url_for("index"))


def dir_usage(path: str) -> tuple[int, int]:
    """(total bytes, file count) of a folder."""
    total = count = 0
    for entry in os.scandir(path):
        if entry.is_file():
            total += entry.stat().st_size
            count += 1
    return total, count


@app.get("/settings")
def settings():
    db = get_db()
    used, files = dir_usage(DOWNLOAD_DIR)
    drive_sa = gdrive.service_account_info()
    pending_rows = db.execute("SELECT * FROM downloads WHERE status = 'success' AND drive_file_id IS NULL").fetchall()
    info = {
        "data_dir": DATA_DIR,
        "download_dir": DOWNLOAD_DIR,
        "used": used,
        "files": files,
        "free": shutil.disk_usage(DOWNLOAD_DIR).free,
        "failed": db.execute("SELECT COUNT(*) FROM downloads WHERE status IN ('failed', 'cancelled')").fetchone()[0],
        "running": db.execute("SELECT COUNT(*) FROM downloads WHERE status = 'downloading'").fetchone()[0],
        "thumb_failed": len(THUMB_FAILED),
        "ytdlp": yt_dlp.version.__version__,
        "ffmpeg": shutil.which("ffmpeg") is not None,
        "drive_sa_found": drive_sa is not None,
        "drive_sa_email": drive_sa.get("client_email") if drive_sa else None,
        "drive_pending": sum(1 for r in pending_rows if file_path_for(r)),
    }
    return render_template("settings.html", s=get_settings(), info=info, qualities=QUALITIES,
                           parallel_range=PARALLEL_RANGE, active="settings")


@app.post("/settings")
def settings_save():
    quality = request.form.get("quality", "")
    parallel = request.form.get("max_parallel", "")
    if quality not in QUALITIES or not parallel.isdigit() or int(parallel) not in PARALLEL_RANGE:
        flash(_("Invalid settings."), "error")
        return redirect(url_for("settings"))
    save_settings({"quality": quality, "max_parallel": parallel})
    JOB_SLOTS.set_limit(int(parallel))
    flash(_("Settings saved."), "success")
    return redirect(url_for("settings"))


@app.post("/settings/branding")
def settings_branding_save():
    name = request.form.get("site_name", "").strip()[:60]
    if not name:
        flash(_("Invalid settings."), "error")
        return redirect(url_for("settings"))
    save_settings({"site_name": name})
    flash(_("Settings saved."), "success")
    return redirect(url_for("settings"))


@app.post("/settings/drive")
def settings_drive_save():
    enabled = request.form.get("drive_enabled") == "on"
    folder_input = request.form.get("drive_folder", "").strip()
    folder_id = gdrive.extract_folder_id(folder_input) if folder_input else ""
    if enabled and not folder_id:
        flash(_("Enter a Google Drive folder link or ID to enable Drive storage."), "error")
        return redirect(url_for("settings"))
    save_settings({"drive_enabled": "1" if enabled else "0", "drive_folder": folder_id})
    flash(_("Settings saved."), "success")
    return redirect(url_for("settings"))


@app.post("/settings/drive-sync")
def settings_drive_sync():
    folder_id = get_setting("drive_folder")
    if not gdrive.is_configured(folder_id):
        flash(_("Google Drive isn't set up yet: add the service account key file and a folder, then save."), "error")
        return redirect(url_for("settings"))
    db = get_db()
    rows = db.execute("SELECT * FROM downloads WHERE status = 'success' AND drive_file_id IS NULL").fetchall()
    uploaded = failed = 0
    for row in rows:
        path = file_path_for(row)
        if not path:
            continue
        try:
            result = gdrive.upload_file(path, os.path.basename(path), folder_id)
        except gdrive.DriveError as exc:
            print(f"[drive] sync upload failed for {row['id']}: {exc}", file=sys.stderr)
            failed += 1
            continue
        db.execute("UPDATE downloads SET drive_file_id = ?, drive_link = ? WHERE id = ?",
                   (result.get("id"), result.get("webViewLink"), row["id"]))
        db.commit()
        if result.get("id"):
            os.remove(path)
        uploaded += 1
    if uploaded:
        flash(_n("Uploaded {n} video to Google Drive.", "Uploaded {n} videos to Google Drive.", uploaded), "success")
    if failed:
        flash(_n("{n} upload failed; see the server log.", "{n} uploads failed; see the server log.", failed), "error")
    if not uploaded and not failed:
        flash(_("Nothing to upload."), "success")
    return redirect(url_for("settings"))


@app.post("/settings/clear-failed")
def settings_clear_failed():
    db = get_db()
    n = db.execute("DELETE FROM downloads WHERE status IN ('failed', 'cancelled')").rowcount
    db.commit()
    flash(_n("Removed {n} failed entry from history.", "Removed {n} failed entries from history.", n), "success")
    return redirect(url_for("settings"))


@app.post("/settings/retry-thumbnails")
def settings_retry_thumbnails():
    n = len(THUMB_FAILED)
    THUMB_FAILED.clear()
    flash(_n("Thumbnails will be fetched again for {n} video.", "Thumbnails will be fetched again for {n} videos.", n),
          "success")
    return redirect(url_for("settings"))


def cancel_jobs(ids: list[int]) -> int:
    """Mark jobs cancelled. Queued ones never start; running ones stop at the next progress update."""
    if not ids:
        return 0
    db = get_db()
    marks = ",".join("?" * len(ids))
    running = [r["id"] for r in db.execute(
        f"SELECT id FROM downloads WHERE status = 'downloading' AND id IN ({marks})", ids)]
    if running:
        CANCELLED.update(running)
        db.execute(f"UPDATE downloads SET status = 'cancelled', error = 'Cancelled by user'"
                   f" WHERE id IN ({','.join('?' * len(running))})", running)
        db.commit()
        JOB_SLOTS.wake()
    return len(running)


@app.post("/cancel/<int:item_id>")
def cancel(item_id):
    if cancel_jobs([item_id]):
        flash(_("Download cancelled."), "success")
    else:
        flash(_("Nothing to cancel: that download already finished."), "error")
    return back_to_index()


@app.post("/cancel-all")
def cancel_all():
    ids = [r["id"] for r in get_db().execute("SELECT id FROM downloads WHERE status = 'downloading'")]
    n = cancel_jobs(ids)
    flash(_n("Cancelled {n} download.", "Cancelled {n} downloads.", n) if n else _("No active downloads."),
          "success" if n else "error")
    return back_to_index()


# ---------- Retry ----------
def retry_jobs(ids: list[int]) -> tuple[int, int, int]:
    """Restart failed/cancelled rows in place. Returns (started, busy, stopping).

    busy = same URL is already downloading in another row; stopping = the cancelled worker
    of that row hasn't finished cleaning up yet. Only the newest row per URL is retried.
    """
    if not ids:
        return 0, 0, 0
    db = get_db()
    marks = ",".join("?" * len(ids))
    candidates = db.execute(f"SELECT id, url FROM downloads WHERE status IN ('failed', 'cancelled')"
                            f" AND id IN ({marks}) ORDER BY id DESC", ids).fetchall()
    running = {r["url"] for r in db.execute("SELECT url FROM downloads WHERE status = 'downloading'")}
    jobs, busy, stopping = [], 0, 0
    for r in candidates:
        if r["url"] in running:
            busy += 1
        elif r["id"] in CANCELLED or r["id"] in PROGRESS:
            stopping += 1
        else:
            running.add(r["url"])  # also dedupes repeated failed rows of the same URL
            db.execute("UPDATE downloads SET status = 'downloading', error = NULL WHERE id = ?", (r["id"],))
            jobs.append((r["id"], r["url"]))
    db.commit()
    for item_id, url in jobs:
        start_job(item_id, url)
    return len(jobs), busy, stopping


def flash_retry(started: int, busy: int, stopping: int):
    if started:
        flash(_n("Retrying {n} download.", "Retrying {n} downloads.", started), "success")
    if busy:
        flash(_("Skipped {n}: that URL is already downloading.", n=busy), "error")
    if stopping:
        flash(_("Skipped {n}: the cancelled download is still stopping, try again in a moment.", n=stopping), "error")
    if not (started or busy or stopping):
        flash(_("Nothing to retry: only failed or cancelled downloads can be retried."), "error")


@app.post("/retry/<int:item_id>")
def retry(item_id):
    flash_retry(*retry_jobs([item_id]))
    return back_to_index()


@app.post("/retry-failed")
def retry_failed():
    ids = [r["id"] for r in get_db().execute("SELECT id FROM downloads WHERE status IN ('failed', 'cancelled')")]
    flash_retry(*retry_jobs(ids))
    return back_to_index()


# ---------- JSON API (used by mcp_server.py) ----------
def api_error(message: str, status: int):
    return jsonify({"error": message}), status


def api_item(row) -> dict:
    d = {k: row[k] for k in row.keys()}
    path = file_path_for(row)
    d["file_path"] = path
    d["play_url"] = url_for("play", item_id=row["id"], _external=True) if path else None
    d["file_url"] = url_for("get_file", item_id=row["id"], _external=True) if path else None
    if row["status"] == "downloading":
        with PROGRESS_LOCK:
            d["progress"] = dict(PROGRESS.get(row["id"], {}))
    return d


@app.before_request
def api_json_only():
    # POSTs to the API must be JSON: browsers can't send that cross-site without a CORS preflight,
    # so other websites can't start or cancel downloads through the user's browser.
    if request.path.startswith("/api/") and request.method == "POST" and not request.is_json:
        return api_error("Send a JSON body (Content-Type: application/json).", 415)


@app.get("/api/downloads")
def api_downloads():
    db = get_db()
    f = history_filters(request.args)
    where, params = history_where(f)
    total = db.execute(f"SELECT COUNT(*) FROM downloads{where}", params).fetchone()[0]
    pages = max(1, -(-total // HISTORY_PAGE))
    page = min(f.get("page", 1), pages)
    rows = db.execute(f"SELECT * FROM downloads{where} ORDER BY id DESC LIMIT ? OFFSET ?",
                      (*params, HISTORY_PAGE, (page - 1) * HISTORY_PAGE)).fetchall()
    return jsonify({"total": total, "page": page, "pages": pages, "per_page": HISTORY_PAGE,
                    "items": [api_item(r) for r in rows]})


@app.get("/api/downloads/<int:item_id>")
def api_download(item_id):
    row = get_db().execute("SELECT * FROM downloads WHERE id = ?", (item_id,)).fetchone()
    if not row:
        return api_error(f"No download with id {item_id}.", 404)
    return jsonify(api_item(row))


@app.post("/api/downloads")
def api_start_downloads():
    urls = (request.get_json(silent=True) or {}).get("urls")
    if not isinstance(urls, list) or not urls or not all(isinstance(u, str) for u in urls):
        return api_error('Expected {"urls": ["https://www.facebook.com/reel/...", "https://www.youtube.com/watch?v=...", ...]}.', 400)
    urls = list(dict.fromkeys(u.strip() for u in urls if u.strip()))
    if not urls or len(urls) > MAX_LIST:
        return api_error(f"Send between 1 and {MAX_LIST} URLs.", 400)
    jobs, busy, invalid = queue_urls(urls)
    return jsonify({"started": [{"id": i, "url": u} for i, u in jobs], "busy": busy, "invalid": invalid,
                    "max_parallel": JOB_SLOTS.limit})


@app.post("/api/downloads/<int:item_id>/retry")
def api_retry(item_id):
    started, busy, stopping = retry_jobs([item_id])
    return jsonify({"started": started, "busy": busy, "stopping": stopping})


@app.post("/api/downloads/<int:item_id>/cancel")
def api_cancel(item_id):
    return jsonify({"cancelled": bool(cancel_jobs([item_id]))})


@app.post("/api/page-reels")
def api_page_reels():
    """Find the reels on a Facebook page's Reels tab (the client shows them so the user can pick which to download)."""
    page_url = ((request.get_json(silent=True) or {}).get("page_url") or "").strip()
    if not page_url or not PAGE_URL_RE.match(page_url):
        return api_error(_("Please enter a valid Facebook Page URL (facebook.com)."), 400)
    try:
        urls = find_page_reels(page_url)
    except PageScrapeError as exc:
        return api_error(str(exc), 502)
    except Exception:  # noqa: BLE001 - network/parse failures: log, report, don't crash the request
        app.logger.exception("find_page_reels failed for %r", page_url)
        return api_error(_("Could not read that page. Facebook may be blocking automated requests."), 502)
    if not urls:
        return jsonify({"urls": [], "message": _("No reels found on that page. It may have none, be private, or require login to view.")})
    return jsonify({"urls": urls[:MAX_BATCH]})


@app.post("/api/channel-videos")
def api_channel_videos():
    """List the videos in a YouTube channel or playlist (the client shows them so the user can pick which to download)."""
    channel_url = ((request.get_json(silent=True) or {}).get("channel_url") or "").strip()
    if not channel_url or not YT_URL_RE.match(channel_url):
        return api_error(_("Please enter a valid YouTube channel or playlist URL (youtube.com)."), 400)
    try:
        urls = find_channel_videos(channel_url)
    except yt_dlp.utils.DownloadError as exc:
        return api_error(_("Could not read that channel or playlist: {error}", error=clean_ytdlp_error(exc)), 502)
    except Exception:  # noqa: BLE001 - network/parse failures: log, report, don't crash the request
        app.logger.exception("find_channel_videos failed for %r", channel_url)
        return api_error(_("Could not read that channel or playlist. It may be private or unavailable."), 502)
    if not urls:
        return jsonify({"urls": [], "message": _("No videos found in that channel or playlist.")})
    return jsonify({"urls": urls})


def collect_stats() -> dict:
    """Totals per status, disk usage and settings. Shared by the Dashboard and /api/stats."""
    counts = {k: 0 for k in ("success", "failed", "downloading", "cancelled")}
    counts.update(get_db().execute("SELECT status, COUNT(*) FROM downloads GROUP BY status").fetchall())
    counts["total"] = sum(counts.values())
    used, files = dir_usage(DOWNLOAD_DIR)
    return {"counts": counts, **get_settings(), "max_parallel": JOB_SLOTS.limit,
            "download_dir": DOWNLOAD_DIR, "used_bytes": used, "files": files,
            "free_bytes": shutil.disk_usage(DOWNLOAD_DIR).free,
            "ytdlp": yt_dlp.version.__version__, "ffmpeg": shutil.which("ffmpeg") is not None}


@app.get("/api/stats")
def api_stats():
    return jsonify(collect_stats())


# ---------- Menu pages: Dashboard, Queue, AI / MCP, User Manual ----------
@app.get("/dashboard")
def dashboard():
    db = get_db()
    failures = db.execute("SELECT * FROM downloads WHERE status IN ('failed', 'cancelled')"
                          " ORDER BY id DESC LIMIT 5").fetchall()
    return render_template("dashboard.html", stats=collect_stats(), recent=playable_videos()[:6],
                           failures=failures, qualities=QUALITIES, active="dashboard")


@app.get("/queue")
def queue():
    db = get_db()
    jobs = db.execute("SELECT * FROM downloads WHERE status = 'downloading' ORDER BY id").fetchall()
    finished = db.execute("SELECT * FROM downloads WHERE status != 'downloading' ORDER BY id DESC LIMIT 10").fetchall()
    return render_template("queue.html", jobs=jobs, finished=finished, active="queue")


@app.get("/ai")
def ai():
    server_path = os.path.join(BASE_DIR, "mcp_server.py")
    base_url = request.host_url.rstrip("/")
    desktop = {"mcpServers": {"reel": {"command": sys.executable, "args": [server_path]}}}
    if base_url != "http://127.0.0.1:5000":
        desktop["mcpServers"]["reel"]["env"] = {"REEL_URL": base_url}
    return render_template("ai.html", python=sys.executable, server_path=server_path, base_url=base_url,
                           desktop_json=json.dumps(desktop, indent=2), active="ai")


@app.get("/manual")
def manual():
    return render_template("manual.html", active="manual")


@app.get("/healthz")
def healthz():
    """Liveness check for Docker: app is up and the database answers."""
    get_db().execute("SELECT 1").fetchone()
    return jsonify({"status": "ok"})


@app.get("/api/progress")
def api_progress():
    """Progress for the given ids: ?ids=1,2,3"""
    ids = [int(x) for x in request.args.get("ids", "").split(",") if x.strip().isdigit()][:100]
    if not ids:
        return jsonify({})
    marks = ",".join("?" * len(ids))
    rows = get_db().execute(f"SELECT id, status FROM downloads WHERE id IN ({marks})", ids).fetchall()
    with PROGRESS_LOCK:
        live = {k: dict(v) for k, v in PROGRESS.items()}
    return jsonify({str(r["id"]): {"status": r["status"], **live.get(r["id"], {})} for r in rows})


@app.get("/thumb/<int:item_id>")
def thumb(item_id):
    """Thumbnail image; fetched from Facebook on first request if it isn't on disk yet."""
    row = get_db().execute("SELECT * FROM downloads WHERE id = ?", (item_id,)).fetchone()
    if not file_path_for(row):
        return "Not found", 404
    path = thumb_path_for(row)
    if not path and item_id not in THUMB_FAILED:
        with THUMB_LOCK:  # one fetch at a time; re-check after waiting
            path = thumb_path_for(row)
            if not path and item_id not in THUMB_FAILED:
                try:
                    fetch_thumbnail(row["url"])
                except Exception:  # noqa: BLE001 - fall back to video frame in the UI
                    pass
                path = thumb_path_for(row)
                if not path:
                    THUMB_FAILED.add(item_id)
    if not path:
        return "No thumbnail", 404
    # Explicit mimetype: Windows' registry often lacks .webp
    return send_file(path, mimetype=IMG_MIMES[os.path.splitext(path)[1].lower()], max_age=86400)


@app.get("/file/<int:item_id>")
def get_file(item_id):
    row = get_db().execute("SELECT * FROM downloads WHERE id = ?", (item_id,)).fetchone()
    if not row or not row["filename"]:
        flash(_("File not found."), "error")
        return redirect(url_for("index"))
    path = os.path.join(DOWNLOAD_DIR, os.path.basename(row["filename"]))
    if os.path.exists(path):
        return send_file(path, as_attachment=True, download_name=row["filename"])
    if row["drive_file_id"]:
        return drive_proxy(row["drive_file_id"], download_name=row["filename"])
    flash(_("File was removed from disk."), "error")
    return redirect(url_for("index"))


@app.post("/delete/<int:item_id>")
def delete(item_id):
    db = get_db()
    row = db.execute("SELECT filename, status, drive_file_id FROM downloads WHERE id = ?", (item_id,)).fetchone()
    if row and row["status"] == "downloading":
        flash(_("Can't delete while downloading."), "error")
        return back_to_index()
    if row and row["filename"]:
        path = os.path.join(DOWNLOAD_DIR, os.path.basename(row["filename"]))
        # Only delete the file if no other record points to it
        others = db.execute(
            "SELECT COUNT(*) FROM downloads WHERE filename = ? AND id != ?", (row["filename"], item_id)
        ).fetchone()[0]
        if others == 0:
            thumb_path = thumb_path_for(row)
            for p in (path, thumb_path):
                if p and os.path.exists(p):
                    os.remove(p)
    if row and row["drive_file_id"]:
        try:
            gdrive.delete_file(row["drive_file_id"])
        except gdrive.DriveError:
            pass
    db.execute("DELETE FROM downloads WHERE id = ?", (item_id,))
    db.commit()
    return back_to_index()


@app.template_filter("platform")
def platform_filter(url):
    """'YouTube' or 'Facebook', for a download's source link."""
    return "YouTube" if YT_URL_RE.match(url) else "Facebook"


@app.template_filter("filesize")
def filesize_filter(n):
    if not n:
        return "-"
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024:
            return f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TB"


init_db()

if __name__ == "__main__":
    # threaded=True so progress polling works while downloads run
    app.run(debug=True, port=5000, threaded=True)
