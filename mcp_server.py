"""MCP server for the Reel Downloader, so AI assistants (Claude Desktop, Claude Code, ...) can use it.

It is a thin client over the running web app's JSON API (/api/...), so start the app first:
    python app.py                      # or: docker compose up
Then register this server with your AI client (stdio transport):
    claude mcp add reel -- C:/proj/reel/.venv/Scripts/python.exe C:/proj/reel/mcp_server.py
Set REEL_URL if the app is not at http://127.0.0.1:5000.
"""
import json
import os
import urllib.error
import urllib.parse
import urllib.request

from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations

BASE_URL = os.environ.get("REEL_URL", "http://127.0.0.1:5000").rstrip("/")
TIMEOUT = 30

server = MCPServer(
    name="reel-downloader",
    title="Facebook Reel Downloader",
    instructions=(
        "Tools for a local Facebook Reel downloader. Use list_downloads / get_download to look up what "
        "has been downloaded (each finished item has a local file_path), download_reels to fetch new reels "
        "(they run in the background: check progress with get_download), and retry_download or "
        "cancel_download to manage jobs. get_stats gives totals and disk usage."
    ),
)


class ReelAppError(ToolError):
    """A failure the AI should see verbatim (ToolError text reaches the client; other exceptions don't)."""


def api(method: str, path: str, body: dict | None = None):
    """Call the web app's JSON API. Raises ReelAppError with a readable message on failure."""
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(BASE_URL + path, data=data, method=method,
                                 headers={"Content-Type": "application/json"} if data is not None else {})
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as res:
            return json.loads(res.read())
    except urllib.error.HTTPError as exc:
        try:
            message = json.loads(exc.read()).get("error") or exc.reason
        except ValueError:
            message = exc.reason
        raise ReelAppError(f"{message} (HTTP {exc.code})") from None
    except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
        raise ReelAppError(f"The Reel Downloader app is not reachable at {BASE_URL} ({exc}). "
                           "Start it with `python app.py` (or set REEL_URL).") from None


READ_ONLY = ToolAnnotations(readOnlyHint=True, openWorldHint=False)


@server.tool(annotations=READ_ONLY)
def list_downloads(query: str = "", status: str = "all", page: int = 1) -> dict:
    """List downloads, newest first, 25 per page.

    Args:
        query: text to search in title, URL or video ID (empty = everything).
        status: all | success | downloading | failed (failed includes cancelled).
        page: page number, starting at 1.
    """
    params = {k: v for k, v in {"q": query.strip(), "status": status, "page": page}.items() if v}
    return api("GET", "/api/downloads?" + urllib.parse.urlencode(params))


@server.tool(annotations=READ_ONLY)
def get_download(download_id: int) -> dict:
    """Details of one download: title, URL, status, error, size, local file_path, and live progress if running."""
    return api("GET", f"/api/downloads/{int(download_id)}")


@server.tool(annotations=READ_ONLY)
def get_stats() -> dict:
    """Totals per status, disk usage, download folder and current settings (quality, parallel jobs)."""
    return api("GET", "/api/stats")


@server.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False,
                                         openWorldHint=True))
def download_reels(urls: list[str]) -> dict:
    """Start downloading Facebook or YouTube videos (facebook.com, fb.watch, youtube.com or youtu.be URLs, up to 500).

    Downloads run in the background. Returns the new download ids plus URLs skipped because they are
    already downloading ("busy") or are not Facebook URLs ("invalid"). Poll get_download for progress.
    """
    return api("POST", "/api/downloads", {"urls": urls})


@server.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=True))
def retry_download(download_id: int) -> dict:
    """Retry a failed or cancelled download in place. started=0 means there was nothing to retry."""
    return api("POST", f"/api/downloads/{int(download_id)}/retry", {})


@server.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True, openWorldHint=False))
def cancel_download(download_id: int) -> dict:
    """Stop a running or queued download (its partial files are deleted). cancelled=false if it wasn't running."""
    return api("POST", f"/api/downloads/{int(download_id)}/cancel", {})


if __name__ == "__main__":
    server.run("stdio")
