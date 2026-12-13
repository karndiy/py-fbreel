"""Tiny i18n: English text is the key; translations/<lang>.json maps it to Thai / Chinese.

Use _("Text") and _n("1 thing", "{n} things", n) in Python and in templates. Placeholders use
str.format names ({n}, {name}, ...) and must appear unchanged in every translation (a test checks).
"""
import json
import os

from flask import g, has_request_context, request

LANGS = {"en": "English", "th": "ไทย", "zh": "中文"}
DEFAULT_LANG = "en"
COOKIE = "lang"
_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "translations")


def _load(lang: str) -> dict:
    with open(os.path.join(_DIR, f"{lang}.json"), encoding="utf-8") as f:
        return json.load(f)


TRANSLATIONS = {lang: _load(lang) for lang in LANGS if lang != DEFAULT_LANG}


def detect_lang() -> str:
    """Cookie first, then the browser's Accept-Language, else English."""
    lang = request.cookies.get(COOKIE)
    if lang in LANGS:
        return lang
    best = request.accept_languages.best_match(["en", "th", "zh", "zh-CN", "zh-TW", "zh-HK"])
    return (best or DEFAULT_LANG)[:2]


def current_lang() -> str:
    if not has_request_context():
        return DEFAULT_LANG
    if "lang" not in g:
        g.lang = detect_lang()
    return g.lang


def gettext(text: str, **kwargs) -> str:
    lang = current_lang()
    s = TRANSLATIONS[lang].get(text, text) if lang != DEFAULT_LANG else text
    return s.format(**kwargs) if kwargs else s


def ngettext(singular: str, plural: str, n: int, **kwargs) -> str:
    kwargs.setdefault("n", n)
    return gettext(singular if n == 1 else plural, **kwargs)


_ = gettext
_n = ngettext
