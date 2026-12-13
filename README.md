# Facebook Reel Downloader (MVP)

Flask + SQLite + yt-dlp. Paste Facebook reel URLs, the server downloads the MP4s into `downloads/`, records them in `reel.db`, and lets you play or save them from the browser.

## Features

- Single or **bulk download** (paste up to 50 URLs; 2 run in parallel, the rest queue — set `MAX_PARALLEL` to change)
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

## Settings

The **⚙️ Settings** page (sidebar) lets you change, without a restart:
- **Parallel downloads** (1–5)
- **Video quality** (Best / ≤1080p / ≤720p / ≤480p)

and shows storage used, free disk space, yt-dlp version and whether ffmpeg is installed. It also has
maintenance actions: clear failed history entries, retry missing thumbnails. Settings are stored in SQLite.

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
app.py              Flask routes + SQLite + yt-dlp
templates/index.html  UI (form + history)
downloads/          saved videos (created automatically)
reel.db             SQLite database (created automatically)
```
