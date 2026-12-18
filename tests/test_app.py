import os
import re
import sqlite3
import sys
from datetime import datetime, timedelta

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app as appmod  # noqa: E402

URL = "https://www.facebook.com/reel/1703420091390637"


@pytest.fixture
def client(tmp_path, monkeypatch):
    dl = tmp_path / "downloads"
    dl.mkdir()
    monkeypatch.setattr(appmod, "DB_PATH", str(tmp_path / "test.db"))
    monkeypatch.setattr(appmod, "DOWNLOAD_DIR", str(dl))
    # Run jobs synchronously so tests are deterministic
    monkeypatch.setattr(appmod, "start_job", appmod.run_job)
    appmod.PROGRESS.clear()
    appmod.THUMB_FAILED.clear()
    appmod.CANCELLED.clear()
    appmod.JOB_FILES.clear()
    monkeypatch.setattr(appmod, "JOB_SLOTS", appmod.JobLimiter(2))
    # Never hit the network for thumbnails in tests unless a test opts in
    monkeypatch.setattr(appmod, "fetch_thumbnail", lambda url: (_ for _ in ()).throw(RuntimeError("offline")))
    appmod.init_db()
    appmod.app.config["TESTING"] = True
    with appmod.app.test_client() as c:
        yield c


def fake_download(dl_dir, title="Test reel"):
    def _f(url, progress_hook=None):
        path = os.path.join(dl_dir, "1703420091390637.mp4")
        if progress_hook:
            progress_hook({"status": "downloading", "downloaded_bytes": 1024, "total_bytes": 2048,
                           "speed": 512.0, "eta": 2})
            progress_hook({"status": "finished"})
        with open(path, "wb") as f:
            f.write(b"\x00" * 2048)
        return {"video_id": "1703420091390637", "title": title, "path": path}
    return _f


def rows():
    with sqlite3.connect(appmod.DB_PATH) as db:
        db.row_factory = sqlite3.Row
        return db.execute("SELECT * FROM downloads ORDER BY id").fetchall()


def insert_downloading(url=URL):
    with sqlite3.connect(appmod.DB_PATH) as db:
        return db.execute("INSERT INTO downloads (url, status, created_at) VALUES (?, 'downloading', 'now')",
                          (url,)).lastrowid


def test_theme_switcher_present(client):
    html = client.get("/").data
    for t in (b"light", b"warm", b"dark"):
        assert b'data-set-theme="' + t + b'"' in html
        assert b'[data-theme="' + t + b'"]' in html
    assert b"localStorage.getItem('theme')" in html


def test_sidebar_nav_and_count(client, monkeypatch):
    monkeypatch.setattr(appmod, "download_reel", fake_download(appmod.DOWNLOAD_DIR))
    client.post("/download", data={"url": URL})
    html = client.get("/").data.decode()
    assert 'class="sidebar"' in html and 'href="/videos"' in html
    assert '<span class="count">1</span>' in html
    assert 'href="/" class="active"' in html
    assert 'href="/videos" class="active"' in client.get("/videos").data.decode()


def test_videos_empty(client):
    assert b"No videos yet" in client.get("/videos").data


def test_videos_and_play(client, monkeypatch):
    monkeypatch.setattr(appmod, "download_reel", fake_download(appmod.DOWNLOAD_DIR))
    client.post("/download", data={"url": URL})
    client.post("/download", data={"url": URL})
    grid = client.get("/videos").data.decode()
    assert 'href="/play/1"' in grid and 'href="/play/2"' in grid and 'src="/thumb/1"' in grid and 'data-video="/stream/1#t=1"' in grid

    # Newest first: 2 then 1 -> on /play/2 there's Next (1) but no Prev
    page = client.get("/play/2").data.decode()
    assert 'id="player" src="/stream/2"' in page
    assert 'href="/play/1" id="next-link"' in page and "Prev" not in page
    page1 = client.get("/play/1").data.decode()
    assert 'href="/play/2">⏮ Prev' in page1 and 'id="next-link"' not in page1

    # History table has Play button
    assert b'href="/play/1"' in client.get("/").data


def test_play_has_mode_switch(client, monkeypatch):
    monkeypatch.setattr(appmod, "download_reel", fake_download(appmod.DOWNLOAD_DIR))
    client.post("/download", data={"url": URL})
    page = client.get("/play/1").data.decode()
    assert 'data-set-mode="default"' in page and 'data-set-mode="cinema"' in page
    assert "localStorage.getItem('playerMode')" in page


def test_play_missing_redirects(client, monkeypatch):
    r = client.get("/play/42", follow_redirects=True)
    assert b"Video not found" in r.data
    # failed rows are not playable
    def boom(url, progress_hook=None):
        raise RuntimeError("x")
    monkeypatch.setattr(appmod, "download_reel", boom)
    client.post("/download", data={"url": URL})
    assert client.get("/play/1").status_code == 302
    assert client.get("/stream/1").status_code == 404


def test_stream_inline_and_range(client, monkeypatch):
    monkeypatch.setattr(appmod, "download_reel", fake_download(appmod.DOWNLOAD_DIR))
    client.post("/download", data={"url": URL})
    r = client.get("/stream/1")
    assert r.status_code == 200 and r.mimetype == "video/mp4"
    assert "attachment" not in r.headers.get("Content-Disposition", "")
    r.close()
    r = client.get("/stream/1", headers={"Range": "bytes=100-199"})
    assert r.status_code == 206 and len(r.data) == 100
    assert r.headers["Content-Range"] == "bytes 100-199/2048"
    r.close()


def test_stream_file_deleted_from_disk(client, monkeypatch):
    monkeypatch.setattr(appmod, "download_reel", fake_download(appmod.DOWNLOAD_DIR))
    client.post("/download", data={"url": URL})
    os.remove(os.path.join(appmod.DOWNLOAD_DIR, "1703420091390637.mp4"))
    assert client.get("/stream/1").status_code == 404
    assert b"No videos yet" in client.get("/videos").data


def seed_videos(tmp_dir):
    """Insert 3 playable videos with different titles/sizes/dates; returns nothing."""
    today = datetime.now()
    data = [  # (video_id, title, size, created_at)
        ("111", "Cat compilation funny", 3000, (today - timedelta(days=40)).isoformat(timespec="seconds")),
        ("222", "Dog training tips", 1000, (today - timedelta(days=3)).isoformat(timespec="seconds")),
        ("333", "SS3 EP.2 การเปลี่ยนแปลง", 2000, today.isoformat(timespec="seconds")),
    ]
    with sqlite3.connect(appmod.DB_PATH) as db:
        for vid, title, size, created in data:
            with open(os.path.join(tmp_dir, f"{vid}.mp4"), "wb") as f:
                f.write(b"\x00" * size)
            db.execute("INSERT INTO downloads (url, video_id, title, filename, filesize, status, created_at)"
                       " VALUES (?, ?, ?, ?, ?, 'success', ?)",
                       (f"https://www.facebook.com/reel/{vid}", vid, title, f"{vid}.mp4", size, created))


def tile_order(html):
    return re.findall(r'class="tile" href="/play/(\d+)', html)


@pytest.mark.parametrize("query,expected", [
    ("", ["3", "2", "1"]),                       # default newest first
    ("?q=cat", ["1"]),                           # title, case-insensitive
    ("?q=CAT", ["1"]),
    ("?q=reel/222", ["2"]),                      # url
    ("?q=333", ["3"]),                           # video id
    ("?q=การเปลี่ยน", ["3"]),                      # Thai text
    ("?q=nomatch", []),
    ("?period=today", ["3"]),
    ("?period=7d", ["3", "2"]),
    ("?period=30d", ["3", "2"]),
    ("?sort=oldest", ["1", "2", "3"]),
    ("?sort=largest", ["1", "3", "2"]),
    ("?sort=smallest", ["2", "3", "1"]),
    ("?sort=title", ["1", "2", "3"]),
    ("?q=ti&sort=oldest", ["1", "2"]),           # 'compilation' + 'training'
    ("?q=ti&period=7d&sort=oldest", ["2"]),       # combined: 'Dog training tips' (cat is 40d old)
    ("?sort=bogus&period=bogus", ["3", "2", "1"]),  # invalid values ignored
])
def test_videos_search_filter_sort(client, query, expected):
    seed_videos(appmod.DOWNLOAD_DIR)
    html = client.get("/videos" + query).data.decode()
    assert tile_order(html) == expected
    assert f"Showing {len(expected)} of 3 videos" in html
    if not expected:
        assert "No videos match your filters" in html


def test_videos_filter_ui_state(client):
    seed_videos(appmod.DOWNLOAD_DIR)
    html = client.get("/videos?q=dog&sort=largest").data.decode()
    assert 'value="dog"' in html and '<option value="largest" selected' in html
    assert "Clear filters" in html
    assert 'href="/play/2?q=dog&amp;sort=largest"' in html  # filter carried to play links
    assert "Clear filters" not in client.get("/videos").data.decode()


def test_search_input_escaped(client):
    seed_videos(appmod.DOWNLOAD_DIR)
    html = client.get('/videos?q="><script>alert(1)</script>').data.decode()
    assert "<script>alert(1)</script>" not in html


def test_play_respects_filter(client):
    seed_videos(appmod.DOWNLOAD_DIR)
    # Filter 7d sorted oldest -> [2, 3]; on 2, next is 3 with filter kept, playlist has 2 items
    html = client.get("/play/2?period=7d&sort=oldest").data.decode()
    assert 'href="/play/3?sort=oldest&amp;period=7d" id="next-link"' in html \
        or 'href="/play/3?period=7d&amp;sort=oldest" id="next-link"' in html
    assert "Prev" not in html and len(re.findall(r'class="item', html)) == 2
    assert "show all" in html


def test_play_outside_filter_falls_back_to_all(client):
    seed_videos(appmod.DOWNLOAD_DIR)
    html = client.get("/play/1?q=dog").data.decode()  # video 1 doesn't match 'dog'
    assert 'id="player" src="/stream/1"' in html and len(re.findall(r'class="item', html)) == 3


# ---------- Thumbnails ----------
JPEG = b"\xff\xd8\xff\xe0fakejpeg"


def test_thumb_served_from_disk(client, monkeypatch):
    monkeypatch.setattr(appmod, "download_reel", fake_download(appmod.DOWNLOAD_DIR))
    client.post("/download", data={"url": URL})
    with open(os.path.join(appmod.DOWNLOAD_DIR, "1703420091390637.jpg"), "wb") as f:
        f.write(JPEG)
    r = client.get("/thumb/1")
    assert r.status_code == 200 and r.mimetype == "image/jpeg" and r.data == JPEG
    assert "max-age=86400" in r.headers["Cache-Control"]
    r.close()


@pytest.mark.parametrize("ext,mime", [(".webp", "image/webp"), (".png", "image/png")])
def test_thumb_other_formats(client, monkeypatch, ext, mime):
    monkeypatch.setattr(appmod, "download_reel", fake_download(appmod.DOWNLOAD_DIR))
    client.post("/download", data={"url": URL})
    open(os.path.join(appmod.DOWNLOAD_DIR, "1703420091390637" + ext), "wb").close()
    r = client.get("/thumb/1")
    assert r.status_code == 200 and r.mimetype == mime
    r.close()


def test_thumb_fetched_lazily_once(client, monkeypatch):
    monkeypatch.setattr(appmod, "download_reel", fake_download(appmod.DOWNLOAD_DIR))
    client.post("/download", data={"url": URL})
    calls = []

    def fetch(url):
        calls.append(url)
        with open(os.path.join(appmod.DOWNLOAD_DIR, "1703420091390637.jpg"), "wb") as f:
            f.write(JPEG)
    monkeypatch.setattr(appmod, "fetch_thumbnail", fetch)
    for _ in range(3):
        r = client.get("/thumb/1")
        assert r.status_code == 200
        r.close()
    assert calls == [URL]  # fetched once, then served from disk


def test_thumb_fetch_failure_cached(client, monkeypatch):
    monkeypatch.setattr(appmod, "download_reel", fake_download(appmod.DOWNLOAD_DIR))
    client.post("/download", data={"url": URL})
    calls = []

    def fail(url):
        calls.append(url)
        raise RuntimeError("no thumbnail")
    monkeypatch.setattr(appmod, "fetch_thumbnail", fail)
    assert client.get("/thumb/1").status_code == 404
    assert client.get("/thumb/1").status_code == 404
    assert len(calls) == 1  # not retried on every page load


def test_thumb_not_for_missing_or_failed(client):
    assert client.get("/thumb/999").status_code == 404


def test_thumb_in_playlist_and_poster(client, monkeypatch):
    monkeypatch.setattr(appmod, "download_reel", fake_download(appmod.DOWNLOAD_DIR))
    client.post("/download", data={"url": URL})
    html = client.get("/play/1").data.decode()
    assert 'poster="/thumb/1"' in html and 'onerror="thumbFallback(this)"' in html


def test_delete_removes_thumbnail(client, monkeypatch):
    monkeypatch.setattr(appmod, "download_reel", fake_download(appmod.DOWNLOAD_DIR))
    client.post("/download", data={"url": URL})
    thumb_file = os.path.join(appmod.DOWNLOAD_DIR, "1703420091390637.jpg")
    open(thumb_file, "wb").close()
    client.post("/delete/1")
    assert not os.path.exists(thumb_file)


# ---------- Google Drive storage ----------
def test_drive_folder_id_extracted_from_url(client, monkeypatch):
    monkeypatch.setattr(appmod.gdrive, "service_account_info", lambda: {"client_email": "svc@example.iam"})
    r = client.post("/settings/drive",
                     data={"drive_enabled": "on",
                           "drive_folder": "https://drive.google.com/drive/folders/ABC123?usp=sharing"},
                     follow_redirects=True)
    assert "Settings saved." in r.data.decode()
    assert appmod.get_settings()["drive_folder"] == "ABC123"
    assert appmod.get_settings()["drive_enabled"] == "1"


def test_drive_enable_without_folder_rejected(client):
    r = client.post("/settings/drive", data={"drive_enabled": "on", "drive_folder": ""}, follow_redirects=True)
    assert "Enter a Google Drive folder link or ID" in r.data.decode()
    assert appmod.get_settings()["drive_enabled"] == "0"


def test_drive_disable_keeps_folder(client):
    client.post("/settings/drive", data={"drive_enabled": "on", "drive_folder": "ABC123"})
    client.post("/settings/drive", data={"drive_folder": "ABC123"})  # checkbox omitted = unchecked
    assert appmod.get_settings() == {**appmod.DEFAULT_SETTINGS, "drive_folder": "ABC123"}


def test_drive_sync_requires_configuration(client):
    r = client.post("/settings/drive-sync", follow_redirects=True)
    assert "add the service account key file and a folder" in r.data.decode()


def test_download_uploads_to_drive_and_frees_local_disk(client, monkeypatch):
    monkeypatch.setattr(appmod, "download_reel", fake_download(appmod.DOWNLOAD_DIR))
    monkeypatch.setattr(appmod.gdrive, "is_configured", lambda folder_id: True)
    monkeypatch.setattr(appmod.gdrive, "upload_file",
                         lambda path, name, folder_id: {"id": "drv1", "webViewLink": "https://drive/drv1"})
    client.post("/settings/drive", data={"drive_enabled": "on", "drive_folder": "ABC123"})

    client.post("/download", data={"url": URL})

    row = rows()[0]
    assert row["drive_file_id"] == "drv1" and row["drive_link"] == "https://drive/drv1"
    assert not os.path.exists(os.path.join(appmod.DOWNLOAD_DIR, "1703420091390637.mp4"))


def test_drive_upload_failure_keeps_local_file(client, monkeypatch):
    monkeypatch.setattr(appmod, "download_reel", fake_download(appmod.DOWNLOAD_DIR))
    monkeypatch.setattr(appmod.gdrive, "is_configured", lambda folder_id: True)

    def boom(path, name, folder_id):
        raise appmod.gdrive.DriveError("quota exceeded")
    monkeypatch.setattr(appmod.gdrive, "upload_file", boom)
    client.post("/settings/drive", data={"drive_enabled": "on", "drive_folder": "ABC123"})

    client.post("/download", data={"url": URL})

    row = rows()[0]
    assert row["status"] == "success" and row["drive_file_id"] is None
    assert os.path.exists(os.path.join(appmod.DOWNLOAD_DIR, "1703420091390637.mp4"))


class FakeDriveResponse:
    """Stand-in for a `requests` streaming response, as gdrive.media_response() returns."""

    def __init__(self, body: bytes, status_code=200, headers=None):
        self.body = body
        self.status_code = status_code
        self.headers = headers or {"Content-Type": "video/mp4", "Content-Length": str(len(body))}
        self.closed = False

    def iter_content(self, chunk_size):
        yield self.body

    def close(self):
        self.closed = True


def test_stream_proxies_from_drive_when_local_file_is_gone(client, monkeypatch):
    monkeypatch.setattr(appmod, "download_reel", fake_download(appmod.DOWNLOAD_DIR))
    monkeypatch.setattr(appmod.gdrive, "is_configured", lambda folder_id: True)
    monkeypatch.setattr(appmod.gdrive, "upload_file",
                         lambda path, name, folder_id: {"id": "drv1", "webViewLink": "https://drive/drv1"})
    client.post("/settings/drive", data={"drive_enabled": "on", "drive_folder": "ABC123"})
    client.post("/download", data={"url": URL})  # uploaded to Drive, local copy removed

    fake = FakeDriveResponse(b"drive-bytes")
    monkeypatch.setattr(appmod.gdrive, "media_response", lambda file_id, range_header: fake)
    r = client.get("/stream/1")
    assert r.status_code == 200 and r.data == b"drive-bytes"
    assert fake.closed


def test_file_download_proxies_from_drive_with_attachment_header(client, monkeypatch):
    monkeypatch.setattr(appmod, "download_reel", fake_download(appmod.DOWNLOAD_DIR))
    monkeypatch.setattr(appmod.gdrive, "is_configured", lambda folder_id: True)
    monkeypatch.setattr(appmod.gdrive, "upload_file",
                         lambda path, name, folder_id: {"id": "drv1", "webViewLink": "https://drive/drv1"})
    client.post("/settings/drive", data={"drive_enabled": "on", "drive_folder": "ABC123"})
    client.post("/download", data={"url": URL})

    fake = FakeDriveResponse(b"drive-bytes")
    monkeypatch.setattr(appmod.gdrive, "media_response", lambda file_id, range_header: fake)
    r = client.get("/file/1")
    assert r.data == b"drive-bytes"
    assert 'attachment; filename="1703420091390637.mp4"' in r.headers["Content-Disposition"]


def test_stream_missing_everywhere_is_404(client, monkeypatch):
    monkeypatch.setattr(appmod, "download_reel", fake_download(appmod.DOWNLOAD_DIR))
    client.post("/download", data={"url": URL})
    os.remove(os.path.join(appmod.DOWNLOAD_DIR, "1703420091390637.mp4"))
    assert client.get("/stream/1").status_code == 404  # no drive_file_id either


def test_delete_also_deletes_drive_file(client, monkeypatch):
    monkeypatch.setattr(appmod, "download_reel", fake_download(appmod.DOWNLOAD_DIR))
    monkeypatch.setattr(appmod.gdrive, "is_configured", lambda folder_id: True)
    monkeypatch.setattr(appmod.gdrive, "upload_file",
                         lambda path, name, folder_id: {"id": "drv1", "webViewLink": "https://drive/drv1"})
    client.post("/settings/drive", data={"drive_enabled": "on", "drive_folder": "ABC123"})
    client.post("/download", data={"url": URL})

    deleted = []
    monkeypatch.setattr(appmod.gdrive, "delete_file", lambda file_id: deleted.append(file_id))
    client.post("/delete/1")
    assert deleted == ["drv1"]


def test_drive_sync_uploads_pending_local_videos(client, monkeypatch):
    monkeypatch.setattr(appmod, "download_reel", fake_download(appmod.DOWNLOAD_DIR))
    client.post("/download", data={"url": URL})  # downloaded locally, Drive not yet enabled

    monkeypatch.setattr(appmod.gdrive, "is_configured", lambda folder_id: True)
    monkeypatch.setattr(appmod.gdrive, "upload_file",
                         lambda path, name, folder_id: {"id": "drv2", "webViewLink": "https://drive/drv2"})
    client.post("/settings/drive", data={"drive_enabled": "on", "drive_folder": "ABC123"})

    r = client.post("/settings/drive-sync", follow_redirects=True)
    assert "Uploaded 1 video to Google Drive." in r.data.decode()
    row = rows()[0]
    assert row["drive_file_id"] == "drv2"
    assert not os.path.exists(os.path.join(appmod.DOWNLOAD_DIR, "1703420091390637.mp4"))


# ---------- Settings ----------
def test_settings_page_defaults(client):
    html = client.get("/settings").data.decode()
    assert 'href="/settings" class="active"' in html
    assert 'id="par2" value="2" checked' in html
    assert '<option value="best" selected' in html
    assert appmod.yt_dlp.version.__version__ in html and appmod.DOWNLOAD_DIR in html


def test_settings_save_and_apply(client):
    r = client.post("/settings", data={"max_parallel": "4", "quality": "720"}, follow_redirects=True)
    html = r.data.decode()
    assert "Settings saved." in html
    assert 'id="par4" value="4" checked' in html and '<option value="720" selected' in html
    assert appmod.get_settings() == {**appmod.DEFAULT_SETTINGS, "max_parallel": "4", "quality": "720"}
    assert appmod.JOB_SLOTS.limit == 4
    assert "4 at a time" in client.get("/").data.decode()
    # persisted: re-init (like a server restart) keeps them
    appmod.JOB_SLOTS.set_limit(2)
    appmod.init_db()
    assert appmod.JOB_SLOTS.limit == 4


@pytest.mark.parametrize("data", [
    {"max_parallel": "0", "quality": "best"}, {"max_parallel": "6", "quality": "best"},
    {"max_parallel": "x", "quality": "best"}, {"max_parallel": "2", "quality": "4k"}, {},
])
def test_settings_invalid(client, data):
    r = client.post("/settings", data=data, follow_redirects=True)
    assert b"Invalid settings." in r.data
    assert appmod.get_settings() == appmod.DEFAULT_SETTINGS


# ---------- Branding (app name) ----------
def test_default_site_name_everywhere(client):
    assert appmod.get_settings()["site_name"] == "Reel Downloader"
    home = client.get("/").data.decode()
    assert "Reel Downloader</title>" in home
    assert '<div class="brand"><span class="logo">▶</span> Reel Downloader</div>' in home
    assert "<strong>Reel Downloader</strong>" in home


def test_rename_site_name_propagates(client):
    r = client.post("/settings/branding", data={"site_name": "My Reels"}, follow_redirects=True)
    assert "Settings saved." in r.data.decode()
    assert appmod.get_settings()["site_name"] == "My Reels"

    home = client.get("/").data.decode()
    assert "My Reels" in home and "Reel Downloader" not in home
    manual = client.get("/manual").data.decode()
    assert "My Reels saves Facebook reels" in manual


def test_site_name_blank_rejected(client):
    client.post("/settings/branding", data={"site_name": "My Reels"})
    r = client.post("/settings/branding", data={"site_name": "   "}, follow_redirects=True)
    assert "Invalid settings." in r.data.decode()
    assert appmod.get_settings()["site_name"] == "My Reels"  # unchanged


def test_quality_used_by_downloader(client, monkeypatch):
    captured = {}

    class FakeYDL:
        def __init__(self, opts):
            captured.update(opts)
        def __enter__(self):
            return self
        def __exit__(self, *a):
            pass
        def extract_info(self, url, download):
            return {"id": "1", "title": "t", "requested_downloads": [{"filepath": "x.mp4"}]}
    monkeypatch.setattr(appmod.yt_dlp, "YoutubeDL", FakeYDL)
    monkeypatch.setattr(appmod.shutil, "which", lambda name: None)
    client.post("/settings", data={"max_parallel": "2", "quality": "480"})
    appmod.download_reel(URL)
    assert captured["format"] == "best[ext=mp4][height<=480]/sd/best[ext=mp4]/best"
    assert captured["writethumbnail"] is True


@pytest.mark.parametrize("quality,ffmpeg,expected", [
    ("best", False, "best[ext=mp4]/best"),
    ("best", True, "bestvideo+bestaudio/best"),
    ("720", True, "bestvideo[height<=720]+bestaudio/best[height<=720]/best"),
    ("1080", False, "best[ext=mp4][height<=1080]/best[ext=mp4]/best"),
    ("480", False, "best[ext=mp4][height<=480]/sd/best[ext=mp4]/best"),
    ("bogus", False, "best[ext=mp4]/best"),
])
def test_format_for(quality, ffmpeg, expected):
    assert appmod.format_for(quality, ffmpeg) == expected


def test_clear_failed(client, monkeypatch):
    monkeypatch.setattr(appmod, "download_reel", fake_download(appmod.DOWNLOAD_DIR))
    client.post("/download", data={"url": URL})  # success

    def boom(url, progress_hook=None):
        raise RuntimeError("x")
    monkeypatch.setattr(appmod, "download_reel", boom)
    client.post("/download", data={"url": URL})
    client.post("/download", data={"url": URL})
    assert "2 failed entries" in client.get("/settings").data.decode()
    r = client.post("/settings/clear-failed", follow_redirects=True)
    assert b"Removed 2 failed entries" in r.data
    assert [x["status"] for x in rows()] == ["success"]


def test_retry_thumbnails(client):
    appmod.THUMB_FAILED.update({1, 2, 3})
    r = client.post("/settings/retry-thumbnails", follow_redirects=True)
    assert b"fetched again for 3 videos" in r.data and appmod.THUMB_FAILED == set()


def test_limiter_raise_wakes_queued_jobs():
    import threading
    import time
    lim = appmod.JobLimiter(1)
    inside, release = [], threading.Event()

    def worker(n):
        with lim:
            inside.append(n)
            release.wait(5)
    ts = [threading.Thread(target=worker, args=(i,), daemon=True) for i in range(3)]
    for t in ts:
        t.start()
    time.sleep(0.2)
    assert len(inside) == 1 and lim.active == 1
    lim.set_limit(3)  # raising the limit lets queued jobs start right away
    time.sleep(0.2)
    assert len(inside) == 3 and lim.active == 3
    release.set()
    for t in ts:
        t.join(2)
    assert lim.active == 0


# ---------- Cancel ----------
def threaded_jobs(monkeypatch):
    import threading
    monkeypatch.setattr(appmod, "start_job", lambda i, u: threading.Thread(target=appmod.run_job, args=(i, u),
                                                                          daemon=True).start())


def wait_for(cond, timeout=5.0):
    import time
    end = time.time() + timeout
    while time.time() < end:
        if cond():
            return True
        time.sleep(0.05)
    return False


def endless_download(dl_dir, started):
    """Fake yt-dlp: writes a .part file and keeps reporting progress until the hook raises."""
    import time

    def _f(url, progress_hook=None):
        vid = url.rstrip("/").rsplit("/", 1)[-1]
        final = os.path.join(dl_dir, f"{vid}.mp4")
        part = final + ".part"
        with open(part, "wb") as f:
            f.write(b"\x00" * 10)
        started.append(vid)
        for i in range(200):  # ~10s max
            progress_hook({"status": "downloading", "downloaded_bytes": i, "total_bytes": 1000,
                           "filename": final, "tmpfilename": part})
            time.sleep(0.05)
        raise AssertionError("download was never cancelled")
    return _f


def test_cancel_running_download(client, monkeypatch):
    threaded_jobs(monkeypatch)
    started = []
    monkeypatch.setattr(appmod, "download_reel", endless_download(appmod.DOWNLOAD_DIR, started))
    client.post("/download", data={"url": "https://www.facebook.com/reel/77"})
    assert wait_for(lambda: started)
    part = os.path.join(appmod.DOWNLOAD_DIR, "77.mp4.part")
    thumb_file = os.path.join(appmod.DOWNLOAD_DIR, "77.jpg")
    open(thumb_file, "wb").close()  # yt-dlp writes the thumbnail first
    assert os.path.exists(part)

    html = client.get("/").data.decode()
    assert 'action="/cancel/1"' in html and 'action="/delete/1"' not in html  # Cancel instead of Delete

    r = client.post("/cancel/1", follow_redirects=True)
    assert b"Download cancelled." in r.data
    assert rows()[0]["status"] == "cancelled" and rows()[0]["error"] == "Cancelled by user"
    # worker stops, cleans the partial file and frees its slot
    assert wait_for(lambda: not os.path.exists(part) and not os.path.exists(thumb_file))
    assert wait_for(lambda: appmod.JOB_SLOTS.active == 0 and 1 not in appmod.PROGRESS and not appmod.CANCELLED)
    assert rows()[0]["status"] == "cancelled"  # not overwritten with 'failed'
    assert 'action="/delete/1"' in client.get("/").data.decode()


def test_cancel_keeps_thumbnail_of_existing_video(client, monkeypatch):
    """Cancelling a re-download must not delete the thumbnail/video an earlier row still uses."""
    threaded_jobs(monkeypatch)
    for name in ("77.mp4", "77.jpg"):
        open(os.path.join(appmod.DOWNLOAD_DIR, name), "wb").close()
    started = []
    monkeypatch.setattr(appmod, "download_reel", endless_download(appmod.DOWNLOAD_DIR, started))
    client.post("/download", data={"url": "https://www.facebook.com/reel/77"})
    assert wait_for(lambda: started)
    client.post("/cancel/1")
    assert wait_for(lambda: appmod.JOB_SLOTS.active == 0 and not appmod.PROGRESS)
    assert os.path.exists(os.path.join(appmod.DOWNLOAD_DIR, "77.mp4"))
    assert os.path.exists(os.path.join(appmod.DOWNLOAD_DIR, "77.jpg"))
    assert not os.path.exists(os.path.join(appmod.DOWNLOAD_DIR, "77.mp4.part"))


def test_cancel_queued_download_never_starts(client, monkeypatch):
    threaded_jobs(monkeypatch)
    monkeypatch.setattr(appmod, "JOB_SLOTS", appmod.JobLimiter(1))
    started = []
    monkeypatch.setattr(appmod, "download_reel", endless_download(appmod.DOWNLOAD_DIR, started))
    client.post("/download", data={"urls": "https://www.facebook.com/reel/1\nhttps://www.facebook.com/reel/2"})
    assert wait_for(lambda: started == ["1"])
    assert wait_for(lambda: appmod.PROGRESS.get(2, {}).get("phase") == "queued")

    client.post("/cancel/2")
    assert rows()[1]["status"] == "cancelled"
    assert wait_for(lambda: 2 not in appmod.PROGRESS)  # queued thread exited
    assert started == ["1"]                              # job 2 never started downloading
    assert rows()[0]["status"] == "downloading"          # job 1 unaffected
    client.post("/cancel/1")
    assert wait_for(lambda: appmod.JOB_SLOTS.active == 0)


def test_cancel_all(client, monkeypatch):
    threaded_jobs(monkeypatch)
    started = []
    monkeypatch.setattr(appmod, "download_reel", endless_download(appmod.DOWNLOAD_DIR, started))
    client.post("/download", data={"urls": "\n".join(f"https://www.facebook.com/reel/{i}" for i in range(1, 5))})
    assert wait_for(lambda: len(started) == 2)  # 2 running, 2 queued
    html = client.get("/").data.decode()
    assert "Cancel all (4)" in html
    r = client.post("/cancel-all", follow_redirects=True)
    assert b"Cancelled 4 downloads." in r.data
    assert [x["status"] for x in rows()] == ["cancelled"] * 4
    assert wait_for(lambda: appmod.JOB_SLOTS.active == 0 and not appmod.PROGRESS)
    assert len(started) == 2
    assert b"Cancel all" not in client.get("/").data


def test_cancel_all_none_active(client):
    assert b"No active downloads." in client.post("/cancel-all", follow_redirects=True).data


def test_cancel_finished_or_missing(client, monkeypatch):
    monkeypatch.setattr(appmod, "download_reel", fake_download(appmod.DOWNLOAD_DIR))
    client.post("/download", data={"url": URL})
    for i in (1, 999):
        assert b"Nothing to cancel" in client.post(f"/cancel/{i}", follow_redirects=True).data
    assert rows()[0]["status"] == "success"


def test_redownload_after_cancel(client, monkeypatch):
    insert_downloading()
    client.post("/cancel/1")
    monkeypatch.setattr(appmod, "download_reel", fake_download(appmod.DOWNLOAD_DIR))
    r = client.post("/download", data={"url": URL}, follow_redirects=True)
    assert b"Started 1 download." in r.data and rows()[1]["status"] == "success"


def test_cancel_race_finished_download_kept(client, monkeypatch):
    """If the download completes before the cancel is noticed, keep the finished file as success."""
    def finishes_anyway(url, progress_hook=None):
        appmod.CANCELLED.add(1)
        return fake_download(appmod.DOWNLOAD_DIR)(url)
    monkeypatch.setattr(appmod, "download_reel", finishes_anyway)
    client.post("/download", data={"url": URL})
    assert rows()[0]["status"] == "success" and rows()[0]["error"] is None


def test_clear_failed_includes_cancelled(client):
    insert_downloading()
    client.post("/cancel/1")
    assert b"Removed 1 failed entry" in client.post("/settings/clear-failed", follow_redirects=True).data
    assert rows() == []


# ---------- Upload list (JSON) ----------
import io  # noqa: E402
import json  # noqa: E402


def upload(client, content, filename="list_for_download.json"):
    if not isinstance(content, (bytes, str)):
        content = json.dumps(content)
    if isinstance(content, str):
        content = content.encode("utf-8")
    return client.post("/upload-list", data={"file": (io.BytesIO(content), filename)},
                       content_type="multipart/form-data", follow_redirects=True)


@pytest.mark.parametrize("payload", [
    ["https://www.facebook.com/reel/1", "https://www.facebook.com/reel/2"],
    {"urls": ["https://www.facebook.com/reel/1", "https://www.facebook.com/reel/2"]},
    {"videos": [{"url": "https://www.facebook.com/reel/1"}, {"link": "https://www.facebook.com/reel/2"}]},
    [{"url": "https://www.facebook.com/reel/1", "note": "x"}, {"href": "https://www.facebook.com/reel/2"}],
])
def test_upload_list_formats(client, monkeypatch, payload):
    monkeypatch.setattr(appmod, "download_reel", multi_fake_download(appmod.DOWNLOAD_DIR))
    html = upload(client, payload).data.decode()
    assert "Loaded 2 URLs from list_for_download.json." in html
    assert "Started 2 downloads." in html
    assert [r["url"] for r in rows()] == ["https://www.facebook.com/reel/1", "https://www.facebook.com/reel/2"]
    assert all(r["status"] == "success" for r in rows())


def test_upload_list_mixed(client, monkeypatch):
    monkeypatch.setattr(appmod, "download_reel", multi_fake_download(appmod.DOWNLOAD_DIR))
    payload = {"urls": ["https://www.facebook.com/reel/1", " https://www.facebook.com/reel/1 ", "https://vimeo.com/x",
                        42, None, "", {"title": "no url"}, "https://fb.watch/9/"]}
    html = upload(client, payload).data.decode()
    assert "Loaded 3 URLs from list_for_download.json (4 unreadable entries ignored)." in html
    assert "Started 2 downloads." in html and "Skipped 1 invalid URL: https://vimeo.com/x" in html
    assert len(rows()) == 2


def test_upload_single_url_list_uses_bulk_messages(client):
    html = upload(client, ["https://vimeo.com/x"]).data.decode()
    assert "Skipped 1 invalid URL" in html and rows() == []


def test_upload_list_bom_and_large_ok(client, monkeypatch):
    monkeypatch.setattr(appmod, "download_reel", multi_fake_download(appmod.DOWNLOAD_DIR))
    urls = [f"https://www.facebook.com/reel/{i}" for i in range(120)]  # > paste limit of 50 is fine for files
    html = upload(client, b"\xef\xbb\xbf" + json.dumps(urls).encode()).data.decode()
    assert "Loaded 120 URLs" in html and len(rows()) == 120


@pytest.mark.parametrize("content,filename,message", [
    (b"", "list.json", "Invalid JSON"),
    (b"{not json", "list.json", "Invalid JSON in list.json"),
    (b'{"foo": 1}', "list.json", "Unsupported list format"),
    (b'"just a string"', "list.json", "Unsupported list format"),
    (b"[]", "list.json", "No URLs found in list.json"),
    (b'{"urls": []}', "list.json", "No URLs found"),
    (b"\xff\xfe\x00bad", "list.json", "not UTF-8"),
    (b'["https://www.facebook.com/reel/1"]', "list.txt", "is not a .json file"),
])
def test_upload_list_errors(client, content, filename, message):
    html = upload(client, content, filename).data.decode()
    assert message in html and rows() == []


def test_upload_list_no_file(client):
    r = client.post("/upload-list", data={}, content_type="multipart/form-data", follow_redirects=True)
    assert b"Choose a .json file" in r.data


def test_upload_list_too_many(client):
    urls = [f"https://www.facebook.com/reel/{i}" for i in range(appmod.MAX_LIST + 1)]
    html = upload(client, urls).data.decode()
    assert f"Too many URLs in the list ({appmod.MAX_LIST + 1})" in html and rows() == []


def test_upload_list_file_too_large(client):
    big = b"[" + b'"https://www.facebook.com/reel/1",' * 70000 + b'"x"]'  # > 2 MB
    assert b"File too large (max 2 MB)" in upload(client, big).data


def test_upload_list_skips_running(client, monkeypatch):
    monkeypatch.setattr(appmod, "download_reel", multi_fake_download(appmod.DOWNLOAD_DIR))
    insert_downloading("https://www.facebook.com/reel/1")
    html = upload(client, ["https://www.facebook.com/reel/1", "https://www.facebook.com/reel/2"]).data.decode()
    assert "Started 1 download." in html and "Skipped 1 already downloading" in html


def test_upload_filename_escaped(client):
    html = upload(client, b"{bad", "<script>alert(1)</script>.json").data.decode()
    assert "<script>alert(1)</script>" not in html


def test_list_template_download(client):
    r = client.get("/list-template.json")
    assert r.status_code == 200 and "list_for_download.json" in r.headers["Content-Disposition"]
    urls, bad = appmod.urls_from_json(json.loads(r.data))
    assert bad == 0 and urls[0].startswith("https://www.facebook.com/reel/")


def test_repo_sample_file_is_valid():
    path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "list_for_download.json")
    with open(path, encoding="utf-8") as f:
        urls, bad = appmod.urls_from_json(json.load(f))
    assert urls and bad == 0 and all(appmod.FB_URL_RE.match(u) for u in urls)


def test_index_has_upload_form(client):
    html = client.get("/").data.decode()
    assert 'action="/upload-list"' in html and 'enctype="multipart/form-data"' in html
    assert 'href="/list-template.json"' in html


# ---------- Find reels from a Page ----------
@pytest.mark.parametrize("page_url,expected", [
    ("https://www.facebook.com/somepage", "https://www.facebook.com/somepage/reels/"),
    ("https://www.facebook.com/somepage/", "https://www.facebook.com/somepage/reels/"),
    ("https://www.facebook.com/somepage/reels/", "https://www.facebook.com/somepage/reels/"),
    ("https://www.facebook.com/somepage/reels", "https://www.facebook.com/somepage/reels"),
    ("https://www.facebook.com/profile.php?id=123", "https://www.facebook.com/profile.php?id=123&sk=reels"),
    ("https://www.facebook.com/profile.php?id=123&sk=reels", "https://www.facebook.com/profile.php?id=123&sk=reels"),
])
def test_reels_tab_url(page_url, expected):
    assert appmod.reels_tab_url(page_url) == expected


def test_index_has_page_reels_form(client):
    html = client.get("/").data.decode()
    assert 'id="page-form"' in html and 'name="page_url"' in html
    assert 'id="page-preview"' in html and 'id="page-select-all"' in html


def post_page_reels(client, page_url):
    return client.post("/api/page-reels", json={"page_url": page_url})


def test_page_reels_invalid_url(client, monkeypatch):
    def boom(_url):
        raise AssertionError("should not scrape an invalid page URL")
    monkeypatch.setattr(appmod, "find_page_reels", boom)
    for bad in ("", "https://youtube.com/somepage", "not a url"):
        r = post_page_reels(client, bad)
        assert r.status_code == 400 and "Please enter a valid Facebook Page URL" in r.get_json()["error"]
    assert rows() == []


def test_page_reels_found_returns_urls(client, monkeypatch):
    urls = [f"https://www.facebook.com/reel/{i}" for i in (1, 2, 3)]
    monkeypatch.setattr(appmod, "find_page_reels", lambda page_url: urls)
    r = post_page_reels(client, "https://www.facebook.com/somepage")
    assert r.status_code == 200 and r.get_json() == {"urls": urls}
    assert rows() == []  # nothing queued yet: the client lets the user pick, then posts to /download


def test_page_reels_none_found(client, monkeypatch):
    monkeypatch.setattr(appmod, "find_page_reels", lambda page_url: [])
    r = post_page_reels(client, "https://www.facebook.com/somepage")
    data = r.get_json()
    assert r.status_code == 200 and data["urls"] == [] and "No reels found on that page." in data["message"]


def test_page_reels_login_wall(client, monkeypatch):
    def boom(_url):
        raise appmod.PageScrapeError("That page needs you to be logged in to Facebook to view it.")
    monkeypatch.setattr(appmod, "find_page_reels", boom)
    r = post_page_reels(client, "https://www.facebook.com/somepage")
    assert r.status_code == 502 and "needs you to be logged in to Facebook" in r.get_json()["error"]
    assert rows() == []


def test_page_reels_scrape_error(client, monkeypatch):
    def boom(_url):
        raise TimeoutError("network is unreachable")
    monkeypatch.setattr(appmod, "find_page_reels", boom)
    r = post_page_reels(client, "https://www.facebook.com/somepage")
    assert r.status_code == 502 and "Could not read that page." in r.get_json()["error"]
    assert rows() == []


def test_page_reels_requires_json(client):
    r = client.post("/api/page-reels", data={"page_url": "https://www.facebook.com/somepage"})
    assert r.status_code == 415


def fake_http_error(status, reason="Error"):
    response = type("Response", (), {"status": status, "reason": reason})()
    return appmod.YDLHTTPError(response)


@pytest.mark.parametrize("status,message", [
    (404, "That page wasn't found. Check the link and try again."),
    (500, "Facebook returned an error (500) for that page."),
])
def test_find_page_reels_http_error_messages(monkeypatch, status, message):
    class FakeYDL:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def urlopen(self, _req):
            raise fake_http_error(status)
    monkeypatch.setattr(appmod.yt_dlp, "YoutubeDL", lambda opts: FakeYDL())
    with appmod.app.test_request_context():
        with pytest.raises(appmod.PageScrapeError) as exc_info:
            appmod.find_page_reels("https://www.facebook.com/somepage")
    assert message in str(exc_info.value)


def test_page_reels_http_error_surfaces_in_response(client, monkeypatch):
    def boom(_url):
        raise appmod.PageScrapeError("Facebook returned an error (500) for that page. It may not be a public "
                                     "Page — try its plain facebook.com/<name> link instead.")
    monkeypatch.setattr(appmod, "find_page_reels", boom)
    r = post_page_reels(client, "https://www.facebook.com/61594930464834/")
    assert r.status_code == 502 and "Facebook returned an error (500)" in r.get_json()["error"]
    assert rows() == []


# ---------- Find videos from a YouTube Channel/Playlist ----------
def fake_ytdl_entries(entries):
    """A yt_dlp.YoutubeDL stand-in whose extract_info returns a canned flat-playlist result."""
    class FakeYDL:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def extract_info(self, _url, download=False):
            return {"entries": entries}
    return lambda opts: FakeYDL()


def test_find_channel_videos_dedupes_and_builds_urls(monkeypatch):
    entries = [{"id": "a"}, {"id": "b"}, {"id": "a"}, None, {"title": "no id"}]
    monkeypatch.setattr(appmod.yt_dlp, "YoutubeDL", fake_ytdl_entries(entries))
    assert appmod.find_channel_videos("https://www.youtube.com/@someone/videos") == [
        "https://www.youtube.com/watch?v=a", "https://www.youtube.com/watch?v=b",
    ]


def test_find_channel_videos_single_video_url(monkeypatch):
    class FakeYDL:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def extract_info(self, _url, download=False):
            return {"id": "onlyone"}  # no "entries": yt-dlp resolved a single video, not a playlist
    monkeypatch.setattr(appmod.yt_dlp, "YoutubeDL", lambda opts: FakeYDL())
    assert appmod.find_channel_videos("https://www.youtube.com/watch?v=onlyone") == [
        "https://www.youtube.com/watch?v=onlyone",
    ]


def post_channel_videos(client, channel_url):
    return client.post("/api/channel-videos", json={"channel_url": channel_url})


def test_channel_videos_invalid_url(client, monkeypatch):
    def boom(_url):
        raise AssertionError("should not look up an invalid channel URL")
    monkeypatch.setattr(appmod, "find_channel_videos", boom)
    for bad in ("", "https://vimeo.com/channel/x", "not a url"):
        r = post_channel_videos(client, bad)
        assert r.status_code == 400 and "Please enter a valid YouTube channel or playlist URL" in r.get_json()["error"]
    assert rows() == []


def test_channel_videos_found_returns_urls(client, monkeypatch):
    urls = [f"https://www.youtube.com/watch?v={i}" for i in ("a", "b", "c")]
    monkeypatch.setattr(appmod, "find_channel_videos", lambda channel_url: urls)
    r = post_channel_videos(client, "https://www.youtube.com/@somechannel")
    assert r.status_code == 200 and r.get_json() == {"urls": urls}
    assert rows() == []  # nothing queued yet: the client lets the user pick, then posts to /download


def test_channel_videos_none_found(client, monkeypatch):
    monkeypatch.setattr(appmod, "find_channel_videos", lambda channel_url: [])
    r = post_channel_videos(client, "https://www.youtube.com/@somechannel")
    data = r.get_json()
    assert r.status_code == 200 and data["urls"] == [] and "No videos found" in data["message"]


def test_channel_videos_download_error(client, monkeypatch):
    def boom(_url):
        raise appmod.yt_dlp.utils.DownloadError("ERROR: [youtube:tab] nope: Channel does not exist.")
    monkeypatch.setattr(appmod, "find_channel_videos", boom)
    r = post_channel_videos(client, "https://www.youtube.com/@doesnotexist")
    assert r.status_code == 502
    error = r.get_json()["error"]
    assert "Channel does not exist." in error and not error.startswith("ERROR:")


def test_channel_videos_generic_error(client, monkeypatch):
    def boom(_url):
        raise TimeoutError("network is unreachable")
    monkeypatch.setattr(appmod, "find_channel_videos", boom)
    r = post_channel_videos(client, "https://www.youtube.com/@somechannel")
    assert r.status_code == 502 and "may be private or unavailable" in r.get_json()["error"]
    assert rows() == []


def test_channel_videos_requires_json(client):
    r = client.post("/api/channel-videos", data={"channel_url": "https://www.youtube.com/@somechannel"})
    assert r.status_code == 415


def test_index_has_channel_finder_form(client):
    html = client.get("/").data.decode()
    assert 'id="channel-form"' in html and 'name="channel_url"' in html
    assert 'id="channel-preview"' in html and 'id="channel-select-all"' in html


# ---------- Docker support ----------
def test_healthz(client):
    r = client.get("/healthz")
    assert r.status_code == 200 and r.get_json() == {"status": "ok"}


def test_data_dir_env(tmp_path):
    """DATA_DIR moves reel.db and downloads/ (used by Docker volume /data)."""
    import subprocess
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    code = "import app; print(app.DB_PATH); print(app.DOWNLOAD_DIR)"
    out = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True,
                         env={**os.environ, "DATA_DIR": str(tmp_path)}, check=True).stdout.split("\n")
    assert out[0] == str(tmp_path / "reel.db") and out[1] == str(tmp_path / "downloads")
    assert (tmp_path / "reel.db").exists() and (tmp_path / "downloads").is_dir()


def test_index_empty(client):
    r = client.get("/")
    assert r.status_code == 200
    assert b"No downloads yet" in r.data


@pytest.mark.parametrize("bad", ["notaurl", "https://vimeo.com/watch?v=x", "https://evil.com/facebook.com/reel/1",
                                 "https://evil.com/youtube.com/watch?v=1", "javascript:alert(1)"])
def test_rejects_invalid_url(client, bad):
    for field in ("url", "urls"):
        r = client.post("/download", data={field: bad}, follow_redirects=True)
        assert b"Please enter a valid Facebook or YouTube URL" in r.data
    assert rows() == []


@pytest.mark.parametrize("empty", ["", "   ", "\n\n , "])
def test_rejects_empty(client, empty):
    r = client.post("/download", data={"urls": empty}, follow_redirects=True)
    assert b"at least one Facebook or YouTube URL" in r.data and rows() == []


# ---------- Bulk ----------
def multi_fake_download(dl_dir):
    def _f(url, progress_hook=None):
        vid = url.rstrip("/").rsplit("/", 1)[-1]
        path = os.path.join(dl_dir, f"{vid}.mp4")
        with open(path, "wb") as f:
            f.write(b"\x00" * 100)
        return {"video_id": vid, "title": f"Reel {vid}", "path": path}
    return _f


def test_parse_urls():
    text = " https://fb.watch/a/\nhttps://fb.watch/b/ , https://fb.watch/a/\r\n\n\thttps://fb.watch/c/,https://fb.watch/d/ "
    assert appmod.parse_urls(text) == ["https://fb.watch/a/", "https://fb.watch/b/", "https://fb.watch/c/",
                                       "https://fb.watch/d/"]
    assert appmod.parse_urls("") == [] and appmod.parse_urls(None) == []


def test_bulk_download_all_valid(client, monkeypatch):
    monkeypatch.setattr(appmod, "download_reel", multi_fake_download(appmod.DOWNLOAD_DIR))
    text = "https://www.facebook.com/reel/1\nhttps://www.facebook.com/reel/2\nhttps://www.facebook.com/reel/3"
    r = client.post("/download", data={"urls": text}, follow_redirects=True)
    assert b"Started 3 downloads (2 at a time, rest queued)." in r.data
    rs = rows()
    assert [x["url"][-1] for x in rs] == ["1", "2", "3"]
    assert all(x["status"] == "success" for x in rs)
    assert {x["filename"] for x in rs} == {"1.mp4", "2.mp4", "3.mp4"}


def test_bulk_mixed_invalid_duplicate_and_busy(client, monkeypatch):
    monkeypatch.setattr(appmod, "download_reel", multi_fake_download(appmod.DOWNLOAD_DIR))
    insert_downloading("https://www.facebook.com/reel/9")  # already running
    text = ("https://www.facebook.com/reel/1, https://www.facebook.com/reel/1 "   # duplicate in batch
            "https://vimeo.com/x notaurl https://www.facebook.com/reel/9 https://fb.watch/2/")
    html = client.post("/download", data={"urls": text}, follow_redirects=True).data.decode()
    assert "Started 2 downloads." in html
    assert "Skipped 1 already downloading: https://www.facebook.com/reel/9" in html
    assert "Skipped 2 invalid URLs: https://vimeo.com/x, notaurl" in html
    urls = [x["url"] for x in rows()]
    assert urls.count("https://www.facebook.com/reel/1") == 1 and "https://fb.watch/2/" in urls
    assert len(urls) == 3  # running 9 + two new


@pytest.mark.parametrize("good", [
    "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
    "https://youtu.be/dQw4w9WgXcQ",
    "https://music.youtube.com/watch?v=dQw4w9WgXcQ",
    "https://m.youtube.com/watch?v=dQw4w9WgXcQ",
])
def test_accepts_youtube_url(client, monkeypatch, good):
    def fake(url, progress_hook=None):
        path = os.path.join(appmod.DOWNLOAD_DIR, "dQw4w9WgXcQ.mp4")  # a real id, not derived from the raw URL
        with open(path, "wb") as f:
            f.write(b"\x00" * 100)
        return {"video_id": "dQw4w9WgXcQ", "title": "YouTube Test", "path": path}
    monkeypatch.setattr(appmod, "download_reel", fake)
    html = client.post("/download", data={"url": good}, follow_redirects=True).data.decode()
    assert "Started 1 download." in html
    assert [r["url"] for r in rows()] == [good]


def test_bulk_all_invalid(client):
    html = client.post("/download", data={"urls": "a b c"}, follow_redirects=True).data.decode()
    assert "Skipped 3 invalid URLs" in html and "Started" not in html and rows() == []


def test_bulk_too_many(client):
    text = "\n".join(f"https://www.facebook.com/reel/{i}" for i in range(appmod.MAX_BATCH + 1))
    html = client.post("/download", data={"urls": text}, follow_redirects=True).data.decode()
    assert f"Too many URLs ({appmod.MAX_BATCH + 1})" in html and rows() == []


def test_bulk_xss_in_invalid_url_escaped(client):
    html = client.post("/download", data={"urls": "<script>alert(1)</script>"}, follow_redirects=True).data.decode()
    assert "<script>alert(1)</script>" not in html


def test_bulk_concurrency_limit_real_threads(client, monkeypatch):
    """With real threads, never more than MAX_PARALLEL downloads run at once; extra jobs show 'queued'."""
    import threading
    import time
    monkeypatch.setattr(appmod, "start_job", lambda i, u: threading.Thread(target=appmod.run_job, args=(i, u),
                                                                          daemon=True).start())
    monkeypatch.setattr(appmod, "JOB_SLOTS", appmod.JobLimiter(2))
    release = threading.Event()
    active, peak, lock = [0], [0], threading.Lock()
    inner = multi_fake_download(appmod.DOWNLOAD_DIR)

    def slow(url, progress_hook=None):
        with lock:
            active[0] += 1
            peak[0] = max(peak[0], active[0])
        release.wait(5)
        with lock:
            active[0] -= 1
        return inner(url)
    monkeypatch.setattr(appmod, "download_reel", slow)

    text = "\n".join(f"https://www.facebook.com/reel/{i}" for i in range(1, 6))
    client.post("/download", data={"urls": text})
    time.sleep(0.3)
    phases = client.get("/api/progress?ids=1,2,3,4,5").get_json()
    assert sum(p.get("phase") == "queued" for p in phases.values()) == 3
    assert all(p["status"] == "downloading" for p in phases.values())

    release.set()
    for _ in range(50):
        if all(r["status"] == "success" for r in rows()):
            break
        time.sleep(0.1)
    assert all(r["status"] == "success" for r in rows()) and len(rows()) == 5
    assert peak[0] == 2


@pytest.mark.parametrize("good", [URL, "https://fb.watch/abc123/", "https://m.facebook.com/reel/1", "http://web.facebook.com/reel/1"])
def test_accepts_fb_urls(client, monkeypatch, good):
    monkeypatch.setattr(appmod, "download_reel", fake_download(appmod.DOWNLOAD_DIR))
    client.post("/download", data={"url": good})
    assert rows()[0]["status"] == "success"


def test_download_success_and_file_served(client, monkeypatch):
    monkeypatch.setattr(appmod, "download_reel", fake_download(appmod.DOWNLOAD_DIR))
    r = client.post("/download", data={"url": URL}, follow_redirects=True)
    assert b"Started 1 download." in r.data
    assert b"Test reel" in r.data and b"2.0 KB" in r.data
    row = rows()[0]
    assert row["status"] == "success" and row["filename"] == "1703420091390637.mp4" and row["filesize"] == 2048
    assert appmod.PROGRESS == {}  # cleaned up after job

    f = client.get(f"/file/{row['id']}")
    assert f.status_code == 200
    assert "attachment" in f.headers["Content-Disposition"]
    assert len(f.data) == 2048
    f.close()


def test_download_failure_recorded(client, monkeypatch):
    def boom(url, progress_hook=None):
        raise RuntimeError("Cannot parse data")
    monkeypatch.setattr(appmod, "download_reel", boom)
    r = client.post("/download", data={"url": URL}, follow_redirects=True)
    assert b"Cannot parse data" in r.data
    row = rows()[0]
    assert row["status"] == "failed" and row["error"] == "Cannot parse data" and row["filename"] is None
    assert appmod.PROGRESS == {}


def test_running_row_renders_progress_bar(client):
    item = insert_downloading()
    html = client.get("/").data
    assert f'data-id="{item}"'.encode() in html and b'class="bar' in html


def test_progress_api(client):
    item = insert_downloading()
    appmod.make_progress_hook(item)({"status": "downloading", "downloaded_bytes": 250, "total_bytes": 1000,
                                     "speed": 100.0, "eta": 7})
    data = client.get(f"/api/progress?ids={item},999,abc").get_json()
    assert list(data) == [str(item)]  # unknown/invalid ids ignored
    p = data[str(item)]
    assert p["status"] == "downloading" and p["percent"] == 25.0 and p["downloaded"] == 250 \
        and p["total"] == 1000 and p["eta"] == 7


def test_progress_hook_estimate_and_unknown_total(client):
    hook = appmod.make_progress_hook(1)
    hook({"status": "downloading", "downloaded_bytes": 50, "total_bytes_estimate": 200})
    assert appmod.PROGRESS[1]["percent"] == 25.0
    hook({"status": "downloading", "downloaded_bytes": 50})
    assert appmod.PROGRESS[1]["percent"] is None
    hook({"status": "finished"})
    assert appmod.PROGRESS[1]["phase"] == "processing" and appmod.PROGRESS[1]["percent"] == 100.0


def test_progress_api_empty(client):
    assert client.get("/api/progress").get_json() == {}


def test_duplicate_running_url_rejected(client, monkeypatch):
    insert_downloading()
    called = []
    monkeypatch.setattr(appmod, "start_job", lambda *a: called.append(a))
    r = client.post("/download", data={"url": URL}, follow_redirects=True)
    assert b"already downloading" in r.data and not called and len(rows()) == 1


def test_cannot_delete_running(client):
    item = insert_downloading()
    r = client.post(f"/delete/{item}", follow_redirects=True)
    assert b"while downloading" in r.data and len(rows()) == 1


def test_interrupted_jobs_marked_failed_on_start(client):
    insert_downloading()
    appmod.init_db()
    assert rows()[0]["status"] == "failed" and "Interrupted" in rows()[0]["error"]


def test_file_missing_record_or_disk(client, monkeypatch):
    assert b"File not found" in client.get("/file/999", follow_redirects=True).data
    monkeypatch.setattr(appmod, "download_reel", fake_download(appmod.DOWNLOAD_DIR))
    client.post("/download", data={"url": URL})
    os.remove(os.path.join(appmod.DOWNLOAD_DIR, "1703420091390637.mp4"))
    assert b"removed from disk" in client.get("/file/1", follow_redirects=True).data


def test_delete_keeps_shared_file_until_last_record(client, monkeypatch):
    monkeypatch.setattr(appmod, "download_reel", fake_download(appmod.DOWNLOAD_DIR))
    client.post("/download", data={"url": URL})
    client.post("/download", data={"url": URL})
    path = os.path.join(appmod.DOWNLOAD_DIR, "1703420091390637.mp4")

    client.post("/delete/1")
    assert len(rows()) == 1 and os.path.exists(path)
    client.post("/delete/2")
    assert rows() == [] and not os.path.exists(path)


def test_delete_nonexistent_is_safe(client):
    assert client.post("/delete/12345").status_code == 302


def test_title_html_escaped(client, monkeypatch):
    monkeypatch.setattr(appmod, "download_reel", fake_download(appmod.DOWNLOAD_DIR, "<script>alert(1)</script>"))
    r = client.post("/download", data={"url": URL}, follow_redirects=True)
    assert b"<script>alert(1)</script>" not in r.data
    assert b"&lt;script&gt;" in r.data


@pytest.mark.parametrize("raw,expected", [
    ("89K views · 1.1K reactions | Cool reel | Page", "Cool reel | Page"),
    ("1,234 views · 5 reactions | Hi", "Hi"),
    ("Plain title", "Plain title"),
    ("", "Video"),
])
def test_clean_title(raw, expected):
    assert appmod.clean_title(raw) == expected


def test_filesize_filter():
    f = appmod.filesize_filter
    assert f(None) == "-" and f(500) == "500.0 B" and f(2048) == "2.0 KB" and f(496655367) == "473.6 MB"


# ---------- Retry ----------
def failing_download(url, progress_hook=None):
    raise RuntimeError("boom")


def test_retry_failed_reuses_row(client, monkeypatch):
    monkeypatch.setattr(appmod, "download_reel", failing_download)
    client.post("/download", data={"url": URL})
    assert rows()[0]["status"] == "failed"
    html = client.get("/").data.decode()
    assert 'action="/retry/1"' in html

    monkeypatch.setattr(appmod, "download_reel", fake_download(appmod.DOWNLOAD_DIR))
    r = client.post("/retry/1", follow_redirects=True)
    assert b"Retrying 1 download." in r.data
    assert len(rows()) == 1  # same row, no duplicate history entry
    assert rows()[0]["status"] == "success" and rows()[0]["error"] is None


def test_retry_cancelled(client, monkeypatch):
    insert_downloading()
    client.post("/cancel/1")
    appmod.CANCELLED.clear()  # no worker thread here; simulate it having finished
    monkeypatch.setattr(appmod, "download_reel", fake_download(appmod.DOWNLOAD_DIR))
    client.post("/retry/1")
    assert rows()[0]["status"] == "success"


def test_retry_not_allowed_for_success_running_or_missing(client, monkeypatch):
    monkeypatch.setattr(appmod, "download_reel", fake_download(appmod.DOWNLOAD_DIR))
    client.post("/download", data={"url": URL})          # 1: success
    insert_downloading("https://www.facebook.com/reel/2")  # 2: downloading
    for i in (1, 2, 999):
        assert b"Nothing to retry" in client.post(f"/retry/{i}", follow_redirects=True).data
    assert 'action="/retry/1"' not in client.get("/").data.decode()


def test_retry_skips_url_already_downloading(client, monkeypatch):
    monkeypatch.setattr(appmod, "download_reel", failing_download)
    client.post("/download", data={"url": URL})
    insert_downloading()  # same URL running again in another row
    r = client.post("/retry/1", follow_redirects=True)
    assert b"already downloading" in r.data and rows()[0]["status"] == "failed"


def test_retry_waits_for_cancelled_worker(client):
    insert_downloading()
    client.post("/cancel/1")  # CANCELLED still holds 1: the old worker is still cleaning up
    r = client.post("/retry/1", follow_redirects=True)
    assert b"still stopping" in r.data and rows()[0]["status"] == "cancelled"


def test_retry_all_failed(client, monkeypatch):
    monkeypatch.setattr(appmod, "download_reel", failing_download)
    for u in ("https://www.facebook.com/reel/1", "https://www.facebook.com/reel/2", "https://www.facebook.com/reel/1"):
        client.post("/download", data={"url": u})
    html = client.get("/").data.decode()
    assert 'action="/retry-failed"' in html and "Retry all failed (3)" in html

    monkeypatch.setattr(appmod, "download_reel", fake_download(appmod.DOWNLOAD_DIR))
    r = client.post("/retry-failed", follow_redirects=True)
    # duplicate URL retried only once (the newest row)
    assert b"Retrying 2 downloads." in r.data
    assert [x["status"] for x in rows()] == ["failed", "success", "success"]


def test_retry_all_none(client):
    r = client.post("/retry-failed", follow_redirects=True)
    assert b"Nothing to retry" in r.data
    assert 'action="/retry-failed"' not in client.get("/").data.decode()


# ---------- History search / filter / paging ----------
def seed_history(n_success=3, n_failed=2, n_running=1, n_cancelled=1):
    with sqlite3.connect(appmod.DB_PATH) as db:
        i = 0
        for status, n in (("success", n_success), ("failed", n_failed),
                          ("downloading", n_running), ("cancelled", n_cancelled)):
            for _ in range(n):
                i += 1
                db.execute("INSERT INTO downloads (url, title, status, created_at) VALUES (?, ?, ?, '2026-01-01')",
                           (f"https://www.facebook.com/reel/{1000 + i}", f"{status} clip {i}", status))


def history_ids(html):
    import re
    return [int(x) for x in re.findall(r"<tr[^>]*>\s*<td>(\d+)</td>", html)]


@pytest.mark.parametrize("query,expected", [
    ("", [7, 6, 5, 4, 3, 2, 1]),
    ("?status=success", [3, 2, 1]),
    ("?status=failed", [7, 5, 4]),          # failed includes cancelled
    ("?status=downloading", [6]),
    ("?q=clip+2", [2]),
    ("?q=reel/1005", [5]),                   # matches URL
    ("?q=FAILED", [5, 4]),                   # case-insensitive title match
    ("?q=clip&status=success", [3, 2, 1]),
    ("?status=bogus", [7, 6, 5, 4, 3, 2, 1]),  # unknown status ignored
])
def test_history_filters(client, query, expected):
    seed_history()
    assert history_ids(client.get("/" + query).data.decode()) == expected


def test_history_like_wildcards_escaped(client):
    seed_history()
    assert history_ids(client.get("/?q=%25").data.decode()) == []
    assert history_ids(client.get("/?q=_").data.decode()) == []


def test_history_paging(client, monkeypatch):
    monkeypatch.setattr(appmod, "HISTORY_PAGE", 3)
    seed_history()  # 7 rows -> 3 pages
    html = client.get("/").data.decode()
    assert history_ids(html) == [7, 6, 5] and "Page 1 of 3" in html and 'href="/?page=2"' in html
    html = client.get("/?page=3").data.decode()
    assert history_ids(html) == [1] and 'href="/?page=2"' in html
    assert history_ids(client.get("/?page=99").data.decode()) == [1]   # clamped to last page
    assert history_ids(client.get("/?page=abc").data.decode()) == [7, 6, 5]
    html = client.get("/?status=success&page=2").data.decode()
    assert history_ids(html) == [3, 2, 1] and "Page 1 of" not in html  # fits one page: clamped, no pager


def test_history_pager_keeps_filters(client, monkeypatch):
    monkeypatch.setattr(appmod, "HISTORY_PAGE", 1)
    seed_history()
    html = client.get("/?q=clip&status=failed").data.decode()
    assert 'href="/?q=clip&amp;status=failed&amp;page=2"' in html
    assert 'value="clip"' in html and '<option value="failed" selected' in html


def test_history_no_matches(client):
    seed_history()
    html = client.get("/?q=nothing-matches").data.decode()
    assert "No downloads match" in html and history_ids(html) == []


def test_history_search_escaped(client):
    seed_history()
    html = client.get('/?q="><script>x</script>').data.decode()
    assert "<script>x</script>" not in html


def test_row_actions_return_to_filtered_view(client, monkeypatch):
    seed_history()
    monkeypatch.setattr(appmod, "download_reel", failing_download)
    html = client.get("/?q=clip&status=failed&page=1").data.decode()
    assert '<input type="hidden" name="back_q" value="clip">' in html
    r = client.post("/retry/4", data={"back_q": "clip", "back_status": "failed", "back_page": "2"})
    assert r.headers["Location"].endswith("/?q=clip&status=failed&page=2")
    r = client.post("/delete/4", data={"back_status": "success"})
    assert r.headers["Location"].endswith("/?status=success")
    r = client.post("/cancel/6", data={"back_status": "evil"})
    assert r.headers["Location"].endswith("/")


def test_counts_cover_all_rows_not_just_page(client, monkeypatch):
    monkeypatch.setattr(appmod, "HISTORY_PAGE", 1)
    seed_history(n_running=2, n_failed=2, n_cancelled=1)
    html = client.get("/?status=success").data.decode()
    assert "Retry all failed (3)" in html and "Cancel all (2)" in html


# ---------- JSON API (used by the MCP server) ----------
def test_api_list_downloads(client, monkeypatch):
    monkeypatch.setattr(appmod, "HISTORY_PAGE", 3)
    seed_history()
    d = client.get("/api/downloads").get_json()
    assert d["total"] == 7 and d["page"] == 1 and d["pages"] == 3 and [x["id"] for x in d["items"]] == [7, 6, 5]
    d = client.get("/api/downloads?status=failed&q=clip&page=2").get_json()
    assert d["total"] == 3 and d["page"] == 1 and [x["id"] for x in d["items"]] == [7, 5, 4]  # page clamped
    item = client.get("/api/downloads?status=success").get_json()["items"][0]
    assert set(item) >= {"id", "url", "title", "status", "error", "filesize", "created_at", "video_id",
                         "file_path", "play_url", "file_url"}


def test_api_get_download(client, monkeypatch):
    monkeypatch.setattr(appmod, "download_reel", fake_download(appmod.DOWNLOAD_DIR))
    client.post("/download", data={"url": URL})
    d = client.get("/api/downloads/1").get_json()
    assert d["status"] == "success" and d["title"] == "Test reel" and d["filesize"] == 2048
    assert d["file_path"] == os.path.join(appmod.DOWNLOAD_DIR, "1703420091390637.mp4")
    assert d["play_url"].endswith("/play/1") and d["file_url"].endswith("/file/1")
    r = client.get("/api/downloads/999")
    assert r.status_code == 404 and "error" in r.get_json()


def test_api_get_download_includes_progress(client):
    insert_downloading()
    appmod.set_progress(1, phase="downloading", percent=42.0)
    d = client.get("/api/downloads/1").get_json()
    assert d["status"] == "downloading" and d["progress"]["percent"] == 42.0
    assert d["file_path"] is None and d["play_url"] is None


def test_api_start_downloads(client, monkeypatch):
    monkeypatch.setattr(appmod, "download_reel", fake_download(appmod.DOWNLOAD_DIR))
    insert_downloading("https://www.facebook.com/reel/9")
    r = client.post("/api/downloads", json={"urls": [URL, "https://www.facebook.com/reel/9", "nope", URL]})
    d = r.get_json()
    assert r.status_code == 200
    assert [j["url"] for j in d["started"]] == [URL] and d["busy"] == ["https://www.facebook.com/reel/9"]
    assert d["invalid"] == ["nope"]
    assert rows()[-1]["status"] == "success"


@pytest.mark.parametrize("body,status", [
    ({"urls": []}, 400), ({"urls": "x"}, 400), ({}, 400), ({"urls": [1, 2]}, 400),
    ({"urls": [f"https://www.facebook.com/reel/{i}" for i in range(501)]}, 400),
])
def test_api_start_downloads_bad_input(client, body, status):
    r = client.post("/api/downloads", json=body)
    assert r.status_code == status and "error" in r.get_json()


def test_api_requires_json_body(client):
    # Plain HTML form posts are refused, so other websites can't trigger downloads via the browser
    r = client.post("/api/downloads", data={"urls": URL})
    assert r.status_code == 415 and rows() == []


def test_api_retry_and_cancel(client, monkeypatch):
    monkeypatch.setattr(appmod, "download_reel", failing_download)
    client.post("/download", data={"url": URL})
    monkeypatch.setattr(appmod, "download_reel", fake_download(appmod.DOWNLOAD_DIR))
    d = client.post("/api/downloads/1/retry", json={}).get_json()
    assert d == {"started": 1, "busy": 0, "stopping": 0} and rows()[0]["status"] == "success"
    assert client.post("/api/downloads/1/retry", json={}).get_json()["started"] == 0

    insert_downloading("https://www.facebook.com/reel/5")
    assert client.post("/api/downloads/2/cancel", json={}).get_json() == {"cancelled": True}
    assert client.post("/api/downloads/2/cancel", json={}).get_json() == {"cancelled": False}
    assert rows()[1]["status"] == "cancelled"


def test_api_stats(client):
    seed_history()
    d = client.get("/api/stats").get_json()
    assert d["counts"] == {"success": 3, "failed": 2, "downloading": 1, "cancelled": 1, "total": 7}
    assert {"max_parallel", "quality", "used_bytes", "free_bytes", "download_dir", "ytdlp"} <= set(d)


# ---------- New menu pages: Dashboard, Queue, AI / MCP, User Manual ----------
def test_nav_has_all_menu_items(client):
    html = client.get("/").data.decode()
    for href in ('href="/dashboard"', 'href="/"', 'href="/queue"', 'href="/videos"', 'href="/ai"',
                 'href="/settings"', 'href="/manual"'):
        assert href in html, href


@pytest.mark.parametrize("path,active", [("/dashboard", "Dashboard"), ("/queue", "Queue"),
                                         ("/ai", "AI / MCP"), ("/manual", "User Manual")])
def test_menu_pages_render_and_highlight(client, path, active):
    r = client.get(path)
    assert r.status_code == 200
    import re
    assert re.search(r'class="active">[^<]*' + re.escape(active), r.data.decode())


def test_dashboard_stats(client, monkeypatch):
    seed_history()
    html = client.get("/dashboard").data.decode()
    import re
    tiles = dict(re.findall(r'<div class="stat-label">([^<]+)</div>\s*<div class="stat-value">([^<]+)</div>', html))
    assert tiles["Videos"] == "3" and tiles["Failed / cancelled"] == "3" and tiles["Active"] == "1"
    assert tiles["Total downloads"] == "7"
    assert 'action="/retry/7"' in html  # recent failures can be retried from the dashboard
    assert '<input type="hidden" name="next" value="dashboard">' in html


def test_dashboard_empty(client):
    html = client.get("/dashboard").data.decode()
    assert "No downloads yet" in html


def test_queue_shows_active_in_order_and_recent(client):
    seed_history(n_running=0)
    a = insert_downloading("https://www.facebook.com/reel/a")
    b = insert_downloading("https://www.facebook.com/reel/b")
    appmod.set_progress(a, phase="downloading", percent=10.0)
    html = client.get("/queue").data.decode()
    assert html.index("/reel/a") < html.index("/reel/b")           # queue order (oldest first)
    assert f'data-id="{a}"' in html and f'action="/cancel/{a}"' in html
    assert "Recently finished" in html and "success clip 3" in html
    assert 'class="count">2<' in client.get("/").data.decode().split('href="/queue"')[1][:200]  # nav badge


def test_queue_empty(client):
    assert "Nothing is downloading" in client.get("/queue").data.decode()


def test_actions_return_to_queue_or_dashboard(client):
    insert_downloading()
    r = client.post("/cancel/1", data={"next": "queue"})
    assert r.headers["Location"].endswith("/queue")
    r = client.post("/retry/1", data={"next": "dashboard"})
    assert r.headers["Location"].endswith("/dashboard")
    r = client.post("/cancel-all", data={"next": "https://evil.example"})
    assert r.headers["Location"].endswith("/")


def test_ai_page_has_setup_and_all_tools(client):
    import asyncio, json, re, sys
    import mcp_server
    html = client.get("/ai").data.decode()
    server_path = os.path.join(os.path.dirname(appmod.__file__), "mcp_server.py")
    assert "claude mcp add reel" in html and json.dumps(server_path)[1:-1].replace("\\\\", "\\") in html.replace("\\\\", "\\")
    tools = [t.name for t in asyncio.run(mcp_server.server.list_tools())]
    for name in tools:  # page documents every tool the server really has
        assert f"<code>{name}" in html, name
    assert len(re.findall(r"<code>(\w+)\(", html)) == len(tools)


def test_manual_sections(client):
    html = client.get("/manual").data.decode()
    import re
    ids = re.findall(r'<section id="([\w-]+)"', html)
    assert len(ids) >= 8 and len(set(ids)) == len(ids)
    for i in ids:  # table of contents links to every section
        assert f'href="#{i}"' in html
