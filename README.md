# Facebook Reel Downloader (MVP)

Flask + SQLite + yt-dlp. Paste Facebook reel URLs, the server downloads the MP4s into `downloads/`, records them in `reel.db`, and lets you play or save them from the browser.

## Features

- Single or **bulk download** (paste up to 50 URLs; 2 run in parallel, the rest queue — set `MAX_PARALLEL` to change)
- **Upload list**: drop a `list_for_download.json` (up to 500 URLs) on the Download page — see below
- **Cancel** running/queued downloads (partial files are cleaned up)
- **Retry** failed or cancelled downloads, one at a time or all at once (reuses the same history row)
- **History search & filter**: search by title, URL or ID, filter by status, 25 rows per page
- **Languages**: English, ไทย (Thai), 中文 (Chinese), chosen in the menu; first visit follows the browser language
- **Menu**: Dashboard (totals, disk use, recent videos and problems), Download, Queue (live progress of
  running/queued jobs), Videos, AI / MCP (copy-ready setup for Claude), Settings, and a built-in **User Manual**
- **Live progress bar** (percent, size, speed, time left)
- **Videos library** with thumbnails, search (title / URL / ID), date filter and sort
- **Player** with prev/next, playlist, speed, loop, auto-play next, keyboard shortcuts (Space, ←/→, F)
- Sidebar navigation, **Light / Warm / Dark** themes
- SQLite history; save `.mp4` or delete from the UI

## Setup (Windows)

1. Install Python 3.10+ from https://www.python.org/downloads/ (tick **Add python.exe to PATH**).
2. In `C:\proj\reel`:

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
python app.py
```

3. Open http://127.0.0.1:5000 and paste e.g. `https://www.facebook.com/reel/1703420091390637`.

## Upload a list (`list_for_download.json`)

On the Download page, drop a JSON file on **Upload list** (or click to choose). You get a preview of the URLs,
then click **Start**. Any of these shapes works (max 500 URLs, 2 MB):

```json
{"urls": ["https://www.facebook.com/reel/1703420091390637", "https://fb.watch/abc/"]}
```
```json
["https://www.facebook.com/reel/1703420091390637", "https://fb.watch/abc/"]
```
```json
[{"url": "https://www.facebook.com/reel/1703420091390637", "note": "extra fields are ignored"}]
```

Duplicates are removed, non-Facebook URLs are skipped and reported. A sample is in
[`list_for_download.json`](list_for_download.json) and downloadable from the page.

## Run with Docker

```bash
docker compose up -d --build
```

Open http://localhost:5000. Videos and the database are kept in the `reel-data` volume (`/data` in the container),
so they survive rebuilds. The image includes **ffmpeg**, so the best video + audio streams are merged.

| Env var        | Default      | Meaning                                         |
|----------------|--------------|-------------------------------------------------|
| `SECRET_KEY`   | `change-me`  | Flask session key — set a long random string    |
| `MAX_PARALLEL` | `2`          | Initial parallel downloads (1–5; also in Settings) |
| `DATA_DIR`     | `/data`      | Where `reel.db` and `downloads/` are stored     |

Facebook changes often; when downloads start failing, rebuild to get the newest yt-dlp:
`docker compose build --no-cache && docker compose up -d`.

Using a bind mount instead of the volume (e.g. `./data:/data`) on Linux? The container runs as uid 1000,
so run `sudo chown -R 1000:1000 ./data` first.

The app runs under gunicorn with **one worker** (+16 threads) on purpose: download progress and the job
queue are kept in memory.

## Use it from AI (MCP server)

`mcp_server.py` is a [Model Context Protocol](https://modelcontextprotocol.io) server, so AI assistants
(Claude Code, Claude Desktop, ...) can search your downloads and start new ones. It talks to the running
web app, so start `python app.py` (or Docker) first.

Register it with Claude Code:

```powershell
claude mcp add reel -- C:\proj\reel\.venv\Scripts\python.exe C:\proj\reel\mcp_server.py
```

Or in Claude Desktop's `claude_desktop_config.json`:

```json
{
  "mcpServers": {
    "reel": {
      "command": "C:\\proj\\reel\\.venv\\Scripts\\python.exe",
      "args": ["C:\\proj\\reel\\mcp_server.py"]
    }
  }
}
```

Set the `REEL_URL` env var if the app isn't at `http://127.0.0.1:5000` (for example a Docker host).

| Tool | What it does |
|---|---|
| `list_downloads(query, status, page)` | Search history (title / URL / ID), filter by status, 25 per page |
| `get_download(download_id)` | One item: status, error, size, local `file_path`, live progress |
| `get_stats()` | Totals per status, disk usage, settings |
| `download_reels(urls)` | Start downloads (runs in background) |
| `retry_download(download_id)` | Retry a failed / cancelled item |
| `cancel_download(download_id)` | Stop a running / queued item |

The same data is available as a JSON API: `GET /api/downloads`, `GET /api/downloads/<id>`, `GET /api/stats`,
`POST /api/downloads` (`{"urls": [...]}`), `POST /api/downloads/<id>/retry`, `POST /api/downloads/<id>/cancel`.
POSTs must be JSON, so other websites can't trigger them through your browser.

## Settings

The **⚙️ Settings** page (sidebar) lets you change, without a restart:
- **Parallel downloads** (1–5)
- **Video quality** (Best / ≤1080p / ≤720p / ≤480p)

and shows storage used, free disk space, yt-dlp version and whether ffmpeg is installed. It also has
maintenance actions: clear failed history entries, retry missing thumbnails. Settings are stored in SQLite.

## Translations

UI text is written in English and wrapped in `_()` (or `_n()` for plurals) in templates and `app.py`;
`translations/th.json` and `translations/zh.json` map each English string to Thai and Chinese.
The User Manual is a full page per language: `templates/manual/en.html`, `th.html`, `zh.html`.
`tests/test_i18n.py` fails if a wrapped string has no translation, or if a translation's `{placeholders}`
differ, so after changing UI text run the tests and add the missing entries.

## Tests

```powershell
pip install pytest
python -m pytest -q tests
```

## Notes

- **ffmpeg (optional):** if `ffmpeg` is on PATH, the best video + audio streams are merged (higher quality). Without it, the best single MP4 file (with audio) is used.
- **Download fails?** Facebook changes often. Run `pip install -U yt-dlp` first. Private reels or reels that need a login won't download.
- Downloads run in a background thread; the page polls `/api/progress` and shows a live progress bar (percent, size, speed, time left). Progress lives in memory, so a job running when the server restarts is marked "failed (Interrupted)".
- Only download videos you have the right to use.

## Structure

```
app.py              Flask routes + SQLite + yt-dlp + JSON API
mcp_server.py       MCP server for AI assistants (talks to the JSON API)
i18n.py             translation helpers: _("text"), _n(singular, plural, n)
translations/       th.json, zh.json (English text -> Thai / Chinese)
templates/           UI pages: dashboard, index (download + history), queue, videos, play,
                    ai (MCP setup), settings, manual (user manual); base.html = menu + live progress
downloads/          saved videos (created automatically)
reel.db             SQLite database (created automatically)
```
