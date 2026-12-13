"""MCP server tests: tool calls are routed into the Flask test client instead of real HTTP."""
import asyncio
import io
import json
import os
import sys
import urllib.error

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app as appmod  # noqa: E402
import mcp_server  # noqa: E402
from mcp.server.mcpserver.exceptions import ToolError  # noqa: E402
from test_app import URL, client, fake_download, failing_download, rows, seed_history  # noqa: E402,F401


@pytest.fixture
def mcp(client, monkeypatch):
    """Route mcp_server's HTTP requests to the Flask test client."""
    def fake_urlopen(req, timeout=None):
        path = req.full_url[len(mcp_server.BASE_URL):]
        r = appmod.app.test_client().open(path, method=req.get_method(), data=req.data, headers=dict(req.header_items()))
        if r.status_code >= 400:
            raise urllib.error.HTTPError(req.full_url, r.status_code, r.status, {}, io.BytesIO(r.data))
        return io.BytesIO(r.data)
    monkeypatch.setattr(mcp_server.urllib.request, "urlopen", fake_urlopen)

    def call(name, **args):
        result = asyncio.run(mcp_server.server.call_tool(name, args))
        assert not result.is_error, result
        return json.loads(result.content[0].text)
    return call


def test_tools_listed_with_annotations():
    tools = {t.name: t for t in asyncio.run(mcp_server.server.list_tools())}
    assert set(tools) == {"list_downloads", "get_download", "get_stats", "download_reels",
                          "retry_download", "cancel_download"}
    for name in ("list_downloads", "get_download", "get_stats"):
        assert tools[name].annotations.read_only_hint is True
    assert tools["cancel_download"].annotations.destructive_hint is True
    assert "urls" in tools["download_reels"].input_schema["properties"]


def test_list_and_get(mcp):
    seed_history()
    d = mcp("list_downloads", status="failed")
    assert d["total"] == 3 and [x["id"] for x in d["items"]] == [7, 5, 4]
    assert mcp("list_downloads", query="clip 2")["items"][0]["id"] == 2
    assert mcp("get_download", download_id=3)["status"] == "success"
    assert mcp("get_stats")["counts"]["total"] == 7


def test_download_retry_cancel(mcp, monkeypatch):
    monkeypatch.setattr(appmod, "download_reel", failing_download)
    d = mcp("download_reels", urls=[URL, "not-a-url"])
    assert d["started"][0]["id"] == 1 and d["invalid"] == ["not-a-url"]
    assert rows()[0]["status"] == "failed"
    monkeypatch.setattr(appmod, "download_reel", fake_download(appmod.DOWNLOAD_DIR))
    assert mcp("retry_download", download_id=1)["started"] == 1
    item = mcp("get_download", download_id=1)
    assert item["status"] == "success" and item["file_path"].endswith(".mp4")
    assert mcp("cancel_download", download_id=1) == {"cancelled": False}


def test_api_error_message_reaches_ai(mcp):
    with pytest.raises(ToolError, match="No download with id 42"):
        asyncio.run(mcp_server.server.call_tool("get_download", {"download_id": 42}))


def test_app_not_running(monkeypatch):
    monkeypatch.setattr(mcp_server, "BASE_URL", "http://127.0.0.1:1")
    with pytest.raises(ToolError, match="not reachable.*python app.py"):
        asyncio.run(mcp_server.server.call_tool("get_stats", {}))
