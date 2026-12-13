#!/usr/bin/env python3
"""Path cards for hooconnex social posts (2026-12-13).

Turns a path between two public figures into a 1080x1080 (or 1080x1350) PNG
in the hooconnex ad style, ready to post:

  * guess card  -- "How many steps from A to B?" with the middle hidden
  * answer card -- the full path with what links each step

The path comes from the live public demo API, so a card always shows what a
visitor would see on hooconnex.com/demo (verified public figures only, private
people anonymised). For crawlies or anything not in the demo, pass the path by
hand with --manual.

Examples
  python scripts/path_card.py "Barack Obama" "Elon Musk"
  python scripts/path_card.py "LeBron James" "Bill Gates" --mode answer --pick shortest
  python scripts/path_card.py --manual "Warren Buffett > board > Bill Gates > friends or partners > Steve Ballmer"
  python scripts/path_card.py "Barack Obama" "Elon Musk" --list      # show every path the demo returns

Cards go to Documents/hooconnex_ads/cards/ unless --out-dir says otherwise.
Nothing is posted anywhere; the script only reads the public demo API.
"""
import argparse
import base64
import html
import json
import re
import sys
import urllib.parse
import urllib.request
from pathlib import Path

API = "https://hooconnex.com/api/demo/path"
FONT_DIR = Path(__file__).with_name("path_card_fonts")
DEFAULT_OUT = Path.home() / "Documents" / "hooconnex_ads" / "cards"

# Same wording as webapp/demo.html's REL table, so cards match the demo.
REL = {
    "FAMILY": "family", "FRIEND": "friends or partners", "COMMUNICATED": "communicated",
    "CO_EXECUTIVE": "executive role", "CO_DIRECTOR": "board", "CO_OFFICER": "officers together",
    "EMPLOYMENT": "employment", "TRAVEL_MET": "met or travelled together", "ADVISORY": "advisory role",
    "MEMBERSHIP": "membership", "EDUCATION": "school", "DONATION": "political donation",
    "FINANCIAL": "financial tie", "LOBBYING": "lobbying", "STAFF_AIDE": "staff",
    "PUBLIC_OFFICE": "public office", "FELLOW_OFFICEHOLDER": "served together",
    "SEC_INSIDER": "company insider", "NEWS_COMENTION": "named together in news",
    "CO_OCCURS_DOC": "named together in documents", "WEAK_SOCIAL": "social tie",
    "SAME_ORG_OVERLAP": "same organization", "SAME_SCHOOL_OVERLAP": "same school",
    "CO_INVENTOR": "co-inventors", "PATENT_ASSIGNED_TO": "patent",
    "CREATIVE_COLLAB": "worked on the same production", "AWARD": "award",
    "SELF_ATTESTED": "self-reported", "LINKEDIN": "professional", "OTHER": "linked in records",
}
# Links that only mean "mentioned together". Fine on the demo, but on a post
# they can read as an accusation, so the script warns before you use them.
SOFT_RELATIONS = {"NEWS_COMENTION", "CO_OCCURS_DOC", "WEAK_SOCIAL", "OTHER"}

SIZES = {"square": (1080, 1080), "portrait": (1080, 1350)}


def fetch_paths(src, tgt):
    # ref=path-card keeps these calls out of the visitor counts (visitors.py, morning check).
    url = API + "?" + urllib.parse.urlencode({"src_name": src, "tgt_name": tgt, "ref": "path-card"})
    req = urllib.request.Request(url, headers={"User-Agent": "hooconnex-path-card/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=90) as r:
            data = json.load(r)
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", "replace")[:300]
        sys.exit(f"demo API said {e.code}: {body}")
    return data.get("paths") or []


def tidy_label(s):
    """Filings shout ("LETTER CARRIERS, NATL ASN, AFL-CIO"); title-case those,
    keeping short hyphenated acronyms like AFL-CIO as they are."""
    name, era = (s.split(" (in ", 1) + [None])[:2]   # org era nodes: "<Org> (in 2016–2019)"
    if not name or name != name.upper() or not re.search(r"[A-Z]{4}", name):
        return s
    def word(w):
        if "-" in w and all(len(part) <= 4 for part in w.split("-")):
            return w
        return w.capitalize()
    name = " ".join(word(w) for w in name.split(" "))
    return f"{name} (in {era}" if era else name


def steps_from_api(p):
    """[(label, private, relation_code_or_None), ...] for one demo path."""
    return [(tidy_label(n["label"]), bool(n.get("private")), n.get("relation")) for n in p["path"]]


def steps_from_manual(text):
    parts = [s.strip() for s in text.split(">")]
    if len(parts) < 3 or len(parts) % 2 == 0:
        sys.exit('--manual needs "Name > link > Name [> link > Name ...]"')
    out = []
    for i in range(0, len(parts), 2):
        rel = parts[i + 1] if i + 1 < len(parts) else None
        out.append((parts[i], parts[i].lower() == "private", rel))
    return out


def rel_words(code):
    if code is None:
        return ""
    return REL.get(code, code.replace("_", " ").lower() if code.isupper() else code)


def font_css():
    css = []
    for weight in (400, 700):
        f = FONT_DIR / f"Inter-{weight}.woff2"
        if f.is_file():
            b64 = base64.b64encode(f.read_bytes()).decode()
            css.append(f"@font-face{{font-family:'Inter';font-weight:{weight};"
                       f"src:url(data:font/woff2;base64,{b64}) format('woff2');}}")
    return "\n".join(css)


def esc(s):
    return html.escape(s, quote=True)


def card_html(steps, mode, size, headline, sub, cta):
    w, h = SIZES[size]
    n_nodes = len(steps)
    # Fit up to 7 nodes (6 steps) in the space between headline and footer.
    room = h - 72 - 200 - 170          # top pad, headline block, footer block
    unit = min(96, room / max(1, n_nodes * 1.0 + (n_nodes - 1) * 0.62))
    node_px, rel_px = unit, unit * 0.62
    name_fs = max(26, min(40, node_px * 0.42))
    rel_fs = max(22, min(30, rel_px * 0.55))

    rows = []
    if mode == "guess":
        a, b = steps[0], steps[-1]
        rows.append(f'<div class="node">{esc(a[0])}</div>')
        rows.append('<div class="gap"><span>?</span><span>?</span><span>?</span></div>')
        rows.append(f'<div class="node end">{esc(b[0])}</div>')
    else:
        for i, (label, private, rel) in enumerate(steps):
            cls = "node" + (" private" if private else "") + (" end" if i == n_nodes - 1 else "")
            text = "A private individual" if private else esc(label)
            rows.append(f'<div class="{cls}">{text}</div>')
            if i < n_nodes - 1:
                rows.append(f'<div class="rel">{esc(rel_words(rel))}</div>')

    return f"""<!doctype html><html><head><meta charset="utf-8"><style>
{font_css()}
* {{ margin:0; padding:0; box-sizing:border-box; }}
html, body {{ width:{w}px; height:{h}px; overflow:hidden; background:#f6f8fa; }}
body {{ font-family:'Inter','Segoe UI',sans-serif; color:#1f2328; position:relative; }}
#head {{ position:absolute; left:72px; right:72px; top:64px; font-weight:700; font-size:68px;
        line-height:1.05; letter-spacing:-0.02em; }}
#sub {{ position:absolute; left:72px; right:72px; top:{64 + 150}px; font-size:30px; color:#59636e; }}
#path {{ position:absolute; left:72px; right:72px; top:{72 + 200}px; bottom:170px;
        display:flex; flex-direction:column; justify-content:center; }}
.node {{ background:#fff; border:2px solid #d1d9e0; border-radius:16px; font-weight:700;
         font-size:{name_fs:.0f}px; min-height:{node_px:.0f}px; display:flex; align-items:center;
         padding:0 32px; box-shadow:0 8px 24px rgba(31,35,40,.06); }}
.node.end {{ border-color:#0969da; color:#0969da; }}
.node.private {{ font-weight:400; font-style:italic; color:#59636e; }}
.rel {{ margin-left:44px; border-left:4px solid #d1d9e0; padding-left:28px; color:#59636e;
        font-size:{rel_fs:.0f}px; min-height:{rel_px:.0f}px; display:flex; align-items:center; }}
.gap {{ margin-left:44px; border-left:4px dashed #b6c2cf; padding:18px 0 18px 28px; display:flex;
        flex-direction:column; gap:10px; color:#0969da; font-weight:700; font-size:44px; }}
#foot {{ position:absolute; left:72px; right:72px; bottom:64px; display:flex; align-items:center;
        justify-content:space-between; }}
#brand {{ font-weight:700; font-size:40px; }}
#brand span {{ color:#0969da; }}
#cta {{ background:#0969da; color:#fff; font-weight:700; font-size:30px; padding:16px 28px; border-radius:12px; }}
</style></head><body>
<div id="head">{esc(headline)}</div>
<div id="sub">{esc(sub)}</div>
<div id="path">{''.join(rows)}</div>
<div id="foot"><div id="brand">hoo<span>connex</span>.com</div><div id="cta">{esc(cta)}</div></div>
</body></html>"""


def stat_html(big, headline, sub, note, cta, size):
    """A one-fact card: headline, a big number or phrase, a line under it."""
    w, h = SIZES[size]
    big_fs = 300 if len(big) <= 3 else (180 if len(big) <= 6 else 96)
    return f"""<!doctype html><html><head><meta charset="utf-8"><style>
{font_css()}
* {{ margin:0; padding:0; box-sizing:border-box; }}
html, body {{ width:{w}px; height:{h}px; overflow:hidden; background:#f6f8fa; }}
body {{ font-family:'Inter','Segoe UI',sans-serif; color:#1f2328; position:relative; }}
#head {{ position:absolute; left:72px; right:72px; top:64px; font-weight:700; font-size:68px;
        line-height:1.05; letter-spacing:-0.02em; }}
#mid {{ position:absolute; left:72px; right:72px; top:260px; bottom:200px; display:flex;
        flex-direction:column; justify-content:center; }}
#big {{ font-weight:700; font-size:{big_fs}px; line-height:1; color:#0969da; letter-spacing:-0.03em; }}
#sub {{ margin-top:28px; font-size:40px; line-height:1.3; }}
#note {{ margin-top:22px; font-size:26px; line-height:1.4; color:#59636e; }}
#foot {{ position:absolute; left:72px; right:72px; bottom:64px; display:flex; align-items:center;
        justify-content:space-between; }}
#brand {{ font-weight:700; font-size:40px; }}
#brand span {{ color:#0969da; }}
#cta {{ background:#0969da; color:#fff; font-weight:700; font-size:30px; padding:16px 28px; border-radius:12px; }}
</style></head><body>
<div id="head">{esc(headline)}</div>
<div id="mid"><div id="big">{esc(big)}</div><div id="sub">{esc(sub)}</div><div id="note">{esc(note)}</div></div>
<div id="foot"><div id="brand">hoo<span>connex</span>.com</div><div id="cta">{esc(cta)}</div></div>
</body></html>"""


def render(pages, out_dir):
    from playwright.sync_api import sync_playwright
    out_dir.mkdir(parents=True, exist_ok=True)
    written = []
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        for name, (w, h), page_html in pages:
            pg = browser.new_page(viewport={"width": w, "height": h})
            pg.set_content(page_html, wait_until="load")
            pg.evaluate("document.fonts.ready")
            # Shrink the headline if it wraps past two lines.
            pg.evaluate("""() => { const el = document.getElementById('head'); let fs = 68;
                while (el.scrollHeight > 150 && fs > 40) { fs -= 4; el.style.fontSize = fs + 'px'; } }""")
            path = out_dir / name
            pg.screenshot(path=str(path))
            pg.close()
            written.append(path)
        browser.close()
    return written


def slug(s):
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")[:40] or "card"


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("src", nargs="?", help="start person (a verified public figure)")
    ap.add_argument("tgt", nargs="?", help="end person (a verified public figure)")
    ap.add_argument("--manual", help='path by hand: "A > link > B > link > C" (use "private" for a private person)')
    ap.add_argument("--mode", choices=["guess", "answer", "both"], default="both")
    ap.add_argument("--size", choices=list(SIZES), default="square")
    ap.add_argument("--pick", default="strongest",
                    help="which demo path: strongest (what the demo shows first), shortest, or a number from --list")
    ap.add_argument("--list", action="store_true", help="print the demo's paths and stop")
    ap.add_argument("--headline", help="override the answer card's headline")
    ap.add_argument("--cta", default="Find your own path →")
    ap.add_argument("--out-dir", type=Path, default=DEFAULT_OUT)
    ap.add_argument("--stat", help='one-fact card: the big number or phrase, e.g. "4" (use with --headline, --sub, --note)')
    ap.add_argument("--sub", default="", help="stat card: the line under the big number")
    ap.add_argument("--note", default="", help="stat card: small print")
    ap.add_argument("--name", help="stat card: file name (without .png)")
    a = ap.parse_args()

    if a.stat:
        name = (a.name or slug(a.headline or a.stat)) + ("" if a.size == "square" else "-portrait") + ".png"
        for p in render([(name, SIZES[a.size], stat_html(a.stat, a.headline or "", a.sub, a.note, a.cta, a.size))],
                        a.out_dir):
            print(p)
        return

    if a.manual:
        steps = steps_from_manual(a.manual)
    else:
        if not (a.src and a.tgt):
            ap.error("give two names, or --manual")
        paths = fetch_paths(a.src, a.tgt)
        if not paths:
            sys.exit("The demo found no path within six steps.")
        if a.list:
            for i, p in enumerate(paths):
                chain = " > ".join(f"{'(private)' if pr else lab}" + (f" [{rel_words(r)}]" if r else "")
                                   for lab, pr, r in steps_from_api(p))
                print(f"{i}: {p['length']} steps, {p.get('band')}: {chain}")
            return
        if a.pick == "strongest":
            chosen = paths[0]
        elif a.pick == "shortest":
            chosen = min(paths, key=lambda p: p["length"])
        else:
            chosen = paths[int(a.pick)]
        steps = steps_from_api(chosen)

    src, tgt = steps[0][0], steps[-1][0]
    n = len(steps) - 1
    soft = [rel_words(r) for _, _, r in steps if r in SOFT_RELATIONS]
    if soft:
        print(f"WARNING: this path uses weak links ({', '.join(soft)}). On a post these can read as "
              f"more than they are; consider --pick or another pair.")

    w_h = SIZES[a.size]
    base = f"{slug(src)}-to-{slug(tgt)}" + ("" if a.size == "square" else "-portrait")
    pages = []
    if a.mode in ("guess", "both"):
        pages.append((f"{base}-guess.png", w_h, card_html(
            steps, "guess", a.size, f"How many steps from {src} to {tgt}?",
            "Guess in the comments. Answer tomorrow.", a.cta)))
    if a.mode in ("answer", "both"):
        head = a.headline or f"{n} step{'s' if n != 1 else ''} from {src} to {tgt}"
        pages.append((f"{base}-answer.png", w_h, card_html(
            steps, "answer", a.size, head, "Public records, traced by hooconnex.", a.cta)))

    for p in render(pages, a.out_dir):
        print(p)


if __name__ == "__main__":
    main()
