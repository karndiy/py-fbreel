# Facebook Reel Downloader

**English** | [ภาษาไทย](README.th.md)

A self-hosted web app for saving Facebook reels and YouTube videos to your own computer. Paste links (or upload a
list), watch progress live, then play the videos in the built-in player. Built with Flask, SQLite and yt-dlp, with
a 3-language UI (English / ไทย / 中文) and an MCP server so AI assistants like Claude can use it too.

> Only download videos you have the right to use. Private reels and reels that need a login can't be downloaded.

## Features

- **Download**: paste Facebook or YouTube links, one or up to 50 at once; 2 run in parallel and the rest wait in a queue (1–5, set in Settings)
- **Find reels from a Page**: paste a Facebook Page link, review the reels found on its Reels tab, pick which ones (or select all), then download
- **Find videos from a Channel/Playlist**: paste a YouTube channel or playlist link, review every video in it, pick which ones (or select all), then download
- **Upload list**: drop a `list_for_download.json` with up to 500 links on the Download page
- **Queue**: live progress (percent, size, speed, time left), cancel one or all; partial files are cleaned up
- **Retry** failed or cancelled downloads, one at a time or all at once
- **History**: search by title, link or video ID, filter by status, 25 rows per page
- **Dashboard**: totals, disk use, recent videos and recent problems at a glance
- **Videos library** with thumbnails, search, date filter and sort
- **Player** with playlist, prev/next, speed, loop, auto-play next, Default/Cinema view and keyboard shortcuts (Space, ←/→, F)
- **Languages**: English, ไทย (Thai), 中文 (Chinese); the first visit follows the browser's language
- **Themes**: Light, Warm and Dark
- **AI / MCP**: let Claude Code, Claude Desktop or any MCP client search and manage your downloads
- **User Manual** built into the app, in all three languages
- **Docker** image with ffmpeg included

## Quick start (Windows)

1. Install [Python 3.10+](https://www.python.org/downloads/) and tick **Add python.exe to PATH**.
2. Download the project and start it:

```powershell
git clone https://github.com/karndiy/py-fbreel.git
cd py-fbreel
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
python app.py
```

3. Open http://127.0.0.1:5000 and paste a link such as `https://www.facebook.com/reel/1703420091390637`.

On macOS / Linux, use `source .venv/bin/activate` instead of the `Activate.ps1` line.

Optional: install [ffmpeg](https://ffmpeg.org/download.html) and add it to PATH for the best quality
(the best video and audio streams are merged). Without it, Facebook's ready-made MP4 is used.

## Run with Docker

```bash
docker compose up -d --build
```

Open http://localhost:5000. Videos and the database are kept in the `reel-data` volume (`/data` in the
container), so they survive rebuilds. The image already includes ffmpeg.

| Env var        | Default     | Meaning                                              |
|----------------|-------------|------------------------------------------------------|
| `SECRET_KEY`   | `change-me` | Flask session key: set a long random string          |
| `MAX_PARALLEL` | `2`         | Initial parallel downloads (1–5; also in Settings)   |
| `DATA_DIR`     | `/data`     | Where `reel.db` and `downloads/` are stored          |
| `GOOGLE_SERVICE_ACCOUNT_FILE` | `<DATA_DIR>/service_account.json` | Service-account key for [Google Drive storage](#google-drive-storage-optional) |

Facebook changes often. When downloads start failing, rebuild to get the newest yt-dlp:
`docker compose build --no-cache && docker compose up -d`.

Using a bind mount (e.g. `./data:/data`) on Linux instead of the volume? The container runs as uid 1000, so run
`sudo chown -R 1000:1000 ./data` first.

The app runs under gunicorn with **one worker** (+16 threads) on purpose: download progress and the job queue
are kept in memory.

## Upload a list (`list_for_download.json`)

On the Download page, drop a JSON file on **Upload list** (or click to choose). You see a preview of the links,
then click **Start**. Any of these shapes works (max 500 links, 2 MB):

```json
{"urls": ["https://www.facebook.com/reel/1703420091390637", "https://fb.watch/abc/", "https://www.youtube.com/watch?v=abc123"]}
```
```json
["https://www.facebook.com/reel/1703420091390637", "https://fb.watch/abc/"]
```
```json
[{"url": "https://www.facebook.com/reel/1703420091390637", "note": "extra fields are ignored"}]
```

Duplicates are removed; links that aren't Facebook or YouTube are skipped and reported. A sample is in
[`list_for_download.json`](list_for_download.json) and can also be downloaded from the page.

## Find reels from a Page

On the Download page, paste a Facebook Page link (e.g. `https://www.facebook.com/yourpage`) into **Find reels
from a Page** and submit. The app reads that page's Reels tab and lists every reel it finds, each with a
checkbox (all checked by default — uncheck any you don't want, or use **Select all**), then click **Download**
to queue the ones you picked.

Facebook has no public API for listing a page's reels, so this reads the tab's public HTML directly, without
logging in. That means two limits: only the newest batch the page renders up front (roughly 10–20 reels) is
found — older ones need scrolling, which isn't done — and some pages answer with a login wall or an error
instead of reels, in which case you'll see a message explaining why and can add reels individually instead.

## Find videos from a Channel/Playlist

On the Download page, paste a YouTube channel or playlist link (e.g. `https://www.youtube.com/@yourchannel`)
into **Find videos from a YouTube Channel/Playlist** and submit. Every video in it (up to 500) is listed with a
checkbox (all checked by default — uncheck any you don't want, or use **Select all**), then click **Download**
to queue the ones you picked.

Unlike Facebook, YouTube's channel and playlist listings are supported natively by yt-dlp, so this is reliable
rather than a scrape — if a channel or playlist is private, doesn't exist, or can't be read for some other
reason, you'll see yt-dlp's own error message explaining why.

## Use it from AI (MCP server)

`mcp_server.py` is a [Model Context Protocol](https://modelcontextprotocol.io) server, so AI assistants can
search your downloads and start new ones. It talks to the running web app, so start `python app.py`
(or Docker) first.

The **🤖 AI / MCP** page in the app shows both setups below with your real paths filled in, ready to copy.
In the examples, replace `C:\path\to\py-fbreel` with your project folder.

Claude Code:

```powershell
claude mcp add reel -- C:\path\to\py-fbreel\.venv\Scripts\python.exe C:\path\to\py-fbreel\mcp_server.py
```

Claude Desktop (`claude_desktop_config.json`):

```json
{
  "mcpServers": {
    "reel": {
      "command": "C:\\path\\to\\py-fbreel\\.venv\\Scripts\\python.exe",
      "args": ["C:\\path\\to\\py-fbreel\\mcp_server.py"]
    }
  }
}
```

Set the `REEL_URL` env var if the app isn't at `http://127.0.0.1:5000` (for example on a Docker host).

| Tool | What it does |
|---|---|
| `list_downloads(query, status, page)` | Search history (title / link / ID), filter by status, 25 per page |
| `get_download(download_id)` | One item: status, error, size, local `file_path`, live progress |
| `get_stats()` | Totals per status, disk usage, settings |
| `download_reels(urls)` | Start downloads (they run in the background) |
| `retry_download(download_id)` | Retry a failed or cancelled item |
| `cancel_download(download_id)` | Stop a running or queued item |

The same data is available as a JSON API: `GET /api/downloads`, `GET /api/downloads/<id>`, `GET /api/stats`,
`POST /api/downloads` (`{"urls": [...]}`), `POST /api/downloads/<id>/retry`, `POST /api/downloads/<id>/cancel`.
POST requests must be JSON, so other websites can't trigger them through your browser.

## Settings

The **⚙️ Settings** page changes these without a restart:

- **Parallel downloads** (1–5)
- **Video quality** (Best / up to 1080p / 720p / 480p)

It also shows storage used, free disk space, the yt-dlp version and whether ffmpeg is installed, and has
maintenance actions: clear failed history entries and retry missing thumbnails. Settings are stored in SQLite.

## Google Drive storage (optional)

In **⚙️ Settings → Google Drive storage**, turn this on to store new downloads in a Google Drive folder
instead of this computer's disk. Each video still downloads locally first, then is uploaded and removed
from local disk; only the thumbnail stays local, so the Videos library and player keep working as before
(the player streams the video back from Drive on demand).

Setup:

1. In [Google Cloud Console](https://console.cloud.google.com/), create a project, enable the **Google Drive
   API**, then create a **service account** and download its JSON key.
2. Save that key as `service_account.json` in the app's data folder (next to `reel.db`; `/data` in Docker),
   or point `GOOGLE_SERVICE_ACCOUNT_FILE` at it.
3. Create a **Shared Drive** in Google Drive (or use an existing one) and share it (or a folder in it) with
   the service account's email address (shown in Settings once the key is found), with **Editor** access.
   This step matters: a service account has no storage quota of its own on a personal *My Drive*, so uploads
   to a regular "shared with me" folder fail — the folder has to live on a Shared Drive.
4. In Settings, paste the folder's link (or just its ID) and save.

Videos downloaded before this was turned on stay local; use **Upload pending videos to Drive** in Settings
to move them over. If an upload fails (wrong folder, no quota, network), the video stays on local disk and
nothing is lost — retry from the same button.

## Troubleshooting

- **A download fails:** Facebook changes often. Run `pip install -U yt-dlp`, restart the app and click **↻ Retry**.
- **Low quality or no sound:** install ffmpeg and make sure it is on PATH.
- **The AI says the app is "not reachable":** start `python app.py` and keep it running, or set `REEL_URL`.
- Progress is kept in memory, so a download that was running when the server stopped is marked
  *failed (Interrupted)*. Retry it.

## Translations

UI text is written in English and wrapped in `_()` (or `_n()` for plurals) in the templates and `app.py`.
`translations/th.json` and `translations/zh.json` map each English string to Thai and Chinese.
The User Manual is a full page per language: `templates/manual/en.html`, `th.html`, `zh.html`.
`tests/test_i18n.py` fails if a string has no translation or a translation's `{placeholders}` differ,
so after changing UI text, run the tests and add the missing entries.

## Tests

```powershell
pip install pytest
python -m pytest -q tests
```

## Project structure

```
app.py              Flask routes + SQLite + yt-dlp + JSON API
mcp_server.py       MCP server for AI assistants (talks to the JSON API)
i18n.py             translation helpers: _("text"), _n(singular, plural, n)
translations/       th.json, zh.json (English text -> Thai / Chinese)
templates/          pages: dashboard, index (download + history), queue, videos, play, ai (MCP setup),
                    settings, manual (User Manual per language); base.html = menu + live progress
tests/              pytest suite
Dockerfile, docker-compose.yml
downloads/          saved videos (created automatically, not in git)
reel.db             SQLite database (created automatically, not in git)
```
