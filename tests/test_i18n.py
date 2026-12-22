"""Every interface text written in English has a Spanish translation."""
import json
import re
from html.parser import HTMLParser
from pathlib import Path

STATIC = Path(__file__).resolve().parent.parent / "static"


def spanish():
    src = (STATIC / "i18n.js").read_text(encoding="utf-8")
    body = re.search(r"const DICT = \{\s*es: (\{.*?\n\s*\}),\n\};", src, re.S).group(1)
    return json.loads(body)


def test_script_texts_are_translated():
    es = spanish()
    src = (STATIC / "app.js").read_text(encoding="utf-8")
    keys = set(re.findall(r'\bt\("([^"]+)"', src))
    keys |= set(re.findall(r'\bt\(`([^`$]+)`', src))
    keys.discard("")
    missing = sorted(k for k in keys if k not in es)
    assert not missing, missing


class _Texts(HTMLParser):
    def __init__(self):
        super().__init__()
        self.texts = []
        self.skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style", "option", "code"):
            self.skip += 1
        for k, v in attrs:
            if k in ("title", "aria-label", "placeholder", "data-empty") and v:
                self.texts.append(v.strip())

    def handle_endtag(self, tag):
        if tag in ("script", "style", "option", "code"):
            self.skip -= 1

    def handle_data(self, d):
        d = " ".join(d.split())
        if d and not self.skip:
            self.texts.append(d)


def test_page_texts_are_translated():
    es = spanish()
    p = _Texts()
    p.feed((STATIC / "index.html").read_text(encoding="utf-8"))
    # only sentences and labels: names, units and numbers are the same in every language
    words = re.compile(r"\b(the|a|an|to|of|on|in|it|is|you|your|and|or|for|with|start|stop|tap|clear|record|scan|"
                       r"find|save|edit|sweep|listen|decode|sound|step|gain|width|volume|hold|peaks|next|skip|cancel|tune)\b", re.I)
    missing = sorted({x for x in p.texts if x not in es and words.search(x)})
    assert not missing, missing


def test_bands_memories_and_programme_types_are_translated():
    import rds
    import sdrpanel as sp
    es = spanish()
    src = (STATIC / "app.js").read_text(encoding="utf-8")
    keys = set(re.findall(r'\["([^"]+)", [\d.]+, [\d.]+, "', src))  # BAND_PLAN
    assert len(keys) > 20
    keys |= set(rds.PTY[1:]) | {b["name"] for b in sp.DEFAULT_BOOKMARKS}
    same = {"ISM 433.92", "LoRa / ISM 868", "ADS-B 1090", "WiFi / BT 2.4 GHz"}
    assert not sorted(k for k in keys if k not in es and k not in same)
