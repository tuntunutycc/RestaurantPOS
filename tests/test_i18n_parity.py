"""i18n parity (spec: feature-i18n-parity).

A key missing from the Myanmar dictionary silently shows English on a Myanmar screen, and a
key that is used but never defined shows only its call-site fallback. Both are invisible to
the other suites, so lock them down here.
"""

from __future__ import annotations

import re
from collections import Counter
from pathlib import Path

STATIC = Path(__file__).resolve().parent.parent / "static"
SOURCE = (STATIC / "i18n.js").read_text(encoding="utf-8")

# 4-space indented `key:` lines inside each language block
_KEY_LINE = re.compile(r"^    ([A-Za-z0-9_]+):", re.MULTILINE)
_USED_IN_HTML = re.compile(r'data-i18n(?:-placeholder|-title|-html)?="([A-Za-z0-9_]+)"')
_USED_IN_JS = re.compile(r"""\b(?:i18n\.)?t\(\s*['"`]([A-Za-z0-9_]+)['"`]""")


def _block(name: str, next_marker: str) -> str:
    start = SOURCE.index(f"\n  {name}: {{\n")
    end = SOURCE.index(next_marker, start + 1)
    return SOURCE[start:end]


EN_BLOCK = _block("en", "\n  my: {\n")
MY_BLOCK = _block("my", "\n};")
EN_KEYS = _KEY_LINE.findall(EN_BLOCK)
MY_KEYS = _KEY_LINE.findall(MY_BLOCK)


def test_dictionaries_were_parsed():
    # Guard against the parser silently matching nothing after a refactor of i18n.js.
    assert len(EN_KEYS) > 150
    assert len(MY_KEYS) > 150


def test_no_duplicate_keys_inside_a_language_block():
    # A duplicate key in a JS object literal silently overrides the earlier value.
    for label, keys in (("en", EN_KEYS), ("my", MY_KEYS)):
        dups = sorted(k for k, n in Counter(keys).items() if n > 1)
        assert not dups, f"duplicate {label} keys: {dups}"


def test_every_english_key_has_myanmar_text():
    missing = sorted(set(EN_KEYS) - set(MY_KEYS))
    assert not missing, f"{len(missing)} keys have no Myanmar text: {missing}"


def test_no_myanmar_only_keys():
    extra = sorted(set(MY_KEYS) - set(EN_KEYS))
    assert not extra, f"keys defined only in `my` (English users would see the raw key): {extra}"


def test_every_key_used_by_pages_is_defined():
    used: dict[str, set[str]] = {}
    for path in sorted(STATIC.glob("*.html")) + sorted(STATIC.glob("*.js")):
        if path.name == "i18n.js":
            continue
        text = path.read_text(encoding="utf-8")
        for key in _USED_IN_HTML.findall(text) + _USED_IN_JS.findall(text):
            used.setdefault(key, set()).add(path.name)
    undefined = {k: sorted(v) for k, v in used.items() if k not in set(EN_KEYS)}
    assert not undefined, f"used but not defined: {undefined}"


def test_myanmar_values_are_not_blank_and_mostly_not_english_copies():
    # Real values only. A handful of technical labels may legitimately stay Latin/identical.
    allowed_identical = {"deleted_table", "deleted_user"}
    en_values = dict(re.findall(r'^    ([A-Za-z0-9_]+):\s*"(.*)",?\s*$', EN_BLOCK, re.MULTILINE))
    my_values = dict(re.findall(r'^    ([A-Za-z0-9_]+):\s*"(.*)",?\s*$', MY_BLOCK, re.MULTILINE))
    blank = sorted(k for k, v in my_values.items() if not v.strip())
    assert not blank, f"blank Myanmar values: {blank}"
    copies = sorted(
        k
        for k, v in my_values.items()
        if k in en_values and v == en_values[k] and k not in allowed_identical and re.search(r"[A-Za-z]{4,}", v)
    )
    assert not copies, f"Myanmar value is an untranslated English copy: {copies}"
