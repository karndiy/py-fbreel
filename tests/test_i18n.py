"""Translations: every UI string has Thai + Chinese text, and the language switcher works."""
import glob
import json
import os
import re
import string
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import app as appmod  # noqa: E402
from test_app import client, seed_history  # noqa: E402,F401

STR = r"""(?:'((?:[^'\\]|\\.)*)'|"((?:[^"\\]|\\.)*)")"""
CALL = re.compile(r"(?<![\w.])(?:N_|_)\(\s*" + STR)
NCALL = re.compile(r"(?<![\w.])_n\(\s*" + STR + r"\s*,\s*" + STR)


def _unescape(s: str) -> str:
    return re.sub(r"\\(['\"\\])", r"\1", s)


def extract_keys() -> set[str]:
    files = glob.glob(os.path.join(ROOT, "templates", "**", "*.html"), recursive=True)
    files.append(os.path.join(ROOT, "app.py"))
    keys = set()
    for path in files:
        text = open(path, encoding="utf-8").read()
        for m in CALL.finditer(text):
            keys.add(_unescape(m.group(1) if m.group(1) is not None else m.group(2)))
        for m in NCALL.finditer(text):
            for g in (m.group(1, 2), m.group(3, 4)):
                keys.add(_unescape(g[0] if g[0] is not None else g[1]))
    return keys


def load(lang):
    with open(os.path.join(ROOT, "translations", f"{lang}.json"), encoding="utf-8") as f:
        return json.load(f)


def fields(s: str) -> set[str]:
    return {f for _, f, _, _ in string.Formatter().parse(s) if f}


def test_extraction_finds_strings():
    keys = extract_keys()
    assert len(keys) > 150
    assert {"Dashboard", "Started {n} download.", "Started {n} downloads."} <= keys
    assert "ffmpeg not found: Facebook's ready-made MP4 (HD or SD) is used, so \"Best\" and 1080p usually give the same file." in keys
    assert "Can't delete while downloading." in keys and "Best available" in keys  # app.py, incl. N_()


@pytest.mark.parametrize("lang", ["th", "zh"])
def test_every_string_translated(lang):
    keys, tr = extract_keys(), load(lang)
    missing = sorted(keys - set(tr))
    assert not missing, f"{len(missing)} untranslated in {lang}.json: {missing[:20]}"
    stale = sorted(set(tr) - keys)
    assert not stale, f"unused keys in {lang}.json: {stale[:20]}"
    for k, v in tr.items():
        assert v.strip(), f"empty translation for {k!r}"
        assert fields(v) == fields(k), f"placeholders differ in {lang}: {k!r} -> {v!r}"


def test_manual_sections_match_across_languages():
    ids = {}
    for lang in ("en", "th", "zh"):
        html = open(os.path.join(ROOT, "templates", "manual", f"{lang}.html"), encoding="utf-8").read()
        ids[lang] = re.findall(r'<section id="([\w-]+)"', html)
        assert all(f'href="#{i}"' in html for i in ids[lang])
    assert ids["en"] == ids["th"] == ids["zh"] and len(ids["en"]) == 14


# ---------- Language switching ----------
def test_default_english(client):
    html = client.get("/").data.decode()
    assert '<html lang="en">' in html and "Download a Facebook Reel" in html


@pytest.mark.parametrize("lang,heading,nav", [("th", "ดาวน์โหลดรีล Facebook", "แดชบอร์ด"),
                                              ("zh", "下载 Facebook 短视频", "仪表盘")])
def test_switch_language(client, lang, heading, nav):
    r = client.get(f"/lang/{lang}?next=/videos")
    assert r.status_code == 302 and r.headers["Location"].endswith("/videos")
    assert f"lang={lang}" in r.headers["Set-Cookie"]
    html = client.get("/").data.decode()
    assert f'<html lang="{lang}">' in html and heading in html and nav in html
    assert "Download a Facebook Reel" not in html and ">📊 Dashboard<" not in html


def test_switcher_links_keep_current_page(client):
    html = client.get("/videos?q=cat").data.decode()
    assert 'href="/lang/th?next=/videos?q%3Dcat"' in html or 'href="/lang/th?next=%2Fvideos%3Fq%3Dcat"' in html
    assert 'aria-current="true">English<' in html


@pytest.mark.parametrize("bad", ["https://evil.example/", "//evil.example/x", "javascript:alert(1)", ""])
def test_switch_language_no_open_redirect(client, bad):
    r = client.get("/lang/th", query_string={"next": bad})
    assert r.headers["Location"] in ("/", "http://localhost/")


def test_unknown_language_ignored(client):
    r = client.get("/lang/xx?next=/")
    assert "Set-Cookie" not in r.headers
    assert '<html lang="en">' in client.get("/").data.decode()


@pytest.mark.parametrize("header,lang", [("th-TH,th;q=0.9,en;q=0.8", "th"), ("zh-CN,zh;q=0.9", "zh"),
                                         ("zh-TW", "zh"), ("fr-FR,fr", "en"), ("en-US", "en")])
def test_browser_language_detected(client, header, lang):
    html = client.get("/", headers={"Accept-Language": header}).data.decode()
    assert f'<html lang="{lang}">' in html


def test_cookie_beats_browser_language(client):
    client.get("/lang/zh")
    html = client.get("/", headers={"Accept-Language": "th"}).data.decode()
    assert '<html lang="zh">' in html


@pytest.mark.parametrize("lang", ["th", "zh"])
@pytest.mark.parametrize("path", ["/", "/dashboard", "/queue", "/videos", "/ai", "/settings", "/manual"])
def test_all_pages_render_translated(client, lang, path):
    seed_history()
    client.get(f"/lang/{lang}")
    r = client.get(path)
    assert r.status_code == 200
    html = r.data.decode()
    for english in (">⚙️ Settings<", ">📖 User Manual<", ">Theme<"):
        assert english not in html, (path, english)


def test_flash_messages_translated(client):
    client.get("/lang/th")
    html = client.post("/download", data={"urls": ""}, follow_redirects=True).data.decode()
    assert load("th")["Please enter at least one Facebook or YouTube URL."] in html
    client.get("/lang/zh")
    html = client.post("/cancel/999", follow_redirects=True).data.decode()
    assert load("zh")["Nothing to cancel: that download already finished."] in html


def test_plural_and_placeholders(client):
    from i18n import _n
    with appmod.app.test_request_context(headers={"Cookie": "lang=th"}):
        assert _n("Started {n} download.", "Started {n} downloads.", 3) == load("th")["Started {n} downloads."].format(n=3)
    with appmod.app.test_request_context():
        assert _n("Started {n} download.", "Started {n} downloads.", 1) == "Started 1 download."
