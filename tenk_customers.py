"""Major customers and key suppliers from 10-K filings (2026-11-28).

US public companies must disclose any customer that brings in 10% or more of
revenue, and usually name it (SEC Reg S-K Item 101 / ASC 280). Many also name
sole or single-source suppliers in their risk factors. This turns those
disclosures into company-to-company links:

    SUPPLIER -SUPPLIES-> CUSTOMER     source_data SEC_10K_CUSTOMERS

(webapp/relation_categories maps SUPPLIES to FINANCIAL.) Evidence: filer CIK,
accession, filing URL, fiscal year, the share of revenue or purchases where
stated, which side disclosed it, and a sentence copied from the filing.

How:
  discover  EDGAR quarterly form indexes -> every 10-K / 10-KT (no amendments);
            primary document from each company's submissions JSON
  fetch     the primary document only; keep just the paragraphs about major
            customers / sole suppliers (no full text is stored)
  extract   Claude Haiku names the counterparties with a verbatim quote; a link
            is kept only if the quote is in the filing and names them
  load      the filer is the SEC insider node for its CIK (where its directors
            already are); the counterparty is resolved to the best-connected
            graph node with the same name (corporate suffixes ignored)

State: Postgres tables tenk_filings (stage found -> fetched/skip/gone ->
submitted -> done) and tenk_batches.

Usage:
    python tenk_customers.py discover --quarters 2025Q1          # or --since 2016
    python tenk_customers.py fetch --limit 100
    python tenk_customers.py extract --sync --limit 50              # pilot
    python tenk_customers.py run                                    # fetch + batch until done
    python tenk_customers.py summary
"""
import argparse
import collections
import gzip
import json
import os
import re
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, r"C:\Users\johnk\AppData\Local\hermes\scripts")
from pg_secret import load_secret  # noqa: E402
if not os.environ.get("DATABASE_URL"):
    os.environ["DATABASE_URL"] = load_secret("DATABASE_URL")
import psycopg2  # noqa: E402
import psycopg2.extras  # noqa: E402
import requests  # noqa: E402

SOURCE = "SEC_10K_CUSTOMERS"
RELATION = "SUPPLIES"
MODEL = "claude-haiku-5-5"
SPEND_CAP_USD = float(os.environ.get("TENK_CAP_USD", 40))
PRICE_IN_PER_TOK = 0.10 / 1_000_000      # standard rate; batches bill half
PRICE_OUT_PER_TOK = 0.50 / 1_000_000
MAX_OUT_TOKENS = 1500
BATCH_SIZE = 300
SNIPPET_CHARS = 14000
SEC_SPACING_SEC = 0.15                    # SEC asks for <= 10 requests a second
HEADERS = {"User-Agent": "sixdegrees research John.kalb@gmail.com"}   # SEC's required form (as sec_insiders.py)
FORMS = {"10-K", "10-K405", "10-KT", "10-KSB"}
# asset-backed trusts file 10-Ks with no customers (2025Q1 pilot: two-thirds of the newest filings)
ABS_FILER = re.compile(r"\b(?:mortgage|receivables|auto|loan|lease|card|equipment|student)\b.*\btrust\b|"
                       r"\btrust\s+\d{4}-|\b\d{4}-[A-Z0-9]{1,5}\b|\bmaster trust\b|\bfunding,? llc\b", re.I)
SEARCH_INDEX = os.path.join(HERE, "webapp", "data", "search_index.json.gz")
LOG_FILE = os.path.join(HERE, "logs", "tenk_customers.log")

# --- paragraph filter ------------------------------------------------------------
PCT = r"(?:\d{1,3}(?:\.\d+)?\s?%|\d{1,3}(?:\.\d+)?\s+percent|one[- ](?:third|quarter|half))"
# separate searches, not one regex of .* lookaheads (those re-scan from every
# position: ~8 s a filing on 5 MB 10-Ks, 2026-11-28)
CUSTOMER_WORD = re.compile(r"\b(?:customers?|clients?|distributors?|purchasers?|licensees?|retailers?)\b", re.I)
CUSTOMER_SIGNAL = re.compile(rf"{PCT}|\b(?:largest|major|significant|key|principal|top \w+|primary) (?:customers?|clients?)\b",
                             re.I)
SUPPLIER_PARA = re.compile(
    r"\b(?:sole|single|one|limited number of|primary|principal|exclusive)[- ](?:source|suppliers?|manufacturers?|"
    r"vendors?|providers?|foundry|foundries|contract manufacturers?)\b|\b(?:sole|single)-sourced?\b|"
    r"\brel(?:y|ies|iance) (?:on|upon) [A-Z][\w&.,' -]{2,60} (?:to|for) (?:manufacture|supply|produce|fabricate)", re.I)
REVENUEISH = re.compile(r"\b(?:revenues?|sales|purchases|net sales|receivables?|supply|supplied|manufactur\w*)\b", re.I)

SYSTEM_PROMPT = """You read passages from a company's annual report (Form 10-K) and list the other companies it names as its major customers or its key suppliers.

Record the result with the record_counterparties tool.

- counterparties: every customer or supplier NAMED in the passages as important to the filer:
  - role "customer": a named company or government body that buys from the filer and is described as a major, largest, significant or 10%-or-more customer, or one of a short named list of principal customers.
  - role "supplier": a named company the filer depends on as a sole, single, primary or principal supplier, manufacturer, foundry or service provider.
  - name: the counterparty as named in the filing (e.g. "Walmart Inc.", "Apple", "the U.S. Department of Defense").
  - full_name: if the passages define a short name for it (e.g. 'the University of Pennsylvania ("Penn")' or 'Oxford Biomedica plc ("Oxford")'), the full name as written there; else the same as name. Never expand a short name from your own knowledge.
  - share_pct: the percentage of the filer's revenue (customer) or purchases (supplier) stated for the most recent fiscal year, else null.
  - share_of: "revenue", "receivables", "purchases" or "" -- what share_pct is a share of.
  - fiscal_year: the fiscal year that share refers to, e.g. "2024"; empty if not stated.
  - quote: one sentence copied exactly from the passages that names this counterparty. Copy it character for character.
- Skip anonymous counterparties ("Customer A", "one customer", "a major retailer"), the filer itself and its own subsidiaries, joint ventures it owns, its banks, auditors, law firms, landlords and competitors, and companies mentioned only as examples of the market.
- Use only what the passages say. If none is named, return an empty list. Never add names from your own knowledge."""

TOOL = {
    "name": "record_counterparties",
    "description": "Record the named major customers and key suppliers.",
    "input_schema": {
        "type": "object",
        "properties": {
            "counterparties": {"type": "array", "items": {
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "full_name": {"type": "string"},
                    "role": {"type": "string", "enum": ["customer", "supplier"]},
                    "share_pct": {"type": ["number", "null"]},
                    "share_of": {"type": "string"},
                    "fiscal_year": {"type": "string"},
                    "quote": {"type": "string"},
                },
                "required": ["name", "role", "quote"],
            }},
        },
        "required": ["counterparties"],
    },
}


def log(msg):
    line = f"{datetime.now():%Y-%m-%d %H:%M:%S} {msg}"
    print(line, flush=True)
    try:
        os.makedirs(os.path.dirname(LOG_FILE), exist_ok=True)
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass


def connect():
    return psycopg2.connect(os.environ["DATABASE_URL"])


def ensure_tables(db):
    cur = db.cursor()
    cur.execute("""CREATE TABLE IF NOT EXISTS tenk_filings (
        accession text PRIMARY KEY, cik text NOT NULL, company text, form text, filed date,
        report_date text, url text, stage text NOT NULL DEFAULT 'found', snippets text, n_paras int,
        batch_id text, result jsonb, n_links int, input_tokens int, output_tokens int,
        cost_usd double precision, updated_at timestamptz DEFAULT now())""")
    cur.execute("CREATE INDEX IF NOT EXISTS tenk_filings_stage ON tenk_filings(stage)")
    cur.execute("""CREATE TABLE IF NOT EXISTS tenk_batches (
        batch_id text PRIMARY KEY, n_requests int, worst_case_usd double precision,
        status text DEFAULT 'in_progress', submitted_at timestamptz DEFAULT now())""")
    db.commit()


_last_sec = [0.0]
_sec_lock = threading.Lock()
FETCH_THREADS = 3


def sec_get(url, timeout=60):
    for attempt in range(4):
        with _sec_lock:                    # one global pace across the fetch threads
            wait = SEC_SPACING_SEC - (time.time() - _last_sec[0])
            if wait > 0:
                time.sleep(wait)
            _last_sec[0] = time.time()
        try:
            r = requests.get(url, headers=HEADERS, timeout=timeout)
        except requests.RequestException:
            time.sleep(5 * (attempt + 1))
            continue
        if r.status_code == 200:
            return r
        if r.status_code in (404, 410):
            return None
        time.sleep(10 * (attempt + 1))      # 403/429/5xx: back off
    return None


# --- discover --------------------------------------------------------------------

def quarters_since(year):
    now = datetime.now()
    out = []
    for y in range(year, now.year + 1):
        for q in range(1, 5):
            if (y, (q - 1) * 3 + 1) <= (now.year, now.month):
                out.append(f"{y}Q{q}")
    return out


def discover(db, quarters):
    cur = db.cursor()
    for qtr in quarters:
        y, q = qtr.split("Q")
        r = sec_get(f"https://www.sec.gov/Archives/edgar/full-index/{y}/QTR{q}/form.idx", timeout=120)
        if r is None:
            log(f"discover: {qtr}: no index")
            continue
        rows = []
        for line in r.text.splitlines():
            m = re.match(r"^(\S+(?: \S+)?)\s{2,}(.+?)\s{2,}(\d+)\s{2,}(\d{4}-\d{2}-\d{2})\s{2,}(\S+)\s*$", line)
            if not m or m.group(1) not in FORMS:
                continue
            form, company, cik, filed, path = m.groups()
            if ABS_FILER.search(company):
                continue
            acc = os.path.basename(path).replace(".txt", "")
            rows.append((acc, cik, company.strip(), form, filed))
        if rows:
            psycopg2.extras.execute_values(
                cur, "INSERT INTO tenk_filings (accession, cik, company, form, filed) VALUES %s "
                     "ON CONFLICT DO NOTHING", rows)
        db.commit()
        log(f"discover: {qtr}: {len(rows):,} annual reports")


_submissions = {}


def primary_doc(cik, accession):
    """-> (url, report_date) of the filing's main document, from the company's
    submissions JSON (one request per company, cached)."""
    def add(docs, p):
        for a, d, rd in zip(p.get("accessionNumber", []), p.get("primaryDocument", []),
                            p.get("reportDate", [""] * len(p.get("accessionNumber", [])))):
            docs[a] = (d, rd)

    if cik not in _submissions:
        r = sec_get(f"https://data.sec.gov/submissions/CIK{int(cik):010d}.json")
        docs, pages = {}, []
        if r is not None:
            j = r.json()
            add(docs, j.get("filings", {}).get("recent", {}))
            pages = [f["name"] for f in j.get("filings", {}).get("files", [])]
        if len(_submissions) > 200:
            for old in list(_submissions)[:100]:   # threads may still hold their own CIK's entry
                _submissions.pop(old, None)
        _submissions[cik] = (docs, pages)
    docs, pages = _submissions[cik]
    while accession not in docs and pages:     # older filings live in extra pages: load them only when needed
        rr = sec_get(f"https://data.sec.gov/submissions/{pages.pop(0)}")
        if rr is not None:
            add(docs, rr.json())
    d, rd = docs.get(accession, (None, ""))
    if not d:
        return None, rd
    return f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/{accession.replace('-', '')}/{d}", rd


# --- fetch -----------------------------------------------------------------------

BLOCK_TAGS = ("p", "div", "tr", "li", "br", "h1", "h2", "h3", "h4", "h5", "h6", "table", "font")


def html_paragraphs(raw):
    import lxml.html
    try:
        doc = lxml.html.fromstring(raw)
    except Exception:
        return []
    for bad in doc.xpath("//script|//style|//*[local-name()='header']"):   # ix:header = hidden XBRL facts
        bad.drop_tree()
    for el in doc.iter(*BLOCK_TAGS):
        el.tail = "\n" + (el.tail or "")
        if el.tag in ("td", "th"):
            el.tail = " " + (el.tail or "")
    text = doc.text_content().replace("\xa0", " ")
    paras = [re.sub(r"\s+", " ", p).strip() for p in text.split("\n")]
    return [p for p in paras if len(p) >= 60]


def select_snippets(paras):
    keep = []
    for i, p in enumerate(paras):
        if len(p) > 4000:
            p = p[:4000]
        if (CUSTOMER_WORD.search(p) and CUSTOMER_SIGNAL.search(p) and REVENUEISH.search(p)) or SUPPLIER_PARA.search(p):
            keep.append(p)
    out, total, seen = [], 0, set()
    for p in keep:
        k = p[:200]
        if k in seen:
            continue
        seen.add(k)
        if total + len(p) > SNIPPET_CHARS:
            break
        out.append(p)
        total += len(p)
    return out


def fetch_one(cik, accession):
    url, report_date = primary_doc(cik, accession)
    if not url:
        return "gone", None, report_date, None, 0
    r = sec_get(url, timeout=120)
    if r is None:
        return "gone", url, report_date, None, 0
    snippets = select_snippets(html_paragraphs(r.content))
    if not snippets:
        return "skip", url, report_date, None, 0
    return "fetched", url, report_date, "\n\n".join(snippets), len(snippets)


def fetch(db, limit=200):
    cur = db.cursor()
    # a company's filings together, so its submissions JSON is read once
    cur.execute("SELECT cik, accession FROM tenk_filings WHERE stage='found' ORDER BY cik, filed DESC LIMIT %s",
                (limit,))
    rows = cur.fetchall()
    counts = collections.Counter()
    groups = collections.defaultdict(list)          # a company's filings stay on one thread
    for cik, acc in rows:
        groups[cik].append(acc)
    lanes = [[] for _ in range(FETCH_THREADS)]
    for i, (cik, accs) in enumerate(groups.items()):
        lanes[i % FETCH_THREADS] += [(cik, a) for a in accs]
    write_lock = threading.Lock()

    def work(lane):
        for cik, acc in lane:
            try:
                stage, url, rd, snip, n = fetch_one(cik, acc)
            except Exception as e:
                log(f"fetch: {acc}: {type(e).__name__}: {e}")
                stage, url, rd, snip, n = "gone", None, "", None, 0
            with write_lock:
                counts[stage] += 1
                cur.execute("UPDATE tenk_filings SET stage=%s, url=%s, report_date=%s, snippets=%s, n_paras=%s, "
                            "updated_at=now() WHERE accession=%s", (stage, url, rd, snip, n, acc))
                db.commit()

    with ThreadPoolExecutor(FETCH_THREADS) as ex:
        list(ex.map(work, lanes))
    log(f"fetch: {len(rows)} filings: {dict(counts)}")
    return len(rows)


# --- extract ---------------------------------------------------------------------

def anthropic_client():
    import anthropic
    return anthropic.Anthropic(api_key=load_secret("ANTHROPIC_API_KEY"))


def request_params(company, snippets):
    return {"model": MODEL, "max_tokens": MAX_OUT_TOKENS, "system": SYSTEM_PROMPT,
            "thinking": {"type": "disabled"},
            "tools": [TOOL], "tool_choice": {"type": "tool", "name": "record_counterparties"},
            "messages": [{"role": "user", "content": f"Filer: {company}\n\nPassages:\n\n{snippets}"}]}


def _norm(s):
    s = (s or "").replace("\u2019", "'").replace("\u2018", "'").replace("\u201c", '"').replace("\u201d", '"')
    s = s.replace("\u2013", "-").replace("\u2014", "-").replace("\u00a0", " ")
    return re.sub(r"\s+", " ", s).strip().lower()


def _key(s):
    return re.sub(r"[^0-9a-z]", "", _norm(s))


CORP_SUFFIX = re.compile(r"\b(?:the|inc|incorporated|corp|corporation|co|company|companies|ltd|limited|llc|l\s?l\s?c|"
                         r"plc|lp|l\s?p|sa|s\s?a|ag|nv|n\s?v|se|spa|bv|gmbh|holdings?|group)\b")


def org_key(name):
    s = _norm(re.sub(r"\([^)]*\)", " ", name or ""))
    s = re.sub(r"\s*/[a-z]{2,3}/?\s*$", "", s)          # EDGAR state tags: "COSTCO WHOLESALE CORP /NEW"
    s = s.replace(".com", "com").replace("&", " and ")
    s = re.sub(r"[^0-9a-z ]", " ", s)
    s = CORP_SUFFIX.sub(" ", s)
    return re.sub(r"\s+", "", s)


ANON = re.compile(r"^(?:customer|client|distributor|supplier|vendor)s?\b|^(?:one|two|three|a|an|our|the|certain)\b|"
                  r"\bunnamed\b|\bundisclosed\b", re.I)


def clean_name(name):
    """'Walmart Inc. and its affiliates ("Walmart")' -> 'Walmart Inc.';
    'Ford (including its subsidiaries)' -> 'Ford'."""
    s = re.sub(r"\s+", " ", name or "").strip()
    s = re.sub(r"\s*\((?:[^()]*)\)", "", s)                                # (Ford), (including Traton SE)
    s = re.sub(r"\s*[\"“][^\"”]{1,40}[\"”]", "", s)        # a stray "Walmart"
    s = re.sub(r",?\s+(?:and|together with|including)\s+(?:(?:its|their|certain of its)\s+)?"
               r"(?:affiliates|subsidiaries|affiliated companies|related entities)\b.*$", "", s, flags=re.I)
    s = re.sub(r"^the\s+(?=[A-Z])", "", s)
    return s.strip(" ,.;")


def sentences(text):
    out = []
    for para in (text or "").split("\n"):
        out += [x.strip() for x in re.split(r"(?<=[.!?;])\s+(?=[A-Z\"'(])", para) if x.strip()]
    return out


def find_quote(sents, name, model_quote):
    kn = _key(re.sub(r"\([^)]*\)", "", name))
    kn_short = org_key(name)
    if not kn:
        return None
    mq = _key(model_quote)
    for x in sents:
        kx = _key(x)
        if mq and mq in kx and (kn in kx or (kn_short and kn_short in kx)):
            return x[:700]
    hits = [x for x in sents if kn in _key(x) or (len(kn_short) >= 4 and kn_short in _key(x))]
    hits.sort(key=lambda x: (not re.search(PCT, x, re.I), len(x)))
    return hits[0][:700] if hits else None


def validate(reply, company, snippets):
    counts = collections.Counter()
    if not isinstance(reply, dict):
        return [], {"no_reply": 1}
    items = reply.get("counterparties") or []
    if isinstance(items, str):
        try:
            items = json.loads(items)
        except ValueError:
            items = []
    sents = sentences(snippets)
    fk = org_key(company)
    kept, seen = [], set()
    for it in items if isinstance(items, list) else []:
        if not isinstance(it, dict):
            counts["malformed"] += 1
            continue
        raw = (it.get("name") or "").strip()
        if ANON.search(raw):
            counts["anonymous_or_bad"] += 1
            continue
        name = clean_name(raw)
        full = clean_name(it.get("full_name") or "")
        if full and full != name and _key(full) in _key(snippets):
            it = {**it, "short_name": name}
            name = full                       # 'University of Pennsylvania ("Penn")' -> the full name
        role = it.get("role")
        if role not in ("customer", "supplier") or len(name) < 2 or ANON.search(name):
            counts["anonymous_or_bad"] += 1
            continue
        k = org_key(name)
        if not k or k == fk or (len(fk) >= 5 and (k.startswith(fk) or fk.startswith(k))):
            counts["self"] += 1
            continue
        if len(k) < 3:
            counts["too_short"] += 1
            continue
        quote = find_quote(sents, it.get("short_name") or name, it.get("quote"))
        if not quote:
            counts["name_not_in_text"] += 1
            continue
        if (role, k) in seen:
            continue
        seen.add((role, k))
        kept.append({**it, "name": name, "quote": quote})
        counts[f"kept_{role}"] += 1
    return kept, dict(counts)


# --- name resolution ---------------------------------------------------------------

_resolver = None


def resolver():
    """(cik -> SEC insider node name, org_key -> best graph org name)."""
    global _resolver
    if _resolver is None:
        import sec_insiders as si
        merged, _ = si.load_all()
        by_cik = {}
        for (_, icik), r in merged.items():
            if r.get("issuer_name"):
                by_cik[icik.lstrip("0")] = r["issuer_name"]
        best = {}
        for e in json.load(gzip.open(SEARCH_INDEX, "rt", encoding="utf-8")):
            n = e["canonical"]
            if " (in " in n or re.search(r"\b(?:PAC|political action|committee|for congress|foundation)\b", n, re.I):
                continue
            k = org_key(n)
            if len(k) < 3:
                continue
            d = e.get("degree", 0)
            _degree[_ck(n)] = max(d, _degree.get(_ck(n), 0))
            if k not in best or d > best[k][1]:
                best[k] = (n, d)
        # an issuer (where its directors are) beats a namesake node; of several
        # issuers with the same key ("Target Corp" / "Target Group Inc"), the
        # best-connected one
        issuers = {}
        for cik, n in by_cik.items():
            k = org_key(n)
            if len(k) >= 3 and (k not in issuers or _degree.get(_ck(n), 0) > _degree.get(_ck(issuers[k]), 0)):
                issuers[k] = n
        for k, n in issuers.items():
            best[k] = (n, 10 ** 9)
        _resolver = (by_cik, {k: v[0] for k, v in best.items()})
    return _resolver


def filer_node(cik, company):
    by_cik, best = resolver()
    return by_cik.get(cik.lstrip("0")) or best.get(org_key(company)) or company


_degree = {}                  # graph merge key (build_scored_edges.canon_key) -> degree
ONE_WORD_MIN_DEGREE = 100     # "Apple", "Walmart" yes; "Compuware" (a Taiwanese supplier, not Compuware Corp) no

# Short names filings use for very large counterparties, which the suffix-
# stripping key can't reach ("Costco" vs "Costco Wholesale"). Values are
# looked up through the same resolver, so they land on the graph's node.
ALIASES = {
    "costco": "Costco Wholesale Corporation", "ford": "Ford Motor Company", "gm": "General Motors Company",
    "target": "Target Corporation", "tsmc": "Taiwan Semiconductor Manufacturing Company Ltd.",
    "foxconn": "Hon Hai Precision Industry Co., Ltd.", "samsung": "Samsung Electronics Co., Ltd.",
    "kroger": "The Kroger Co.", "cvs": "CVS Health Corporation", "walgreens": "Walgreens Boots Alliance, Inc.",
    "mckesson": "McKesson Corporation", "boeing": "The Boeing Company", "airbus": "Airbus SE",
    "dell": "Dell Technologies Inc.", "hp": "HP Inc.", "ibm": "International Business Machines Corporation",
    "intel": "Intel Corporation", "nvidia": "NVIDIA Corporation", "amd": "Advanced Micro Devices, Inc.",
    "apple": "Apple Inc.", "amazon": "Amazon.com, Inc.", "microsoft": "Microsoft Corporation",
    "meta": "Meta Platforms, Inc.", "google": "Alphabet Inc.", "alphabet": "Alphabet Inc.",
    "qualcomm": "Qualcomm Incorporated", "broadcom": "Broadcom Inc.", "cisco": "Cisco Systems, Inc.",
    "oracle": "Oracle Corporation", "verizon": "Verizon Communications Inc.", "att": "AT&T Inc.",
    "comcast": "Comcast Corporation", "lowes": "Lowe's Companies, Inc.", "homedepot": "The Home Depot, Inc.",
    "stellantis": "Stellantis N.V.", "toyota": "Toyota Motor Corporation", "honda": "Honda Motor Co., Ltd.",
    "tesla": "Tesla, Inc.", "caterpillar": "Caterpillar Inc.", "deere": "Deere & Company",
    "johndeere": "Deere & Company", "lockheed": "Lockheed Martin Corporation", "raytheon": "RTX Corporation",
    "rtx": "RTX Corporation", "pfizer": "Pfizer Inc.", "merck": "Merck & Co., Inc.", "cencora": "Cencora, Inc.",
    "amerisourcebergen": "Cencora, Inc.", "cardinal": "Cardinal Health, Inc.", "sysco": "Sysco Corporation",
    "pepsico": "PepsiCo, Inc.", "pepsi": "PepsiCo, Inc.", "cocacola": "The Coca-Cola Company",
    "nike": "NIKE, Inc.", "disney": "The Walt Disney Company", "chevron": "Chevron Corporation",
    "exxonmobil": "Exxon Mobil Corporation", "exxon": "Exxon Mobil Corporation", "shell": "Shell plc",
    "bp": "BP p.l.c.", "dod": "Department of Defense", "usgovernment": "US Government",
}


def _ck(name):
    """build_scored_edges.canon_key, minus the diacritic folding: the key the
    graph build merges node names on (so 'Apple Inc.' and 'Apple, Inc.' are one node)."""
    s = re.sub(r"[^\w\s]", "", (name or "").lower())
    return re.sub(r"\s+", " ", s).strip()


def counterparty_node(name, snippets=""):
    """-> (node name, matched) or (None, False) to drop it. A one-word name
    ("Apple", "Penn", "Oxford") is too ambiguous to stand alone: it is kept
    only when it matches a well-connected graph node and the filing doesn't
    define it as an abbreviation of something else."""
    _, best = resolver()
    k = org_key(name)
    defined = re.search(r"\(\s*(?:the\s+)?[\"“]" + re.escape(name) + r"[\"”]", snippets or "")
    if k in ALIASES and not defined:
        hit = best.get(org_key(ALIASES[k]))
        if hit:
            return hit, True
    hit = best.get(k)
    one_word = len(re.findall(r"[a-z0-9]+", CORP_SUFFIX.sub(" ", _norm(name)))) <= 1
    if one_word:
        if not hit or defined or _degree.get(_ck(hit), 0) < ONE_WORD_MIN_DEGREE:
            return None, False
    return (hit, True) if hit else (name, False)


def write_links(dbm, row, kept, snippets=""):
    acc, cik, company, filed, url, report_date = row
    me = filer_node(cik, company)
    n = 0
    for it in kept:
        other, matched = counterparty_node(it["name"], snippets)
        if not other or org_key(other) == org_key(me):
            continue
        ev = {"source": SOURCE, "filer": company, "filer_cik": cik, "accession": acc, "url": url,
              "filed": str(filed), "report_date": report_date, "disclosed_by": "customer" if it["role"] == "supplier"
              else "supplier", "counterparty_as_named": it["name"], "matched_graph_node": matched,
              "share_pct": it.get("share_pct"), "share_of": it.get("share_of") or None,
              "fiscal_year": it.get("fiscal_year") or None, "quote": it["quote"], "model": MODEL}
        if it["role"] == "customer":       # filer supplies the customer
            dbm.add_relationship(cik, me, "COMPANY", None, other, "COMPANY", RELATION, SOURCE, json.dumps(ev))
        else:                                # the supplier supplies the filer
            dbm.add_relationship(None, other, "COMPANY", cik, me, "COMPANY", RELATION, SOURCE, json.dumps(ev))
        n += 1
    return n


def tool_input(msg):
    return next((c.input for c in msg.content if getattr(c, "type", "") == "tool_use"), None)


def finish(cur, dbm, row, snippets, msg, cost):
    reply = tool_input(msg)
    try:
        kept, counts = validate(reply, row[2], snippets)
        n = write_links(dbm, row, kept, snippets) if kept else 0
    except Exception as e:
        log(f"finish: {row[0]}: {type(e).__name__}: {e}")
        n, counts = 0, {"error": 1}
    cur.execute("UPDATE tenk_filings SET stage='done', result=%s, n_links=%s, input_tokens=%s, output_tokens=%s, "
                "cost_usd=coalesce(cost_usd,0)+%s, updated_at=now() WHERE accession=%s",
                (json.dumps({"reply": reply, "counts": counts}), n,
                 msg.usage.input_tokens, msg.usage.output_tokens, cost, row[0]))
    return counts


def spend_state(db):
    cur = db.cursor()
    cur.execute("SELECT coalesce(sum(cost_usd),0) FROM tenk_filings")
    actual = float(cur.fetchone()[0])
    cur.execute("SELECT coalesce(sum(worst_case_usd),0) FROM tenk_batches WHERE status='in_progress'")
    return actual, float(cur.fetchone()[0])


def worst_case(snippets):
    est_in = int((len(SYSTEM_PROMPT) + len(snippets)) / 3.5 * 1.25) + 800
    return est_in * PRICE_IN_PER_TOK + MAX_OUT_TOKENS * PRICE_OUT_PER_TOK


ROW_SQL = "SELECT accession, cik, company, filed, url, report_date, snippets FROM tenk_filings "


def dbmanager():
    from src.data.db_manager import DBManager
    from src.config import DB_PATH
    return DBManager(DB_PATH)


def extract_sync(db, client, limit=50):
    cur = db.cursor()
    cur.execute(ROW_SQL + "WHERE stage='fetched' ORDER BY filed DESC, accession LIMIT %s", (limit,))
    rows = cur.fetchall()
    dbm = dbmanager()
    total = collections.Counter()
    for r in rows:
        actual, pending = spend_state(db)
        if actual + pending + worst_case(r[6]) > SPEND_CAP_USD:
            log(f"extract: STOP at the ${SPEND_CAP_USD:.0f} cap")
            break
        msg = client.messages.create(**request_params(r[2], r[6]))
        cost = msg.usage.input_tokens * PRICE_IN_PER_TOK + msg.usage.output_tokens * PRICE_OUT_PER_TOK
        total.update(finish(cur, dbm, r[:6], r[6], msg, cost))
        db.commit()
    dbm.close()
    log(f"extract (sync): {len(rows)} filings: {dict(total)}")
    return len(rows)


def submit(db, client):
    cur = db.cursor()
    cur.execute(ROW_SQL + "WHERE stage='fetched' ORDER BY filed DESC, accession LIMIT %s", (BATCH_SIZE,))
    rows = cur.fetchall()
    if not rows:
        return 0
    worst = sum(worst_case(r[6]) for r in rows) / 2
    actual, pending = spend_state(db)
    if actual + pending + worst > SPEND_CAP_USD:
        log(f"submit: STOP -- spent ${actual:.2f} + in flight ${pending:.2f} + ${worst:.2f} > ${SPEND_CAP_USD:.0f} cap")
        return -1
    ids = {f"r{i}": r[0] for i, r in enumerate(rows)}
    reqs = [{"custom_id": cid, "params": request_params(r[2], r[6])} for cid, r in zip(ids, rows)]
    import anthropic
    for attempt in range(5):
        try:
            batch = client.messages.batches.create(requests=reqs)
            break
        except anthropic.APIConnectionError as e:
            log(f"submit: connection error ({e}); retry {attempt + 1}/5")
            time.sleep(30 * (attempt + 1))
    else:
        return 0
    cur.execute("INSERT INTO tenk_batches (batch_id, n_requests, worst_case_usd) VALUES (%s,%s,%s)",
                (batch.id, len(reqs), worst))
    for cid, acc in ids.items():
        cur.execute("UPDATE tenk_filings SET stage='submitted', batch_id=%s, result=%s, updated_at=now() "
                    "WHERE accession=%s", (batch.id, json.dumps({"custom_id": cid}), acc))
    db.commit()
    log(f"submit: batch {batch.id}: {len(reqs)} filings (worst case ${worst:.2f})")
    return len(reqs)


def collect(db, client):
    cur = db.cursor()
    cur.execute("SELECT batch_id FROM tenk_batches WHERE status='in_progress' ORDER BY submitted_at")
    done = 0
    dbm = None
    for (bid,) in cur.fetchall():
        b = client.messages.batches.retrieve(bid)
        if b.processing_status != "ended":
            continue
        dbm = dbm or dbmanager()
        c2 = db.cursor()
        c2.execute(ROW_SQL.replace("snippets ", "snippets, result->>'custom_id' ") + "WHERE batch_id=%s", (bid,))
        rows = {r[7]: r for r in c2.fetchall()}
        results = list(client.messages.batches.results(bid))
        total = collections.Counter()
        for res in results:
            r = rows.get(res.custom_id)
            if not r:
                continue
            if res.result.type != "succeeded":
                c2.execute("UPDATE tenk_filings SET stage='fetched', batch_id=NULL WHERE accession=%s", (r[0],))
                continue
            msg = res.result.message
            cost = (msg.usage.input_tokens * PRICE_IN_PER_TOK + msg.usage.output_tokens * PRICE_OUT_PER_TOK) / 2
            total.update(finish(c2, dbm, r[:6], r[6], msg, cost))
            done += 1
        c2.execute("UPDATE tenk_batches SET status='ended' WHERE batch_id=%s", (bid,))
        db.commit()
        log(f"collect: batch {bid}: {dict(total)}; spent ${spend_state(db)[0]:.2f}")
    if dbm:
        dbm.close()
    return done


def summary(db):
    cur = db.cursor()
    cur.execute("SELECT stage, count(*) FROM tenk_filings GROUP BY 1 ORDER BY 2 DESC")
    print("stages:", cur.fetchall())
    cur.execute("SELECT count(*), count(DISTINCT source_name || '|' || target_name), "
                "count(*) FILTER (WHERE evidence::jsonb->>'matched_graph_node'='true') "
                "FROM relationships WHERE source_data=%s", (SOURCE,))
    print("links (rows, distinct pairs, counterparty matched to a graph node):", cur.fetchone())
    print("spent: $%.2f (in flight worst case $%.2f)" % spend_state(db))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["discover", "fetch", "extract", "run", "summary"])
    ap.add_argument("--quarters", nargs="*")
    ap.add_argument("--since", type=int)
    ap.add_argument("--limit", type=int, default=200)
    ap.add_argument("--sync", action="store_true")
    a = ap.parse_args()
    db = connect()
    ensure_tables(db)
    if a.cmd == "discover":
        discover(db, a.quarters or quarters_since(a.since or datetime.now().year))
    elif a.cmd == "fetch":
        fetch(db, a.limit)
    elif a.cmd == "extract":
        client = anthropic_client()
        if a.sync:
            extract_sync(db, client, a.limit)
        else:
            collect(db, client)
            submit(db, client)
    elif a.cmd == "run":
        client = anthropic_client()
        while True:
            fetched = fetch(db, 500)
            collect(db, client)
            stop = False
            while True:
                n = submit(db, client)
                if n == -1:
                    stop = True
                if n <= 0:
                    break
            cur = db.cursor()
            cur.execute("SELECT count(*) FROM tenk_filings WHERE stage IN ('found','fetched','submitted')")
            left = cur.fetchone()[0]
            if left == 0 or (stop and not fetched):
                collect(db, client)
                break
            if not fetched:
                time.sleep(120)
        summary(db)
    else:
        summary(db)


if __name__ == "__main__":
    main()
