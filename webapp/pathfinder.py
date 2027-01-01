"""Network Pathfinder — FastAPI backend.
Serves full-name search and shortest-path queries against the deduplicated social network."""
import os, pickle, json, sqlite3, hashlib, re, html, bisect, array, heapq, math
import asyncio
import concurrent.futures
import functools
import logging
import collections, gzip, secrets, threading, time
from pathlib import Path
from typing import List, Optional
from datetime import datetime, timedelta, timezone
import networkx as nx
import igraph as ig
from fastapi import FastAPI, Query, Request, UploadFile, File
from fastapi.responses import HTMLResponse, JSONResponse, FileResponse, RedirectResponse, PlainTextResponse, Response
from pydantic import BaseModel, Field, ConfigDict
import base64
import pysodium
try:
    from contact_psi import app as contact_psi_app
    from contact_psi import oprf as contact_psi_oprf
    from contact_psi import manifest as contact_psi_manifest
except ImportError:
    from webapp.contact_psi import app as contact_psi_app
    from webapp.contact_psi import oprf as contact_psi_oprf
    from webapp.contact_psi import manifest as contact_psi_manifest
try:
    from tester_operations import send_email
except ImportError:
    from webapp.tester_operations import send_email
try:
    import db
except ImportError:
    from webapp import db
try:
    import mentioned_with_fallback
except ImportError:
    from webapp import mentioned_with_fallback

app = FastAPI(title="Network Pathfinder", version="2.0.0", docs_url=None, redoc_url=None, openapi_url=None)
logger = logging.getLogger("pathfinder")
DATA_DIR = Path(__file__).parent / "data"

@app.middleware("http")
async def log_requests(request: Request, call_next):
    import time, uuid
    start_time = time.time()
    
    session_id = request.cookies.get("session_id")
    is_new_session = False
    if not session_id:
        session_id = str(uuid.uuid4())
        is_new_session = True
        
    request.state.session_id = session_id
    response = await call_next(request)
    
    if is_new_session:
        response.set_cookie(
            key="session_id",
            value=session_id,
            httponly=True,
            samesite="lax",
            max_age=3600 * 24 * 30  # 30 days
        )
        
    process_time = (time.time() - start_time) * 1000
    _log_performance_metrics(request.url.path, process_time, response.status_code)
    if process_time >= _SLOW_REQUEST_MS:
        # TIMING lines (2026-12-11) let the run logs show which screens are
        # slow. Route only (first 3 segments), never the query string.
        logger.warning("TIMING %s %d %d", _timing_route(request.url.path), process_time, response.status_code)
    _note_visit(request)

    # Log anonymous user behavior event (excluding health/debug/metrics paths,
    # and everything under the admin dashboard / debug tooling -- 2026-09-03:
    # a one-time purge found 70% of all logged events to that point were
    # Claude's own dev/admin-tool testing, not real visitors, precisely
    # because those surfaces were being logged like any other route. Excluded
    # here so the traffic numbers stay real-visitor-only going forward
    # instead of needing another purge later.
    path = request.url.path
    _is_dev_only_path = (
        path.startswith("/api/debug/") or path in ("/admin", "/analytics", "/api/analytics")
        or path.startswith("/api/service/")
    )
    if path not in ["/health", "/ready", "/metrics", "/meminfo", "/debug", "/loadgraph"] and not _is_dev_only_path:
        _log_anonymous_event(session_id, "request", {
            "method": request.method,
            "path": path,
            "query_params": dict(request.query_params)
        })

    return response


# Only serve the real site names. Cloudflare Access (the approval gate) only
# covers sixdegrees.net and hooconnex.com, so the DigitalOcean default address
# (graphapp-*.ondigitalocean.app) served the whole site -- search, /debug,
# /meminfo -- to anyone (found 2026-11-06, fixed 2026-11-09). DO's edge
# refuses a forged Host for this app's custom domains (tested: 403), so
# checking Host here is enough. /health stays open for platform checks.
_LOCAL_HOSTS = {"localhost", "127.0.0.1", "testserver"}


def _allowed_hosts() -> set:
    extra = os.environ.get("APP_ALLOWED_HOSTS", "sixdegrees.net,www.sixdegrees.net")
    return ({h.strip().lower() for h in extra.split(",") if h.strip()}
            | _HOOCONNEX_HOSTS | _LOCAL_HOSTS)


# --- Open hooconnex: guests (2026-12-30, Builders program step 0) -------------
# hooconnex.com no longer needs an account to search and find paths. Guests
# (no valid Access sign-in) may use only the routes below; everything else
# answers 401, or sends a browser to /signin. Default-deny, so a new route is
# members-only unless it is added here on purpose. sixdegrees.net is
# unchanged: Cloudflare Access still covers all of it.
_GUEST_OPEN_EXACT = {
    "/", "/welcome", "/terms", "/faq", "/signin", "/health", "/ready", "/favicon.ico",
    "/demo", "/request-access", "/contact-psi.js",   # page script, no data
    "/api/search", "/api/path", "/api/entity", "/api/entity/news", "/api/evidence",
    "/api/relation-info", "/api/category-info", "/api/methodology", "/api/crawlie", "/api/human",
    "/api/human/status",
    # Builders page + anonymous contact matching (2026-12-31): the contact list
    # stays in the browser; oprf-eval needs the bot check and a per-network cap
    "/builders", "/builders/waitlist",
    "/api/contacts/manifest-meta", "/api/contacts/quota", "/api/contacts/oprf-eval",
    "/api/contacts/manifest-fuzzy",
}
_GUEST_OPEN_PREFIXES = ("/demo/", "/api/demo/", "/request-access/", "/builders/",
                        "/api/contacts/manifest-exact/",
                        "/api/internal/user-links")   # token-checked sync endpoints


def _guest_path_open(path: str) -> bool:
    return path in _GUEST_OPEN_EXACT or path.startswith(_GUEST_OPEN_PREFIXES)


def _is_guest(request: Optional[Request]) -> bool:
    """A visitor to hooconnex with no valid sign-in."""
    return _is_hooconnex(request) and not _request_user_email(request)


@app.middleware("http")
async def hooconnex_guest_gate(request: Request, call_next):
    path = request.url.path
    if (_is_hooconnex(request) and not _guest_path_open(path) and not _request_user_email(request)
            and not (_builder_path(path) and _builder_email(request))):   # builders: link-adding only
        if request.method == "GET" and "text/html" in (request.headers.get("accept") or ""):
            from urllib.parse import quote
            return RedirectResponse("/signin?next=" + quote(path, safe="/"), status_code=302)
        return JSONResponse(status_code=401, content={"error": "sign_in_required"})
    return await call_next(request)


@app.middleware("http")
async def only_known_hosts(request: Request, call_next):
    host = (request.headers.get("host") or "").split(":")[0].strip().lower()
    if request.url.path not in ("/health", "/ready") and host not in _allowed_hosts():
        return PlainTextResponse("Not found", status_code=404)
    return await call_next(request)

try:
    from link_scoring import (CATEGORY_PROB as _CATEGORY_PROB, CATEGORY_DESC as _CATEGORY_DESC,
                              METHODOLOGY as _METHODOLOGY, path_probability as _path_probability,
                              path_probability_guided as _path_probability_guided,
                              FORWARD_PROB as _FORWARD_PROB)
except ImportError:
    from webapp.link_scoring import (CATEGORY_PROB as _CATEGORY_PROB, CATEGORY_DESC as _CATEGORY_DESC,
                                     METHODOLOGY as _METHODOLOGY, path_probability as _path_probability,
                                     path_probability_guided as _path_probability_guided,
                                     FORWARD_PROB as _FORWARD_PROB)

try:
    from database import init_db as init_submission_db, init_ops_db, init_legal_compliance_db, init_mentioned_with_cache_db, DB_PATH as SUBMISSIONS_DB_PATH
    from test_department import (
        add_feedback as td_add_feedback,
        add_note as td_add_note,
        get_tester_snapshot as td_get_tester_snapshot,
        list_attention_queue as td_list_attention_queue,
        record_invitation as td_record_invitation,
        record_usage_event as td_record_usage_event,
        classify_feedback as td_classify_feedback,
        CASE_OPEN_CATEGORIES as TD_CASE_OPEN_CATEGORIES,
    )
    from bineval_diagnostic import generate_feedback_diagnosis_prompt
except ImportError:
    from webapp.database import init_db as init_submission_db, init_ops_db, init_legal_compliance_db, init_mentioned_with_cache_db, DB_PATH as SUBMISSIONS_DB_PATH
    from webapp.test_department import (
        add_feedback as td_add_feedback,
        add_note as td_add_note,
        get_tester_snapshot as td_get_tester_snapshot,
        list_attention_queue as td_list_attention_queue,
        record_invitation as td_record_invitation,
        record_usage_event as td_record_usage_event,
        classify_feedback as td_classify_feedback,
        CASE_OPEN_CATEGORIES as TD_CASE_OPEN_CATEGORIES,
    )
    from webapp.bineval_diagnostic import generate_feedback_diagnosis_prompt

_graph: Optional[nx.Graph] = None
_search_index = None
_search_index_meta = None  # [(canon_lower, parts, is_person), ...], same order/length as _search_index -- kept separate so these internal fields never leak into /api/search's JSON response (which returns _search_index entries directly)
# Fast-path lookup structures for _find_entry() -- see its docstring for why.
_search_exact_index = None  # canon_lower -> [entry_idx, ...]
_search_canon_keys = None   # sorted list of canon_lower strings, parallel to _search_canon_refs
_search_canon_refs = None   # entry_idx for each _search_canon_keys[i]
_search_token_keys = None   # sorted list of individual name tokens
_search_token_refs = None   # entry_idx for each _search_token_keys[i]
_canonical_map = None
_labels = None
_deceased = None  # {lowercase name: death date} -- Wikidata P570, authoritative
_graph_load_error = None  # set if the startup background warm-up load raised
_path_process_pool = None  # ProcessPoolExecutor for CPU-bound pathfinding, created only after
                           # the graph is loaded (see _warm_up_graph()) so forked workers inherit
                           # it via copy-on-write instead of reloading it themselves
_crawlie_facts = None  # {"generated_at", "facts": [...]}, from build_crawlie_facts.py
_group_rankings = None  # [{"name","category","member_count","external_neighbor_count","pagerank","percentile","members"}, ...]


def _graph_backend_ready():
    """Whether the active _PATHFINDER_BACKEND's graph is loaded and
    _find_path_dispatch() can serve a request without triggering a
    synchronous load first. DigitalOcean App Platform has a hard 100s
    request timeout that can't be raised -- loading ~15M edges takes well
    over that (measured ~90-135s depending on backend), so the graph load
    must happen in a background task at startup (see _warm_up_graph()),
    never inline inside a request. pgrouting doesn't hold graph state in
    this process, so it's always "ready" from this process's perspective."""
    if _PATHFINDER_BACKEND == "pgrouting":
        return True
    if _PATHFINDER_BACKEND == "igraph":
        return _igraph_graph is not None
    return _graph is not None

def _load_deceased():
    """Load authoritative date-of-death info (Wikidata P570) for known people."""
    global _deceased
    if _deceased is not None:
        return _deceased
    _deceased = {}
    dpath = DATA_DIR / "deceased.json"
    if dpath.exists():
        try:
            with open(dpath, "r", encoding="utf-8") as f:
                _deceased = {k.lower(): v for k, v in json.load(f).items()}
        except Exception:
            _deceased = {}
    return _deceased


def _load_crawlie_facts():
    """Load homepage ticker factoids (build_crawlie_facts.py output). Cheap,
    small file -- loaded once per process like _load_deceased()."""
    global _crawlie_facts
    if _crawlie_facts is not None:
        return _crawlie_facts
    _crawlie_facts = {"generated_at": None, "facts": []}
    fpath = DATA_DIR / "crawlie_facts.json.gz"
    if fpath.exists():
        try:
            import gzip
            with gzip.open(fpath, "rt", encoding="utf-8") as f:
                _crawlie_facts = json.load(f)
        except Exception:
            _crawlie_facts = {"generated_at": None, "facts": []}
    return _crawlie_facts


def _load_group_rankings():
    """Load group PageRank data (build_group_rankings.py output). Cheap,
    small file -- loaded once per process like _load_crawlie_facts()."""
    global _group_rankings
    if _group_rankings is not None:
        return _group_rankings
    _group_rankings = []
    fpath = DATA_DIR / "group_rankings.json.gz"
    if fpath.exists():
        try:
            import gzip
            with gzip.open(fpath, "rt", encoding="utf-8") as f:
                _group_rankings = json.load(f)
        except Exception:
            _group_rankings = []
    return _group_rankings


def _load_user_submitted_facts():
    """Live-appended Q&A worker answers (see _qa_worker_tick()) -- a plain
    (not gzipped) JSON file since it's written incrementally, one answer at a
    time, rather than rebuilt wholesale like crawlie_facts.json.gz. Read
    fresh every call (not cached) since it can change between nightly
    rebuilds -- it's small (capped at a few hundred short sentences) so this
    is cheap."""
    fpath = DATA_DIR / "user_submitted_facts.json"
    if not fpath.exists():
        return []
    try:
        with open(fpath, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return []


def _append_user_submitted_fact(sentence: str):
    facts = _load_user_submitted_facts()
    facts.append({"sentence": sentence, "answered_at": datetime.now(timezone.utc).isoformat()})
    # Unbounded growth would eventually bloat /api/crawlie's response and the
    # ticker's in-memory array; cap to the most recent N, same order of
    # magnitude as the nightly-generated fact count.
    facts = facts[-200:]
    fpath = DATA_DIR / "user_submitted_facts.json"
    tmp = fpath.with_suffix(".json.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(facts, f, ensure_ascii=False)
    os.replace(tmp, fpath)


_search_blob = _search_blob_starts = None            # see _load_search()
_alias_blob = _alias_blob_starts = _alias_blob_owner = None


def _line_starts(lines):
    """Offsets where each line begins in "\\n".join(lines)."""
    starts, pos = array.array("q"), 0
    for s in lines:
        starts.append(pos)
        pos += len(s) + 1
    return starts


def _blob_lines_containing(blob, starts, q):
    """Indices of the lines of blob (a "\\n"-joined list) that contain q."""
    hits = []
    pos = blob.find(q)
    while pos != -1:
        line = bisect.bisect_right(starts, pos) - 1
        hits.append(line)
        nxt = starts[line + 1] if line + 1 < len(starts) else len(blob)
        pos = blob.find(q, nxt)     # one hit per line is enough
    return hits


_search_load_lock = threading.Lock()


def _load_search():
    """Load just the search index — fast, independent of graph. Locked
    because /api/search runs in worker threads: a second caller waits for
    the index instead of seeing it half-built."""
    with _search_load_lock:
        _load_search_unlocked()


def _load_search_unlocked():
    global _search_index, _search_index_meta, _canonical_map, _labels
    global _search_exact_index, _search_canon_keys, _search_canon_refs, _search_token_keys, _search_token_refs
    spath = DATA_DIR / "search_index.json.gz"
    if _search_index is None and spath.exists():
        import gzip
        with gzip.open(spath, "rt", encoding="utf-8") as f:
            loaded = json.load(f)
        # Drop known unresolved-ID placeholder entries once, here, rather
        # than checking on every _find_entry() call: with ~1.8M entries,
        # an extra per-entry regex check on every search request roughly
        # doubled an already too-slow linear scan (measured: 3.92s -> 7.53s
        # for a single query) -- the scan itself being >2s is a pre-existing
        # issue from the index's daily growth, unrelated to this filter,
        # but there's no reason to also pay the filtering cost on every
        # request when it only needs to happen once per process lifetime.
        _search_index = [e for e in loaded if not _is_placeholder_entity(e.get("canonical", ""))]
        # Precompute per-entry derived fields once here rather than in
        # _find_entry() (called on every keystroke) -- same reasoning as the
        # placeholder filter above. _looks_like_person() in particular does a
        # regex search + digit scan per candidate; doing that on every
        # request for a chunk of ~765K entries measurably added to an
        # already-slow (2-3s) linear scan. Pure caching, no ranking change.
        # Kept in a separate parallel list (_search_index_meta), not stored
        # on the entry dicts themselves -- /api/search returns _search_index
        # entries directly, and anything added to them gets serialized into
        # the JSON response.
        _search_index_meta = []
        for e in _search_index:
            canon = e["canonical"]
            canon_lower = canon.lower()
            _search_index_meta.append((canon_lower, canon_lower.split(), _looks_like_person(canon)))
        # Fast-path indexes for _find_entry(): an exact-match dict plus two
        # (sorted-keys, parallel entry-index-refs) pairs so a prefix lookup
        # is a bisect binary search instead of scanning every one of ~774K
        # entries -- see _find_entry()'s docstring for the full design and
        # why it's provably safe to skip the slow fallback scan once the
        # fast path alone has found a full page of results.
        _search_exact_index = {}
        canon_pairs = []
        token_pairs = []
        for i, (canon_lower, parts, _is_p) in enumerate(_search_index_meta):
            _search_exact_index.setdefault(canon_lower, []).append(i)
            canon_pairs.append((canon_lower, i))
            for t in set(parts):
                token_pairs.append((t, i))
        canon_pairs.sort()
        token_pairs.sort()
        _search_canon_keys = [k for k, _ in canon_pairs]
        _search_canon_refs = [i for _, i in canon_pairs]
        _search_token_keys = [k for k, _ in token_pairs]
        _search_token_refs = [i for _, i in token_pairs]
        # Substring blobs for the slow-path tiers (2026-10-18): every lowercase
        # name (and alias) joined by "\n" so a substring test is one C-speed
        # str.find over the blob instead of a Python loop over 3.2M entries.
        global _search_blob, _search_blob_starts, _alias_blob, _alias_blob_starts, _alias_blob_owner
        _search_blob = "\n".join(m[0] for m in _search_index_meta)
        _search_blob_starts = _line_starts(m[0] for m in _search_index_meta)
        alias_lines, owners = [], array.array("q")
        for i, e in enumerate(_search_index):
            for a in e.get("aliases", ()):
                alias_lines.append(a.lower())
                owners.append(i)
        _alias_blob = "\n".join(alias_lines)
        _alias_blob_starts = _line_starts(alias_lines)
        _alias_blob_owner = owners
    cpath = DATA_DIR / "canonical_map.json"
    if _canonical_map is None and cpath.exists():
        with open(cpath, "r", encoding="utf-8") as f:
            _canonical_map = json.load(f)
    lpath = DATA_DIR / "labels.json"
    if _labels is None and lpath.exists():
        with open(lpath, "r", encoding="utf-8") as f:
            _labels = json.load(f)

def _load_graph():
    """Load the scored NetworkX graph. Each edge carries:
       prob  (P would take a call), weight (-log prob, for shortest path),
       cats  (contributing relationship categories).

       Graph data may be split into shards (graph_scored_000.json.gz, ...) to
       stay under GitHub's 100MB per-file limit. Each shard is self-contained
       with its own LOCAL node indices, but reuses the same canonical
       name strings for any node -- since the graph is keyed by node name,
       adding all shards into one nx.Graph unions them by name automatically,
       with no separate index-remapping step needed."""
    global _graph
    if _graph is not None:
        return
    import gzip, math
    shard_paths = sorted(DATA_DIR.glob("graph_scored_[0-9][0-9][0-9].json.gz"))
    spath = DATA_DIR / "graph_scored.json.gz"
    epath = DATA_DIR / "graph_edges.json.gz"
    if shard_paths:
        _fwd_penalty = -math.log(_FORWARD_PROB) if _FORWARD_PROB > 0 else 0.0
        g = nx.Graph()
        for shard_path in shard_paths:
            with gzip.open(shard_path, "rt", encoding="utf-8") as f:
                ed = json.load(f)
            nodes = ed["nodes"]
            edge_list = ed["edges"]
            ed = None
            g.add_nodes_from(nodes)
            for u, v, prob, cats in edge_list:
                p = prob if prob > 1e-9 else 1e-9
                g.add_edge(nodes[u], nodes[v], prob=prob,
                           weight=-math.log(p) + _fwd_penalty, cats=cats)
            edge_list = None
        _graph = g
    elif spath.exists():
        with gzip.open(spath, "rt", encoding="utf-8") as f:
            ed = json.load(f)
        nodes = ed["nodes"]
        edge_list = ed["edges"]
        ed = None
        g = nx.Graph()
        g.add_nodes_from(nodes)
        n_edges = len(edge_list)
        # Edge weight = -log(prob) + forwarding penalty -log(FORWARD_PROB).
        # This makes shortest-path (Dijkstra / shortest_simple_paths) rank by the
        # TRUE combined probability product(edge probs) * FORWARD_PROB^(hops-1):
        # the per-edge forwarding penalty differs from the (hops-1) form by a single
        # constant identical for every path, so ranking is exact while shorter paths
        # are correctly favored over long ones.
        _fwd_penalty = -math.log(_FORWARD_PROB) if _FORWARD_PROB > 0 else 0.0
        for idx in range(n_edges):
            u, v, prob, cats = edge_list[idx]
            p = prob if prob > 1e-9 else 1e-9
            g.add_edge(nodes[u], nodes[v], prob=prob,
                       weight=-math.log(p) + _fwd_penalty, cats=cats)
            edge_list[idx] = None
        edge_list = None
        _graph = g
    elif epath.exists():
        # Fallback: legacy unscored edge list
        with gzip.open(epath, "rt", encoding="utf-8") as f:
            ed = json.load(f)
        nodes = ed["nodes"]
        edge_list = ed["edges"]
        ed = None
        g = nx.Graph()
        g.add_nodes_from(nodes)
        for idx in range(len(edge_list)):
            u, v, r = edge_list[idx]
            g.add_edge(nodes[u], nodes[v], relation=r, prob=0.5, weight=0.693, cats=[])
            edge_list[idx] = None
        edge_list = None
        _graph = g
    else:
        _graph = nx.Graph()

def load_data():
    _load_search()
    _load_graph()

def _create_path_process_pool():
    """Create the pathfinding process pool. MUST be called after the graph
    is loaded into this (parent) process's memory -- pool workers are
    forked (Linux default start method), which copies the parent's memory
    via copy-on-write at fork time. Forking before the graph loads would
    give each worker an empty graph with no way to populate it (workers
    only ever call _find_path_dispatch(), never the loader).

    Why a process pool and not a thread pool: /api/path's k-shortest-paths
    call is CPU-bound (igraph's C extension) but never releases the GIL for
    its duration -- confirmed by a live diagnostic (2026-09-18): 4 requests
    fired concurrently at production all showed the SAME pid, executing
    back-to-back (elapsed times summed to ~wall clock, zero overlap) even
    though the container has 4 dedicated vCPUs. A thread pool doesn't fix
    this (still one GIL); separate processes each get their own
    interpreter/GIL and can genuinely run in parallel across cores."""
    global _path_process_pool
    import concurrent.futures
    import multiprocessing
    ctx = multiprocessing.get_context("fork")
    # 2 workers since 2026-11-30 (was 4): each forked worker can end up with
    # private copies of shared pages, and traffic is ~125 requests a day
    pool = concurrent.futures.ProcessPoolExecutor(max_workers=2, mp_context=ctx)
    # Fork both workers now, not on the first path request: with "fork",
    # Python 3.12 launches every worker on the first submit, and until
    # 2026-11-29 that was whichever visitor searched first, by which time the
    # parent had grown (detail tables etc.) and the workers inherited it.
    pool.submit(int).result()
    _path_process_pool = pool   # only once the workers exist
    logger.warning("path process pool created (2 workers, fork)")


def _prebuild_path_lookups():
    """Build in the parent, before the fork, every lazy table a path search
    reads, so the workers share them instead of each building its own.
    Until 2026-11-29 each worker built them on its first search: the 3.7M-name
    node lookup, and the SCI map, a loop over all 1.8M search-index entries.
    Under fork that loop also bumps the refcount of every entry, so each
    worker privately copied the whole search index (~3 GB per worker on
    prod). Three demo searches in a row then went past the 16 GB container
    and the kernel killed the app (exit 128, the 504s on 2026-11-29)."""
    _load_node_lookup()
    _load_deceased()
    _get_node_sci("")


_app_started_at = None
_MEM_PLAN_MB = int(os.environ.get("MEM_PLAN_MB", "16384"))


async def _memory_log_loop():
    """MEM line every 5 minutes (2026-12-11): container use vs limit, the
    app and the forked path workers. An unexplained restart on 2026-12-11
    left no trace; the 2026-11-29 ones were out-of-memory kills."""
    import asyncio
    while True:
        try:
            m = _memory_snapshot()
            if m:
                procs = m.get("processes") or []
                used, lim = m.get("cgroup_used_mb"), m.get("cgroup_limit_mb")
                # DO's cgroup reports no real limit (2026-12-11: 8 EB), so
                # measure against the plan's size: apps-d-4vcpu-16gb.
                if not lim or lim > _MEM_PLAN_MB:
                    lim = _MEM_PLAN_MB
                pct = round(100 * used / lim) if used and lim else None
                # per-process Pss/RSS read as 0 on DO; only count the workers
                logger.warning("MEM used=%s limit=%s pct=%s workers=%d", used, lim, pct,
                               sum(1 for p in procs if p.get("role") == "child"))
        except Exception:
            logger.exception("memory log failed")
        await asyncio.sleep(300)


async def _warm_up_graph():
    """Loads the active backend's graph in a background task, kicked off
    from startup() rather than run inline there -- run_in_executor offloads
    the blocking load to a thread so it doesn't stall the event loop (and
    therefore /health and every other route) for the ~90-135s a cold load
    takes. Still not instant, but it means real traffic only has to wait
    out this window on the rare request that lands during it (see
    _graph_backend_ready() in the /api/path route) instead of every cold
    boot paying it inline on whichever request happens to arrive first."""
    global _graph_load_error
    import asyncio
    loop = asyncio.get_event_loop()
    # Search index first (2026-12-04): it used to load inline in startup(),
    # but at ~90s it kept uvicorn from opening port 8000, so DO's readiness
    # check failed and the 2 and 4 Dec deploys were rolled back. Loading it
    # here lets the port open at once. It still loads before the graph and
    # before the path workers fork, so they share it as before. A request
    # that needs it meanwhile waits on _search_load_lock (see _load_search()).
    try:
        await loop.run_in_executor(None, _load_search)
    except Exception:
        logger.exception("background search index load failed")
    _freeze_loaded_data()
    try:
        if _PATHFINDER_BACKEND == "igraph":
            await loop.run_in_executor(None, _load_igraph)
            await loop.run_in_executor(None, _prebuild_path_lookups)
        elif _PATHFINDER_BACKEND == "pgrouting":
            pass  # graph lives in Postgres; nothing to warm up in-process
        else:
            await loop.run_in_executor(None, _load_graph)
    except Exception:
        logger.exception("background graph warm-up failed")
        _graph_load_error = "graph warm-up failed (see server logs)"
    await loop.run_in_executor(None, _load_detail_tables)
    _freeze_loaded_data()
    # Fork the path workers last (2026-11-30): pages the parent writes after
    # the fork are copied once per worker, so loading the detail tables
    # after forking cost ~1 GB. The workers never touch the detail store's
    # SQLite connection (path search reads only the graph and lookups).
    # Until the pool exists, path requests run inline (see the routes).
    if _PATHFINDER_BACKEND == "igraph" and _graph_load_error is None:
        try:
            _create_path_process_pool()
        except Exception:
            logger.exception("path process pool failed to start; path searches run inline")
    if _app_started_at is not None:
        import time
        logger.warning("READY graph loaded %ds after start", time.time() - _app_started_at)


def _freeze_loaded_data():
    """Move everything loaded so far (search index, graph: millions of
    long-lived dicts and lists) out of the garbage collector's view. Without
    this, each full collection walked all of it -- measured at 5.9 s on the
    search index alone (2026-11-21), a pause that froze every request,
    autocomplete included. The data is never freed while the app runs, so
    nothing is lost."""
    import gc
    gc.freeze()


@app.on_event("startup")
async def startup():
    """Keep this fast: uvicorn opens the port only after it returns, and DO
    fails the deploy if the port isn't open in time. The search index and
    graph load in a background task (_warm_up_graph()); /ready reports
    when they're done."""
    init_submission_db(str(DATA_DIR / "test_department.db"))
    init_ops_db(str(DATA_DIR / "ops_metrics.db"))
    init_legal_compliance_db(str(DATA_DIR / "legal_compliance.db"))
    init_mentioned_with_cache_db(str(DATA_DIR / "mentioned_with_cache.db"))
    import asyncio
    global _app_started_at
    import time
    _app_started_at = time.time()
    asyncio.create_task(_warm_up_graph())
    asyncio.create_task(_memory_log_loop())
    asyncio.create_task(_qa_worker_loop())
    # Configure the encrypted, prefix-sharded manifest only when production
    # secrets and the generated shard directory are present. Never log or
    # return the server secret. The server never loads shard contents into
    # memory -- lookups happen entirely client-side after it fetches only
    # the shard(s) it needs; the server's role is limited to the blind OPRF
    # evaluation and serving static shard files.
    secret_b64 = os.environ.get("CONTACT_PSI_SERVER_SECRET")
    manifest_dir = DATA_DIR / "contact_psi_manifest"
    if secret_b64 and manifest_dir.is_dir():
        try:
            secret = base64.b64decode(secret_b64, validate=True)
            version = int(os.environ.get("CONTACT_PSI_KEY_VERSION", "1"))
            exact_parts = [manifest_dir / contact_psi_manifest.exact_filename(i)
                           for i in range(contact_psi_manifest.EXACT_PARTS)]
            if all(p.exists() for p in exact_parts):
                # compact format 2 (2026-11-15): the exact tier is downloaded
                # whole by every browser; fuzzy shards only for small uploads
                fuzzy = sorted(manifest_dir.glob("contact_psi_fuzzy_*.bin"))
                digest = hashlib.sha256()
                for p in exact_parts + fuzzy:
                    st = p.stat()
                    digest.update(f"{p.name}:{st.st_size}:{int(st.st_mtime)}".encode())
                v = digest.hexdigest()[:16]
                contact_psi_app.configure(secret, version, None, {
                    "key_version": version, "format": 2,
                    "exact_urls": [f"/api/contacts/manifest-exact/{i}?v={v}" for i in range(len(exact_parts))],
                    "exact_bytes": sum(p.stat().st_size for p in exact_parts),
                    "exact_prefix_bytes": contact_psi_manifest.COMPACT_PREFIX_BYTES,
                    "tag_bytes": contact_psi_manifest.COMPACT_TAG_BYTES,
                    "fuzzy_batch_url": "/api/contacts/manifest-fuzzy",
                    "fuzzy_batch_max": FUZZY_SHARD_BATCH_MAX,
                    "fuzzy_max_contacts": PSI_FUZZY_MAX_CONTACTS,
                    "fuzzy_min_shards": PSI_FUZZY_MIN_SHARDS,
                    "manifest_digest": digest.hexdigest(),
                    "built_at": datetime.now(timezone.utc).isoformat(),
                })
                return
            shard_files = sorted(manifest_dir.glob("contact_psi_manifest_*.json.gz"))
            if not shard_files:
                raise ValueError("no manifest shards found")
            # Cache-busting signal only (client uses this to decide whether
            # its cached shard downloads are stale) -- name + size + mtime
            # is enough to detect a rebuilt manifest without reading and
            # hashing the full ~650MB of shard content on every process
            # startup, which measurably slowed cold start (confirmed: ~9s
            # added per boot) and risks tripping health-check timeouts.
            digest = hashlib.sha256()
            for shard_path in shard_files:
                stat = shard_path.stat()
                digest.update(f"{shard_path.name}:{stat.st_size}:{int(stat.st_mtime)}".encode())
            contact_psi_app.configure(secret, version, None, {
                "key_version": version,
                "sharded": True,
                "shard_hex_chars": contact_psi_manifest.SHARD_HEX_CHARS,
                "manifest_shard_url_template": "/api/contacts/manifest-shard/{shard}",
                "manifest_shards_batch_url": "/api/contacts/manifest-shards",
                "manifest_shards_batch_max": MANIFEST_SHARD_BATCH_MAX,
                "num_shards": len(shard_files),
                "manifest_digest": digest.hexdigest(),
                "built_at": datetime.now(timezone.utc).isoformat(),
            })
        except Exception:
            # An unavailable/malformed optional artifact should not prevent
            # the graph search application from starting.
            pass

@app.get("/meminfo")
async def meminfo():
    import os
    info = {}
    try:
        # Read cgroup memory limit (what the container actually has)
        for path in ["/sys/fs/cgroup/memory.max", "/sys/fs/cgroup/memory/memory.limit_in_bytes"]:
            if os.path.exists(path):
                with open(path) as f:
                    info["cgroup_limit"] = f.read().strip()
                break
        with open("/proc/meminfo") as f:
            for line in f:
                if line.startswith("MemTotal") or line.startswith("MemAvailable"):
                    info[line.split(":")[0]] = line.split(":")[1].strip()
    except Exception:
        logger.exception("meminfo failed")
        info["error"] = "failed to read memory info (see server logs)"
    return info

@app.get("/loadgraph")
async def loadgraph():
    """Manually trigger graph load with memory tracking."""
    import os
    steps = []
    def mem():
        try:
            with open(f"/proc/self/status") as f:
                for line in f:
                    if line.startswith("VmRSS"):
                        return line.split(":")[1].strip()
        except: return "?"
    steps.append(f"start: {mem()}")
    try:
        _load_graph()
        steps.append(f"after load: {mem()}")
        steps.append(f"nodes: {len(_graph.nodes())}, edges: {len(_graph.edges())}")
    except Exception:
        logger.exception("loadgraph failed")
        steps.append("ERROR: graph load failed (see server logs)")
    return {"steps": steps}

@app.get("/health")
async def health():
    return {"ok": True}


@app.get("/ready")
async def ready():
    """200 once the search index and graph are loaded, 503 while they're
    still warming up. Usable as an HTTP readiness check, or by testers and
    monitors to tell a cold start from an outage."""
    search_ok = _search_index is not None
    graph_ok = _graph_backend_ready()
    body = {"ready": search_ok and graph_ok, "search_index": search_ok, "graph": graph_ok}
    if _graph_load_error:
        body["error"] = _graph_load_error
    return JSONResponse(status_code=200 if body["ready"] else 503, content=body)

@app.get("/debug")
async def debug():
    import os
    err = None
    try:
        _load_search()
    except Exception:
        logger.exception("debug: _load_search failed")
        err = "search index load failed (see server logs)"
    info = {"data_dir": str(DATA_DIR), "exists": DATA_DIR.exists(), "files": {}}
    if err:
        info["load_error"] = err
    if DATA_DIR.exists():
        for f in os.listdir(DATA_DIR):
            fp = DATA_DIR / f
            info["files"][f] = os.path.getsize(fp) if fp.is_file() else "dir"
    info["search_index_loaded"] = len(_search_index) if _search_index else 0
    info["pathfinder_backend"] = _PATHFINDER_BACKEND
    info["graph_loaded"] = len(_graph.nodes()) if (_graph is not None and hasattr(_graph, "nodes")) else 0
    info["igraph_loaded"] = _igraph_graph.vcount() if _igraph_graph is not None else 0
    return info


def _test_department_db_path() -> str:
    return str(DATA_DIR / "test_department.db")


# Cloudflare Access is configured to forward Cf-Access-Jwt-Assertion on every
# request to this app, but NOT the Cf-Access-Authenticated-User-Email
# convenience header (confirmed live via a temporary header-echo diagnostic --
# only the JWT assertion arrives). Verify the JWT's signature against
# Cloudflare's published JWKS and read the email claim from it directly,
# rather than depending on a convenience header this deployment doesn't send.
_CF_ACCESS_TEAM_DOMAIN = os.environ.get("CF_ACCESS_TEAM_DOMAIN", "frosty-dream-d462.cloudflareaccess.com")
_CF_ACCESS_CERTS_URL = f"https://{_CF_ACCESS_TEAM_DOMAIN}/cdn-cgi/access/certs"
# Application Audience (AUD) tag of the sixdegrees.net Access app -- a JWT
# the team domain issued for any OTHER Access app must not be accepted here.
_CF_ACCESS_AUD = os.environ.get("CF_ACCESS_AUD", "26727a4eee1dea152c19a69b2f77c71f6aec573cb632c35be84f965022b5ec91")
# plus the hooconnex.com Access app's AUD (2026-10-28), comma-separated if more
_CF_ACCESS_AUDS = {a.strip() for a in [_CF_ACCESS_AUD] + os.environ.get("CF_ACCESS_AUD_EXTRA", "").split(",") if a.strip()}
_CF_ACCESS_JWKS_TTL_SECONDS = 3600
_cf_access_jwks_cache = {"keys": {}, "fetched_at": 0.0}

def _cf_access_public_key(kid: str):
    now = datetime.now(timezone.utc).timestamp()
    if not kid or now - _cf_access_jwks_cache["fetched_at"] > _CF_ACCESS_JWKS_TTL_SECONDS or kid not in _cf_access_jwks_cache["keys"]:
        import requests
        from cryptography.hazmat.primitives.asymmetric import rsa
        resp = requests.get(_CF_ACCESS_CERTS_URL, timeout=5)
        resp.raise_for_status()
        keys = {}
        for jwk in resp.json().get("keys", []):
            pad = lambda s: s + "=" * (-len(s) % 4)
            n = int.from_bytes(base64.urlsafe_b64decode(pad(jwk["n"])), "big")
            e = int.from_bytes(base64.urlsafe_b64decode(pad(jwk["e"])), "big")
            keys[jwk["kid"]] = rsa.RSAPublicNumbers(e, n).public_key()
        _cf_access_jwks_cache["keys"] = keys
        _cf_access_jwks_cache["fetched_at"] = now
    return _cf_access_jwks_cache["keys"].get(kid)

def _verify_cf_access_jwt_email(assertion: str) -> Optional[str]:
    try:
        from cryptography.hazmat.primitives.asymmetric import padding
        from cryptography.hazmat.primitives import hashes
        from cryptography.exceptions import InvalidSignature
        header_b64, payload_b64, sig_b64 = assertion.split(".")
        pad = lambda s: s + "=" * (-len(s) % 4)
        header = json.loads(base64.urlsafe_b64decode(pad(header_b64)))
        payload = json.loads(base64.urlsafe_b64decode(pad(payload_b64)))
        signature = base64.urlsafe_b64decode(pad(sig_b64))
        pubkey = _cf_access_public_key(header.get("kid"))
        if pubkey is None:
            return None
        pubkey.verify(signature, f"{header_b64}.{payload_b64}".encode(), padding.PKCS1v15(), hashes.SHA256())
        if payload.get("exp", 0) < datetime.now(timezone.utc).timestamp():
            return None
        aud = payload.get("aud")
        if not _CF_ACCESS_AUDS.intersection(aud if isinstance(aud, list) else [aud]):
            logger.warning("CF Access JWT audience mismatch")
            return None
        email = payload.get("email")
        return email.strip().lower() if email else None
    except InvalidSignature:
        logger.warning("CF Access JWT signature verification failed")
        return None
    except Exception:
        logger.exception("CF Access JWT parsing/verification failed")
        return None

def _request_user_email(request: Optional[Request]) -> Optional[str]:
    if request is None:
        return None
    # The plain header is forgeable by anyone who reaches the origin directly
    # (the *.ondigitalocean.app URL skips Cloudflare), and with access-request
    # approval an admin session can now add emails to the Access allow-list.
    # Cloudflare doesn't send it in this deployment anyway, so production
    # trusts only the signed JWT; the test suite opts back in (conftest.py).
    if os.environ.get("CF_ACCESS_TRUST_EMAIL_HEADER") == "1":
        email = request.headers.get("Cf-Access-Authenticated-User-Email")
        if email:
            return email.strip().lower()
    assertion = request.headers.get("Cf-Access-Jwt-Assertion")
    if assertion:
        return _verify_cf_access_jwt_email(assertion)
    # Open hooconnex (2026-12-30): most paths are no longer behind Access, so
    # Cloudflare sends no assertion header there. A signed-in browser still
    # carries the CF_Authorization cookie, the same signed JWT; check it the
    # same way (signature, expiry, audience).
    cookie = request.cookies.get("CF_Authorization")
    if cookie and cookie.count(".") == 2:
        return _verify_cf_access_jwt_email(cookie)
    return None


# Anyone authenticated via Cloudflare Access can submit (suggestions,
# disputes, Add Me claims) -- moderating those submissions (approve/reject/
# resolve/notify) is restricted to this allowlist. Submission and moderation
# are deliberately different trust levels: letting any authenticated user
# approve/reject arbitrary claims -- including ones made about themselves --
# would defeat the point of having a review step at all.
_ADMIN_EMAILS = {"john.kalb@gmail.com", "kureious09@gmail.com"}
# Beta testers: every feature, including the admin-only betas (Teams, contact
# lookup) and the paid features on hooconnex, but no admin rights.
_BETA_EMAILS = {"alexkalb@gmail.com"}

# --- hooconnex (2026-10-28) ----------------------------------------------------
# A second address on this same app: the free site -- search, paths and My links,
# sign-in and approval only. Ask a question and Explore records are the
# subscription side: hidden on its page and refused here (admins excepted).
_HOOCONNEX_HOSTS = {h.strip().lower() for h in
                    os.environ.get("HOOCONNEX_HOSTS", "hooconnex.com,www.hooconnex.com").split(",") if h.strip()}


def _is_hooconnex(request: Optional[Request]) -> bool:
    if request is None:
        return False
    return (request.headers.get("host") or "").split(":")[0].strip().lower() in _HOOCONNEX_HOSTS


def _paid_feature_blocked(request: Request, email: Optional[str]) -> bool:
    return _is_hooconnex(request) and email not in _ADMIN_EMAILS and email not in _BETA_EMAILS


def _require_admin(request: Request) -> Optional[JSONResponse]:
    """Returns an error JSONResponse if the request isn't from an allowlisted
    admin, or None if it's authorized to proceed."""
    email = _request_user_email(request)
    if not email or email not in _ADMIN_EMAILS:
        return JSONResponse(status_code=403, content={"success": False, "error": "admin authorization required"})
    return None


def _log_tester_usage(request: Optional[Request], event_type: str, metadata: Optional[dict] = None):
    email = _request_user_email(request)
    if not email:
        return None
    return td_record_usage_event(
        _test_department_db_path(),
        tester_email=email,
        event_type=event_type,
        metadata=metadata,
    )

# Who used the site (2026-10-21), for the daily Telegram report
# (logins_report.py): one user_visits row per user and UTC day. Counts build
# up in memory and are written when a user's first request of the day comes
# in, then at most every _VISIT_FLUSH_SECONDS, so a busy session isn't a
# database write per request.
_VISIT_FLUSH_SECONDS = 300
_VISIT_KINDS = {"/api/search": "searches", "/api/path": "paths", "/api/my/reach": "paths", "/api/my/ask": "questions"}
_visit_pending = {}     # (email, day) -> counts not yet written
_visit_sessions = set()  # (email, JWT issued-at) already counted as a sign-in
_visit_lock = threading.Lock()


def _jwt_issued_at(request: Request):
    try:
        payload = request.headers.get("Cf-Access-Jwt-Assertion", "").split(".")[1]
        return int(json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4))).get("iat") or 0)
    except Exception:
        return 0


def _note_visit(request: Request):
    try:
        email = _request_user_email(request)
        if not email:
            return
        now = datetime.now(timezone.utc)
        stamp = now.strftime("%Y-%m-%d %H:%M:%S")
        iat = _jwt_issued_at(request)
        with _visit_lock:
            v = _visit_pending.get((email, stamp[:10]))
            if v is None:
                v = _visit_pending[(email, stamp[:10])] = {"first_at": stamp, "requests": 0, "searches": 0, "paths": 0,
                                                           "questions": 0, "sign_ins": 0, "written": 0.0}
            v["last_at"] = stamp
            v["requests"] += 1
            kind = _VISIT_KINDS.get(request.url.path)
            if kind:
                v[kind] += 1
            if iat and (email, iat) not in _visit_sessions:
                _visit_sessions.add((email, iat))
                v["sign_ins"] += 1
            due = now.timestamp() - v["written"] >= _VISIT_FLUSH_SECONDS
        if due:
            _flush_visits()
    except Exception:
        logger.exception("user_visits: recording failed")


def _flush_visits():
    """Write the pending counts (all users); the next request starts new ones."""
    now = datetime.now(timezone.utc)
    with _visit_lock:
        rows = [(k, dict(v)) for k, v in _visit_pending.items() if v["requests"]]
        for k, v in list(_visit_pending.items()):
            if k[1] < now.strftime("%Y-%m-%d"):
                del _visit_pending[k]   # an earlier day: written below, never touched again
            else:
                v.update(requests=0, searches=0, paths=0, questions=0, sign_ins=0, written=now.timestamp())
        if len(_visit_sessions) > 10000:
            _visit_sessions.clear()
    if not rows:
        return
    conn = db.connect(_ml_db())
    try:
        for (email, day), v in rows:
            conn.execute("INSERT INTO user_visits (email, day, first_at, last_at, requests, searches, paths, questions, "
                         "sign_ins) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT (email, day) DO UPDATE SET "
                         "last_at = excluded.last_at, requests = user_visits.requests + excluded.requests, "
                         "searches = user_visits.searches + excluded.searches, paths = user_visits.paths + excluded.paths, "
                         "questions = user_visits.questions + excluded.questions, "
                         "sign_ins = user_visits.sign_ins + excluded.sign_ins",
                         (email, day, v["first_at"], v["last_at"], v["requests"], v["searches"], v["paths"],
                          v["questions"], v["sign_ins"]))
        conn.commit()
    finally:
        conn.close()


_SLOW_REQUEST_MS = int(os.environ.get("SLOW_REQUEST_MS", "1000"))


def _timing_route(path: str) -> str:
    """/api/node/Some Name/details -> /api/node/... : groups per-name routes
    and keeps names out of TIMING lines and the admin timings report."""
    parts = [p for p in path.split("/") if p]
    return "/" + "/".join(parts[:3]) + ("/..." if len(parts) > 3 else "")


def _log_performance_metrics(route: str, latency_ms: float, status_code: int):
    db_path = DATA_DIR / "ops_metrics.db"
    if not db.IS_POSTGRES and not db_path.exists():
        init_ops_db(str(db_path))
    conn = db.connect(db_path)
    conn.execute("INSERT INTO request_logs (route, latency_ms, status_code) VALUES (?, ?, ?)",
                 (route, latency_ms, status_code))
    conn.commit()
    conn.close()

def _log_anonymous_event(session_id: str, event_type: str, metadata: dict):
    db_path = DATA_DIR / "ops_metrics.db"
    if not db.IS_POSTGRES and not db_path.exists():
        init_ops_db(str(db_path))
    try:
        conn = db.connect(db_path)
        conn.execute(
            "INSERT INTO anonymous_events (session_id, event_type, metadata) VALUES (?, ?, ?)",
            (session_id, event_type, json.dumps(metadata))
        )
        conn.commit()
        conn.close()
    except Exception:
        pass

RELATION_INFO = {
  'COMMUNICATED_WITH': {'title': 'Communication', 'desc': 'Communication between parties — calls, messages, or correspondence identified in documents or records.'},
  'TRANSACTED_WITH': {'title': 'Financial Transaction', 'desc': 'Financial transactions or business dealings between the parties as recorded in filings, financial records, or news reports.'},
  'ASSOCIATED_WITH': {'title': 'Association', 'desc': 'General association between the parties based on document co-occurrence, joint activities, or shared affiliations.'},
  'AFFILIATED_WITH': {'title': 'Affiliation', 'desc': 'Organizational affiliation — shared membership in an institution, board, or group.'},
  'PAID_BY': {'title': 'Financial Payment', 'desc': 'One party made a payment to the other, identified from financial records. The nature of the payment (subscription, service, donation, or other) and the specific individuals involved are not determinable from the available evidence.'},
  'CONTROLLED_BY': {'title': 'Control', 'desc': 'One party controlled or directed the other — ownership, management authority, or supervisory relationship.'},
  'EMPLOYED_BY': {'title': 'Employment', 'desc': 'One party was employed by the other — employer/employee or principal/agent relationship.'},
  'REPRESENTED_BY': {'title': 'Representation', 'desc': 'One party represented the other in a professional capacity — legal, financial, or advisory representation.'},
  'TRAVELED_TO': {'title': 'Travel', 'desc': 'Travel records — flights, itineraries, or transportation shared between parties.'},
  'MENTIONED_WITH': {'title': 'Co-mentioned in News', 'desc': 'Both parties appear in the same news article or set of articles (GDELT Global Knowledge Graph).'},
  'BOARD_MEMBER': {'title': 'Board Member', 'desc': 'One party served on the board of directors of the other.'},
  'DIRECTOR': {'title': 'Director', 'desc': 'One party served as a director of the other organization.'},
  'PRESIDENT': {'title': 'President', 'desc': 'One party served as president of the other organization.'},
  'CHAIRMAN': {'title': 'Chairman', 'desc': 'One party served as chairman of the board of the other.'},
  'CEO': {'title': 'CEO', 'desc': 'One party served as Chief Executive Officer of the other.'},
  'OFFICER': {'title': 'Officer', 'desc': 'One party served as an officer of the other organization.'},
  'FOUNDER': {'title': 'Founder', 'desc': 'One party founded the other organization.'},
  'EMPLOYER': {'title': 'Employer', 'desc': 'One party employed the other.'},
  'ALMA_MATER': {'title': 'Alma Mater', 'desc': 'One party attended or graduated from the other institution.'},
  'MEMBER_OF': {'title': 'Member', 'desc': 'One party was a member of the other organization.'},
  'POSITION': {'title': 'Position Held', 'desc': 'One party held a position (role, title, or office) at the other organization, per LittleSis records.'},
  'DONATION': {'title': 'Donation', 'desc': 'One party made a political or charitable donation involving the other, per FEC campaign-finance filings or LittleSis records.'},
  'MEMBERSHIP': {'title': 'Membership', 'desc': 'One party was a member of the other organization or group, per LittleSis records.'},
  'CO_DIRECTOR': {'title': 'Co-Director', 'desc': 'Both parties served as directors of the same company, per SEC filings.'},
  'CO_OFFICER': {'title': 'Co-Officer', 'desc': 'Both parties served as officers of the same company, per SEC filings.'},
  'ALUMNI_OF': {'title': 'Alumnus', 'desc': 'One party attended or graduated from the other institution.'},
  'BOARD_MEMBER_OF': {'title': 'Board Member', 'desc': 'One party served on the board of the other organization.'},
  'VISITING_PROFESSOR': {'title': 'Visiting Professor', 'desc': 'One party served as a visiting professor at the other institution.'},
  'FELLOW_JUDGE': {'title': 'Fellow Judge', 'desc': 'Both parties served as judges on the same federal appellate circuit.'},
  'FELLOW_JUSTICE': {'title': 'Fellow Justice', 'desc': 'Both parties served together on the U.S. Supreme Court.'},
  'FELLOW_GOVERNOR': {'title': 'Fellow Governor', 'desc': 'Both parties served as U.S. state governors.'},
}

def _get_label(node):
    if _labels and node in _labels:
        return _labels[node]
    if _canonical_map and node in _canonical_map:
        return _canonical_map[node].get("canonical", node)
    return node

_node_sci_map = None
def _get_node_sci(name: str) -> int:
    global _node_sci_map
    if _node_sci_map is None:
        _node_sci_map = {}
        if _search_index:
            for entry in _search_index:
                _node_sci_map[entry["canonical"].lower()] = entry.get("sci", 1)
    return _node_sci_map.get(name.lower(), 1)

_entry_by_canon = None
def _get_search_entry(name: str):
    """Search-index entry (aliases, sci, degree) for a canonical name --
    O(1) dict lookup built once, same lazy pattern as _node_sci_map. Used
    by /api/entity so the identity card can show aliases/SCI without a
    linear scan of the ~1.8M-entry index on every call."""
    global _entry_by_canon
    if _entry_by_canon is None:
        _load_search()
        _entry_by_canon = {}
        for entry in (_search_index or []):
            _entry_by_canon.setdefault(entry["canonical"].lower(), entry)
    return _entry_by_canon.get(name.lower())

# Confirmed, unambiguous unresolved-ID placeholder patterns leaking out of
# ingestion pipelines (whose source scripts aren't in this repo to fix at
# the root -- see the entity-type-system follow-up for the real fix).
# "FEC Campaign Committee C0000093" is the literal fallback string used
# when a committee's real name failed to resolve, and some of these have
# very high degree (e.g. C0000093 = 7136), so the degree-based score boost
# below pushes known-junk entries to the top of search results. Narrowly
# scoped to patterns confirmed 100% junk by inspection (unlike e.g. a
# trailing long digit token, which also matches real "LLC ... EIN" entity
# names and would wrongly hide legitimate results).
_PLACEHOLDER_ENTITY_PATTERNS = [
    re.compile(r"^FEC Campaign Committee( C\d+)?$"),   # unresolved FEC committee name;
                                                          # confirmed a further-degraded form
                                                          # exists too -- "FEC Campaign
                                                          # Committee " with a trailing space
                                                          # and no ID at all (empty committee_id
                                                          # in the same template), degree 39606:
                                                          # every unresolvable-even-by-ID
                                                          # committee bucketed into one node.
    re.compile(r"^Q\d{5,}$"),                            # unresolved Wikidata QID
    re.compile(r"^A\d{8,}$"),                            # unresolved SEC/IARD-style ID
    re.compile(r".* \(classes of \d{4}–\d{4}\)$"),        # class-year node (build_scored_edges.py):
                                                          # appears inside paths, never searched for
    re.compile(r".* \(in \d{4}–\d{4}\)$"),                # era node, "Acme Corp (in 2016–2019)": same
]


def _is_placeholder_entity(canonical: str) -> bool:
    stripped = canonical.strip()
    return any(p.match(stripped) for p in _PLACEHOLDER_ENTITY_PATTERNS)


# Mirrors build_scored_edges.py's looks_like_person -- same heuristic
# (2-3 word name, no org keywords, no digits), duplicated here rather than
# imported since that module is an offline data-build script, not part of
# the running webapp.
_ORG_WORDS = re.compile(
    r"\b(Inc|Corp|LLC|Company|Co|Group|Foundation|University|College|Bank|Partners|"
    r"Holdings|Trust|Fund|Capital|Ltd|Institute|Center|Centre|Committee|Council|"
    r"Systems|Technologies|Services|Corporation|Enterprises|Industries|Management|"
    r"Ventures|Associates|Media|Properties|Realty|Organization|Association|Society|"
    r"School|Hospital|Church|Authority|Commission|Bureau|Agency|Department|"
    r"National|International|Global|Network|Union|League|Academy|Museum|Library|"
    r"Times|Post|Journal|News|Press|Labs|Laboratory|Office|Board|"
    # political committees ("TRUMP VICTORY", "MARCO RUBIO FOR SENATE",
    # "FRIENDS OF X") otherwise read as people (2026-10-07)
    r"Victory|PAC|For|Friends|Campaign|Party|Caucus|Majority|Action|Elect|Election|Republicans?|Democrats?)\b",
    re.I,
)

_COMMITTEE_WORDS = re.compile(
    r"\b(committee|pac|victory|for|friends|campaign|elect|congress|senate|"
    r"president|governor|caucus)\b")


def _looks_like_person(name):
    if _ORG_WORDS.search(name):
        return False
    if any(ch.isdigit() for ch in name):
        return False
    return 2 <= len(name.split()) <= 3


# Path steps carry "org" so the Build My Path plan doesn't tell people to
# "reach out to State of Wisconsin and ask them to connect you" (2026-11-19).
# Wider than _looks_like_person: "State of Wisconsin" and "Pro Se" are two-
# or three-word names with no org keyword.
_ORG_JOINERS = re.compile(r"\b(of|and|the|for)\b|&", re.I)


def _label_is_org(label):
    label = label or ""
    return (not _looks_like_person(label)) or bool(_ORG_JOINERS.search(label))


def _find_entry(query):
    _load_search()
    q = query.lower().strip()
    # Normalize: strip surrounding punctuation, collapse whitespace, expand
    # common suffix spellings so "donald trump junior" / "...jr," still match "Jr."
    import re as _re
    q = _re.sub(r"[,;]+", " ", q)
    q = _re.sub(r"\bjunior\b", "jr", q)
    q = _re.sub(r"\bsenior\b", "sr", q)
    q = _re.sub(r"\s+", " ", q).strip(" .,")
    if not _search_index or not q:
        return []
    return _find_entry_cached(q)


# 2026-09-21: distinctive names (few/no matches in the fast-path indexes
# below) fall through to the O(n) slow-path scan every one of ~1.2M search
# entries -- measured 10-12s locally for "obama"/"musk" (see profiling in
# this session). Most real traffic is many different users re-searching the
# same popular names, so caching _find_entry's result by normalized query
# string turns every repeat after the first into a dict lookup. Bounded
# (not unbounded) since autocomplete generates one query per keystroke --
# maxsize chosen generously above realistic distinct-query volume without
# risking unbounded growth over a long-running process. Safe to share cached
# list/dict references across calls: callers only ever read them (JSON
# serialization), same as the uncached function already returned references
# into _search_index rather than copies.
@functools.lru_cache(maxsize=4096)
def _find_entry_cached(q):
    # Fast path: three small bisect range-scans (exact / any-token-prefix /
    # full-string-prefix) instead of scanning every one of ~774K entries --
    # cut a 2-3s linear scan down to single-digit milliseconds for any query
    # that mostly matches via prefix (the overwhelming majority of real
    # searches -- typing a name from the start). scores maps entry_idx ->
    # best tier found so far; tiers 90/92/95/100 here are all strictly above
    # every slow-path tier below, so taking the max across all three lookups
    # regardless of order reproduces the same tier a full linear scan with
    # an elif-chain would assign.
    scores = {}
    def _upd(i, s):
        if scores.get(i, 0) < s:
            scores[i] = s

    for i in _search_exact_index.get(q, []):
        _upd(i, 100)
    tlo = bisect.bisect_left(_search_token_keys, q)
    thi = bisect.bisect_left(_search_token_keys, q + "￿")
    for i in _search_token_refs[tlo:thi]:
        _upd(i, 95 if _search_index_meta[i][2] else 90)
    clo = bisect.bisect_left(_search_canon_keys, q)
    chi = bisect.bisect_left(_search_canon_keys, q + "￿")
    for i in _search_canon_refs[clo:chi]:
        _upd(i, 92)

    # Slow path: substring / alias / partial-token-overlap tiers (50/40/
    # 20-35) -- provably safe to skip once the fast path alone already has
    # a full page (50) of results, since every fast-path tier outranks
    # every slow-path one, so nothing the slow path could add would ever
    # place in the final top 50. Below that, still needed for completeness
    # (e.g. a query like "Bonnie Cohen" that only matches via partial token
    # overlap against "Bonnie R Cohen", or a substring buried mid-word like
    # "musk" inside "3Musketeers").
    if len(scores) < 50:
        # Matches on only SOME of a multi-word query ("marc" of "marc ehrlich"
        # hitting "MARCO RUBIO FOR SENATE") are kept aside and used only if
        # nothing better matched -- ranked by links, they filled the dropdown
        # with big committees that share one word with the name typed (2026-10-07).
        if "\n" in q or _search_blob is None:
            partial = _slow_tiers_scan(q, scores)
        else:
            partial = _slow_tiers_indexed(q, scores)
        if not scores:
            scores = partial

    # A name that is exactly a person ("mark greene") hides that person's own
    # campaign committees ("MARK GREENE FOR CONGRESS CAMPAIGN COMMITTEE",
    # "FRIENDS OF ...") -- ranking them below the person still left them in
    # the dropdown (2026-10-07). Typing a committee word, or the committee's
    # full name, still finds them; non-committee orgs (foundations, firms)
    # are unaffected.
    if not _COMMITTEE_WORDS.search(q) and any(
            s == 100 and _search_index_meta[i][2] for i, s in scores.items()):
        scores = {i: s for i, s in scores.items()
                  if s == 100 or _search_index_meta[i][2]
                  or not _COMMITTEE_WORDS.search(_search_index_meta[i][0])}

    # people before organizations within the same match quality ("trump" ->
    # Donald Trump ahead of TRUMP MAKE AMERICA GREAT AGAIN COMMITTEE)
    results = [(s + (0.5 if _search_index_meta[i][2] else 0.0), _search_index[i]) for i, s in scores.items()]
    # Name-match quality (the tier above) is the dominant sort key -- degree
    # no longer boosts score into a HIGHER TIER. That previously let a
    # well-connected hub outrank a more precise match (e.g. a common-surname
    # person with many connections beating an exact first+last match who
    # simply has few recorded relationships -- a real person, just thin
    # source-data coverage, not something degree should be allowed to bury).
    #
    # Within a tier, degree is still the first tiebreak, not name -- tested
    # against "Trump": once org/person tiering was fixed, pure alphabetical
    # sorting within the person-name tier put "Maryanne Trump Barry" (surname
    # Barry) and a stray org ahead of Donald Trump, since alphabetical order
    # has no notion of who's actually well-known. Phonebook order (surname,
    # given name) is the final tiebreak only when degree is also equal.
    # Both fields are already loaded on each entry, so neither costs anything.
    def cheap(x):
        return (-x[0], -x[1].get("degree", 0))

    def full(x):
        return cheap(x) + (_name_sort_key(x[1]["canonical"]),)
    # Short prefixes ("jo", "john") match hundreds of thousands of entries, and
    # sorting them all by the full key took 2-6 s (2026-10-18). Only entries
    # whose (tier, degree) reaches the 200th best can be in the top 50, so the
    # full sort runs on just those -- same order, since the full key starts
    # with (tier, degree). 200 leaves room for the de-duplication below.
    head = results
    if len(results) > 400:
        cut = cheap(heapq.nsmallest(200, results, key=cheap)[-1])
        head = [x for x in results if cheap(x) <= cut]
    head.sort(key=full)
    # Dedup by canon_lower, keeping the best-ranked (already-sorted-first)
    # occurrence -- scores is keyed by entry_idx, not name, so two distinct
    # entries that happen to share a lowercase name (none exist in today's
    # data, checked directly, but nothing in the index build guarantees
    # that stays true after a future refresh) would otherwise both appear.
    def top50(ranked):
        out = []
        dedup_seen = set()
        for _, entry in ranked:
            cl = entry["canonical"].lower()
            if cl in dedup_seen:
                continue
            dedup_seen.add(cl)
            out.append(entry)
            if len(out) >= 50:
                break
        return out
    out = top50(head)
    if len(out) < 50 and len(head) < len(results):   # duplicates ate the slack
        results.sort(key=full)
        out = top50(results)
    return out

def _slow_tiers_scan(q, scores):
    """The slow-path tiers by checking every entry: 50 = q is a substring of
    the name, 40 = of an alias, 20 + 5*k = all k query words prefix some name
    word. Fills scores (skipping entries already in it) and returns the
    partial (some-words) matches. Took 11-20 s for two-word queries on the
    3.2M-entry index (2026-10-18), so _slow_tiers_indexed() is used instead;
    this stays as the reference it is tested against."""
    q_parts = q.split()
    partial = {}
    for i, (entry, (canon_lower, parts, _is_p)) in enumerate(zip(_search_index, _search_index_meta)):
        if i in scores:
            continue
        if q in canon_lower:
            scores[i] = 50
        elif any(q in a.lower() for a in entry.get("aliases", ())):
            scores[i] = 40
        else:
            canon_parts = set(parts)
            matching = sum(1 for qp in q_parts if any(cp.startswith(qp) for cp in canon_parts))
            if matching == len(q_parts):
                scores[i] = 20 + matching * 5
            elif matching > 0:
                partial[i] = 20 + matching * 5
    return partial


def _token_prefix_refs(qp):
    """Entry indices with a name word starting with qp (may repeat)."""
    lo = bisect.bisect_left(_search_token_keys, qp)
    hi = bisect.bisect_left(_search_token_keys, qp + "￿")
    return _search_token_refs[lo:hi]


def _slow_tiers_indexed(q, scores):
    """Same result as _slow_tiers_scan(), from the substring blobs and the
    word-prefix index instead of a loop over every entry."""
    for i in _blob_lines_containing(_search_blob, _search_blob_starts, q):
        if i not in scores:
            scores[i] = 50
    for line in _blob_lines_containing(_alias_blob, _alias_blob_starts, q):
        i = _alias_blob_owner[line]
        if i not in scores:
            scores[i] = 40
    q_parts = q.split()
    if not q_parts:
        return {}
    # every word matches: only entries in the smallest word's prefix range
    # can qualify, so check just those
    ranges = [(len(r), r) for r in (_token_prefix_refs(qp) for qp in q_parts)]
    rarest = min(ranges, key=lambda x: x[0])[1]
    full = 20 + 5 * len(q_parts)
    for i in set(rarest):
        if i in scores:
            continue
        parts = _search_index_meta[i][1]
        if all(any(cp.startswith(qp) for cp in parts) for qp in q_parts):
            scores[i] = full
    if scores or len(q_parts) == 1:
        return {}               # partial matches are only used when nothing else matched
    counts = collections.Counter()
    for _, r in ranges:
        counts.update(set(r))
    return {i: 20 + 5 * k for i, k in counts.items() if k < len(q_parts) and i not in scores}


def _name_sort_key(canon):
    """(last_name, rest_of_name) for phonebook-style ordering -- a plain
    space-token split (last token = surname), not true name parsing, but
    consistent with the token-counting heuristics already used elsewhere
    in this file (e.g. looks_like_person in build_scored_edges.py)."""
    parts = canon.lower().split()
    if not parts:
        return ("", "")
    return (parts[-1], " ".join(parts[:-1]))

def _viability_band(p):
    if p >= 0.5:
        return "Strong"
    if p >= 0.1:
        return "Plausible"
    if p >= 0.01:
        return "Weak"
    return "Tenuous"

def _one_in(p):
    if p <= 0:
        return "\u2248 negligible"
    if p >= 0.5:
        return f"{round(p*100)}%"
    return f"\u2248 1 in {round(1.0/p)}"

def _find_path(src_name, tgt_name, max_depth=6, k=3, include_deceased=False):
    # k caps how many alternative paths shortest_simple_paths (Yen's
    # algorithm) computes. Cost scales with k: each additional path beyond
    # the first re-explores deviation points from every previously found
    # path, which gets expensive when those deviations pass through
    # mega-hub nodes (e.g. a public figure with 100k+ connections). Fewer
    # paths requested directly bounds that cost, on top of being more
    # useful to the user -- there's rarely a reason to see 5 alternate
    # routes between two well-connected people. The generator already
    # yields paths in increasing weight order (== decreasing probability,
    # which strongly correlates with fewer hops via the per-hop forwarding
    # penalty), so the first k are already the "shortest/best" ones.
    _load_graph()
    if _graph is None:
        return {"error": "Graph not loaded"}
    src_node = _resolve_name(src_name)
    tgt_node = _resolve_name(tgt_name)
    if not src_node:
        return {"error": f"Source '{src_name}' not found"}
    if not tgt_node:
        return {"error": f"Target '{tgt_name}' not found"}

    # Living-only mode (default): deceased people cannot be INTERMEDIARIES
    # (they can't take a call or make an introduction). They are still allowed
    # as the source or target endpoint. We search a subgraph with deceased
    # intermediaries removed; the toggle (include_deceased=True) uses the full graph.
    deceased = _load_deceased()
    search_graph = _graph
    excluded_deceased = []
    if not include_deceased and deceased:
        drop = [n for n in _graph.nodes
                if n.lower() in deceased and n != src_node and n != tgt_node]
        if drop:
            search_graph = _graph.subgraph([n for n in _graph.nodes if n not in set(drop)])
            excluded_deceased = drop

    try:
        def build(path):
            # Collect per-edge take-call probabilities along the path
            edge_probs = []
            step_objects = []
            for j in range(len(path)):
                _dd = deceased.get(path[j].lower()) if deceased else None
                lbl = _get_label(path[j])
                step_objects.append({"node": path[j], "label": lbl,
                                     "relation": None, "prob": None, "cats": None,
                                     "deceased": _dd, "sci": _get_node_sci(lbl), "org": _label_is_org(lbl)})
            for j in range(len(path) - 1):
                ed = _graph.get_edge_data(path[j], path[j + 1]) or {}
                p = ed.get("prob", 0.5)
                cats = ed.get("cats", []) or []
                edge_probs.append(p)
                # primary label = strongest contributing category by editorial prob
                rel = None
                if cats:
                    rel = max(cats, key=lambda c: _CATEGORY_PROB.get(c, 0.0))
                elif ed.get("relation"):
                    rel = ed.get("relation")
                step_objects[j]["relation"] = rel
                step_objects[j]["prob"] = round(p, 4)
                step_objects[j]["cats"] = cats
            # Path probability = link strength * forwarding factor^(hops-1)
            path_prob, link_comp, fwd_comp = _path_probability(edge_probs)
            # Guided (Build My Path) variant: two-tier forwarding (own contact + warm intros)
            guided_prob, _gl, guided_fwd = _path_probability_guided(edge_probs)
            n_relays = max(0, len(edge_probs) - 1)
            return {
                "length": len(path) - 1,
                "probability": round(path_prob, 6),
                "link_prob": round(link_comp, 6),
                "forward_prob": round(fwd_comp, 6),
                "guided_probability": round(guided_prob, 6),
                "guided_band": _viability_band(guided_prob),
                "guided_prob_label": _one_in(guided_prob),
                "n_relays": n_relays,
                "forward_rate": _FORWARD_PROB,
                "prob_label": _one_in(path_prob),
                "band": _viability_band(path_prob),
                "path": step_objects,
            }

        # k most-probable paths = k shortest in -log(prob) weight space
        paths = []
        try:
            gen = nx.shortest_simple_paths(search_graph, src_node, tgt_node, weight="weight")
            for i, p in enumerate(gen):
                if i >= k:
                    break
                paths.append(build(p))
        except nx.NetworkXNoPath:
            return {"paths": [], "src_found": True, "tgt_found": True,
                    "deceased_excluded": len(excluded_deceased), "include_deceased": include_deceased}

        # already in decreasing-probability order from the weighted generator
        return {"paths": paths, "src_found": True, "tgt_found": True,
                "deceased_excluded": len(excluded_deceased), "include_deceased": include_deceased}
    except nx.NodeNotFound:
        return {"paths": [], "src_found": src_node is not None, "tgt_found": tgt_node is not None}
    except Exception:
        logger.exception("pathfind failed for %r -> %r", src_name, tgt_name)
        return {"error": "pathfind_failed", "detail": "path search failed (see server logs)"}


def _find_path_pg(src_name, tgt_name, k=3, include_deceased=False):
    """pgRouting-backed replacement for _find_path(). The graph lives in
    Postgres (graph_nodes/graph_edges) instead of an in-memory NetworkX
    object rebuilt from JSON on every cold start -- see the 2026-08-13
    graph-loading investigation (cold start exceeded the platform's gateway
    timeout once the graph grew past ~15M edges). Reuses
    path_probability/path_probability_guided/_get_label/_get_node_sci/
    _CATEGORY_PROB/_viability_band/_one_in unchanged from _find_path(); only
    the graph-search backend and per-edge data lookup differ. Kept alongside
    _find_path() (not replacing it) until results are validated against known
    query pairs -- see task tracking for the pgRouting migration."""
    import psycopg2
    conn = db.get_raw_pg_connection()
    try:
        cur = conn.cursor()
        deceased = _load_deceased()

        def resolve(name):
            # Canonicalize through the same alias-aware lookup _find_path()
            # uses (_resolve_name() -> _canonical_map / _load_node_lookup())
            # before hitting Postgres -- graph_nodes stores canonical names
            # only, so a raw name_lower match on the caller's input would
            # miss aliases/alternate spellings. _load_node_lookup() doesn't
            # require the full graph to be loaded: it falls back to parsing
            # just the "nodes" arrays out of the source shards, which is
            # cheap relative to building the 15M-edge NetworkX/igraph graph.
            canonical = _resolve_name(name) or name
            name_lower = canonical.strip().lower()
            # md5(name_lower) = md5(%s) hits the index (see migrations/001,
            # name_lower itself isn't indexable -- a few source "names" are
            # multi-KB mis-parsed table dumps that overflow btree's row-size
            # limit); name_lower = %s guards against a hash collision.
            cur.execute(
                "SELECT id, name FROM graph_nodes WHERE md5(name_lower) = md5(%s) AND name_lower = %s",
                (name_lower, name_lower),
            )
            return cur.fetchone()

        src = resolve(src_name)
        if not src:
            return {"error": f"Source '{src_name}' not found"}
        tgt = resolve(tgt_name)
        if not tgt:
            return {"error": f"Target '{tgt_name}' not found"}
        src_id, tgt_id = src[0], tgt[0]

        if include_deceased:
            edges_sql = "SELECT id, source, target, cost, reverse_cost FROM graph_edges"
        else:
            # Deceased people can't be intermediaries, but are still allowed
            # as the search endpoint itself -- src_id/tgt_id come from the
            # validated integer PK lookup above (not user input), safe to
            # interpolate directly into this inner SQL-text parameter.
            edges_sql = (
                "SELECT ge.id, ge.source, ge.target, ge.cost, ge.reverse_cost "
                "FROM graph_edges ge "
                "JOIN graph_nodes ns ON ns.id = ge.source "
                "JOIN graph_nodes nt ON nt.id = ge.target "
                f"WHERE (NOT ns.is_deceased OR ge.source IN ({src_id}, {tgt_id})) "
                f"AND (NOT nt.is_deceased OR ge.target IN ({src_id}, {tgt_id}))"
            )

        try:
            cur.execute(
                "SELECT k.path_id, k.path_seq, gn.name, ge.prob, ge.cats "
                "FROM pgr_ksp(%s, %s, %s, %s, directed := false) k "
                "JOIN graph_nodes gn ON gn.id = k.node "
                "LEFT JOIN graph_edges ge ON ge.id = k.edge "
                "ORDER BY k.path_id, k.path_seq",
                (edges_sql, src_id, tgt_id, k),
            )
            rows = cur.fetchall()
        except psycopg2.Error:
            logger.exception("pgr_ksp failed for %r -> %r", src_name, tgt_name)
            conn.rollback()
            return {"error": "pathfind_failed", "detail": "path search failed (see server logs)"}

        if not rows:
            return {"paths": [], "src_found": True, "tgt_found": True,
                    "deceased_excluded": 0, "include_deceased": include_deceased}

        from collections import defaultdict
        by_path = defaultdict(list)
        for path_id, path_seq, node_name, prob, cats in rows:
            by_path[path_id].append((path_seq, node_name, prob, cats))

        def build(node_names, edge_probs, edge_cats):
            step_objects = []
            for name in node_names:
                dd = deceased.get(name.lower()) if deceased else None
                lbl = _get_label(name)
                step_objects.append({"node": name, "label": lbl, "relation": None, "prob": None,
                                      "cats": None, "deceased": dd, "sci": _get_node_sci(lbl), "org": _label_is_org(lbl)})
            for j in range(len(node_names) - 1):
                p = edge_probs[j]
                cats = edge_cats[j] or []
                rel = max(cats, key=lambda c: _CATEGORY_PROB.get(c, 0.0)) if cats else None
                step_objects[j]["relation"] = rel
                step_objects[j]["prob"] = round(p, 4)
                step_objects[j]["cats"] = cats
            path_prob, link_comp, fwd_comp = _path_probability(edge_probs)
            guided_prob, _gl, guided_fwd = _path_probability_guided(edge_probs)
            n_relays = max(0, len(edge_probs) - 1)
            return {
                "length": len(node_names) - 1,
                "probability": round(path_prob, 6),
                "link_prob": round(link_comp, 6),
                "forward_prob": round(fwd_comp, 6),
                "guided_probability": round(guided_prob, 6),
                "guided_band": _viability_band(guided_prob),
                "guided_prob_label": _one_in(guided_prob),
                "n_relays": n_relays,
                "forward_rate": _FORWARD_PROB,
                "prob_label": _one_in(path_prob),
                "band": _viability_band(path_prob),
                "path": step_objects,
            }

        paths = []
        for path_id in sorted(by_path.keys()):
            seq_rows = sorted(by_path[path_id], key=lambda r: r[0])
            node_names = [r[1] for r in seq_rows]
            edge_probs = [r[2] for r in seq_rows[:-1]]
            edge_cats = [r[3] for r in seq_rows[:-1]]
            paths.append(build(node_names, edge_probs, edge_cats))

        return {"paths": paths, "src_found": True, "tgt_found": True,
                "deceased_excluded": 0, "include_deceased": include_deceased}
    finally:
        db.release_raw_pg_connection(conn)


_igraph_graph = None  # Optional[ig.Graph]
_igraph_nodes = None  # [name], index-aligned with graph vertex ids
_igraph_name_to_idx = None  # {name: vertex_id}
_igraph_weight = None  # np.float64[edge_id] = -log(prob) + forward penalty
_igraph_living_weight = None  # same, but inf on every edge touching a deceased vertex
_igraph_prob = None  # np.float64[edge_id]
_igraph_cats_mask = None  # np.uint32[edge_id], bit per category (see _igraph_cats_vocab)
_igraph_cats_vocab = None  # [category_name], index == bit position
_igraph_deceased_idx = None  # {vertex_id} whose name is in _load_deceased()
# Both edge directions as scipy CSR, for _k_shortest_pruned() (2026-10-18).
# _igraph_csr_eid[j] is the igraph edge id of CSR entry j; _igraph_csr_for is
# the graph object these were built from (tests swap _igraph_graph directly).
_igraph_csr = None  # scipy.sparse.csr_matrix, data = _igraph_weight
_igraph_csr_living = None  # same structure, data = _igraph_living_weight
_igraph_csr_eid = None
_igraph_csr_for = None
_igraph_component = None  # np.int32[vertex_id], connected component of the unmasked graph


def _load_igraph():
    """igraph-backed replacement for _load_graph(). Same source data
    (graph_scored*.json.gz) and edge-weight formula, but holds the graph in
    igraph's C-backed structure instead of networkx's per-node/per-edge
    Python dict-of-dicts -- measured 1.76GB vs 8.86GB RSS for the real
    ~1.8M-node/~15.2M-edge graph. Streams the edges array via ijson
    directly into growable numpy arrays instead of json.load()'ing the
    whole thing into nested Python lists first (measured that as a 5.68GB
    transient peak, on top of and separate from the steady-state cost).

    cats (contributing relationship categories) are stored as a uint32
    bitmask per edge rather than a Python list of strings per edge -- only
    26 distinct categories exist in the real data, comfortably under 32
    bits, and decoding back to strings is only needed for the handful of
    edges on an actually-returned path, not all 15M of them. A 33rd+ novel
    category (none exist today) would collapse into a shared overflow bit
    rather than crash or silently drop -- see the cats_bit lookup below.

    living_weight mirrors _find_path()'s per-request subgraph exclusion
    (deceased people can't be intermediaries) as a precomputed alternate
    weight array (inf on every edge touching a deceased vertex) instead of
    a second graph or a per-request graph copy -- see _find_path_igraph().
    """
    global _igraph_graph, _igraph_nodes, _igraph_name_to_idx
    global _igraph_weight, _igraph_living_weight, _igraph_prob
    global _igraph_cats_mask, _igraph_cats_vocab, _igraph_deceased_idx
    if _igraph_graph is not None:
        return
    import gzip, math
    import ijson
    import numpy as np

    fwd_penalty = -math.log(_FORWARD_PROB) if _FORWARD_PROB > 0 else 0.0
    shard_paths = sorted(DATA_DIR.glob("graph_scored_[0-9][0-9][0-9].json.gz"))
    spath = DATA_DIR / "graph_scored.json.gz"
    source_paths = shard_paths if shard_paths else ([spath] if spath.exists() else [])
    if not source_paths:
        _igraph_graph = ig.Graph()
        _igraph_nodes = []
        _igraph_name_to_idx = {}
        return

    class _GrowArray:
        """Amortized-O(1)-append numpy array -- avoids ever materializing
        the 15M-edge list as boxed Python objects (see docstring above)."""
        def __init__(self, dtype, cap=1 << 16):
            self.buf = np.empty(cap, dtype=dtype)
            self.n = 0

        def append(self, v):
            if self.n == len(self.buf):
                self.buf = np.resize(self.buf, len(self.buf) * 2)
            self.buf[self.n] = v
            self.n += 1

        def view(self):
            return self.buf[: self.n]

    nodes = []
    name_to_idx = {}
    sources = _GrowArray(np.int32)
    targets = _GrowArray(np.int32)
    weight = _GrowArray(np.float64)
    prob_arr = _GrowArray(np.float64)
    cats_mask_arr = _GrowArray(np.uint32)
    cats_vocab = []
    cats_bit = {}

    for spath_i in source_paths:
        with gzip.open(spath_i, "rb") as f:
            shard_nodes = list(ijson.items(f, "nodes.item"))
        # Shards may repeat node names (see _load_graph()'s docstring: nx
        # unions shards by name) -- remap each shard's LOCAL edge indices to
        # GLOBAL vertex ids, reusing an existing id for a name already seen.
        remap = np.empty(len(shard_nodes), dtype=np.int32)
        for local_idx, name in enumerate(shard_nodes):
            vid = name_to_idx.get(name)
            if vid is None:
                vid = len(nodes)
                nodes.append(name)
                name_to_idx[name] = vid
            remap[local_idx] = vid
        with gzip.open(spath_i, "rb") as f:
            for u, v, prob, cats in ijson.items(f, "edges.item", use_float=True):
                p = prob if prob > 1e-9 else 1e-9
                sources.append(remap[u])
                targets.append(remap[v])
                weight.append(-math.log(p) + fwd_penalty)
                prob_arr.append(prob)
                mask = 0
                for c in (cats or []):
                    bit = cats_bit.get(c)
                    if bit is None:
                        if len(cats_vocab) >= 32:
                            bit = 31  # overflow bucket, shared by any category beyond the 32nd
                        else:
                            bit = len(cats_vocab)
                            cats_vocab.append(c)
                            cats_bit[c] = bit
                    mask |= (1 << bit)
                cats_mask_arr.append(mask)

    g = ig.Graph(n=len(nodes), edges=list(zip(sources.view().tolist(), targets.view().tolist())),
                 directed=False)
    g.vs["name"] = nodes

    base_weight = weight.view().copy()
    living_weight = base_weight.copy()
    deceased = _load_deceased()
    deceased_idx = {name_to_idx[n] for n in nodes if n.lower() in deceased} if deceased else set()
    if deceased_idx:
        src_arr = sources.view()
        tgt_arr = targets.view()
        needle = np.fromiter(deceased_idx, dtype=np.int32)
        touches_deceased = np.isin(src_arr, needle) | np.isin(tgt_arr, needle)
        living_weight[touches_deceased] = np.inf

    _igraph_graph = g
    _igraph_nodes = nodes
    _igraph_name_to_idx = name_to_idx
    _igraph_weight = base_weight
    _igraph_living_weight = living_weight
    _igraph_prob = prob_arr.view().copy()
    _igraph_cats_mask = cats_mask_arr.view().copy()
    _igraph_cats_vocab = cats_vocab
    _igraph_deceased_idx = deceased_idx
    _build_igraph_csr()


def _build_igraph_csr():
    """CSR copy of the graph for _k_shortest_pruned(). About 350MB for 7M
    edges; built in the parent before the path pool forks, so the workers
    share it copy-on-write. Skipped (old full search) without scipy or if
    the graph has parallel edges, which the CSR would merge."""
    global _igraph_csr, _igraph_csr_living, _igraph_csr_eid, _igraph_csr_for, _igraph_component
    _igraph_csr = _igraph_csr_living = _igraph_csr_eid = _igraph_csr_for = _igraph_component = None
    try:
        import numpy as np
        import scipy.sparse as sp
    except ImportError:
        logger.warning("scipy missing: path search uses the full k-shortest-paths scan")
        return
    g = _igraph_graph
    if g is None or g.ecount() == 0 or g.has_multiple():
        return
    el = np.array(g.get_edgelist(), dtype=np.int32)
    n_e = len(el)
    eids = np.arange(1, n_e + 1, dtype=np.int64)  # +1: CSR drops explicit zeros
    m = sp.coo_matrix((np.concatenate([eids, eids]),
                       (np.concatenate([el[:, 0], el[:, 1]]), np.concatenate([el[:, 1], el[:, 0]]))),
                      shape=(g.vcount(), g.vcount())).tocsr()
    eid = (m.data - 1).astype(np.int32)
    shape = m.shape
    _igraph_csr = sp.csr_matrix((_igraph_weight[eid], m.indices, m.indptr), shape=shape, copy=False)
    _igraph_csr_living = sp.csr_matrix((_igraph_living_weight[eid], m.indices, m.indptr), shape=shape, copy=False)
    _igraph_csr_eid = eid
    _igraph_component = np.array(g.connected_components().membership, dtype=np.int32)
    _igraph_csr_for = g


_PRUNED_START_R = 1.5  # ball radius per end; a hop weighs >= ~1 (-log prob + hop penalty)
_PRUNED_STEP = 0.5
_PRUNED_MAX_VERTICES = 400_000
_PRUNED_MAX_ROUNDS = 40


def _k_shortest_pruned(s, t, k, weights):
    """Exact k shortest paths, searched on a small piece of the graph.

    Take a ball of radius rs around s and rt around t (bounded Dijkstras,
    scipy, C speed). A vertex v on an s-t path of total weight <= rs + rt
    has d(s,v) + d(v,t) <= rs + rt, so it lies in one of the balls: the
    induced subgraph of their union holds every such path, and Yen on that
    subgraph returns the true k shortest whenever its k-th path weighs
    <= rs + rt. Rounds grow only the ball with fewer vertices (a hub's ball
    explodes while a leaf's stays tiny), like bidirectional Dijkstra. Once
    some round finds k paths, the true k-th weighs no more than its k-th,
    so Yen is skipped until rs + rt reaches that weight.

    Measured 2026-10-18 on the 7.15M-edge graph: same path weights as the
    full get_k_shortest_paths on 53 pairs (equal-weight ties can come back
    in another order), typically 0.2-1 s instead of 2-85 s.

    Returns vertex paths, or None when the caller should run the full
    search instead (no CSR, union too big, or no certified answer)."""
    if _igraph_csr is None or _igraph_csr_for is not _igraph_graph:
        return None
    if _igraph_component[s] != _igraph_component[t]:
        return []  # no path under any weights: masks only add inf edges
    import numpy as np
    import scipy.sparse as sp
    from scipy.sparse.csgraph import dijkstra
    if weights is _igraph_weight:
        csr = _igraph_csr
    elif weights is _igraph_living_weight:
        csr = _igraph_csr_living
    else:
        csr = sp.csr_matrix((weights[_igraph_csr_eid], _igraph_csr.indices, _igraph_csr.indptr),
                            shape=_igraph_csr.shape, copy=False)
    import warnings

    radius = {s: _PRUNED_START_R, t: _PRUNED_START_R}

    def ball(v):
        return np.isfinite(dijkstra(csr, indices=v, limit=radius[v] * (1 + 1e-9) + 1e-9))

    reach = {s: ball(s), t: ball(t)}
    size = {v: int(np.count_nonzero(reach[v])) for v in (s, t)}
    need = None  # k-th weight of some k paths found: the true k-th is no heavier
    for _ in range(_PRUNED_MAX_ROUNDS):
        T = radius[s] + radius[t]
        if need is None or T >= need * (1 - 1e-9):
            keep = np.flatnonzero(reach[s] | reach[t])
            if len(keep) > _PRUNED_MAX_VERTICES:
                return None
            sub = csr[keep][:, keep].tocoo()
            m = (sub.row < sub.col) & np.isfinite(sub.data)
            h = ig.Graph(n=len(keep), edges=np.column_stack([sub.row[m], sub.col[m]]).tolist(), directed=False)
            hw = sub.data[m]
            ls, lt = int(np.searchsorted(keep, s)), int(np.searchsorted(keep, t))
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", RuntimeWarning)  # "Couldn't reach some vertices"
                vps = [vp for vp in h.get_k_shortest_paths(ls, lt, k=k, weights=hw, output="vpath") if len(vp) > 1]
            if len(vps) == k:
                wk = max(float(hw[h.get_eids(list(zip(vp[:-1], vp[1:])))].sum()) for vp in vps)
                if wk <= T * (1 + 1e-9) + 1e-9:
                    return [[int(keep[i]) for i in vp] for vp in vps]
                need = wk if need is None else min(need, wk)
        grow = s if size[s] <= size[t] else t
        radius[grow] += max(_PRUNED_STEP, 0.25 * radius[grow])
        reach[grow] = ball(grow)
        size[grow] = int(np.count_nonzero(reach[grow]))
    return None


MAX_EXCLUDE = 10


def _igraph_finite_edges(idx_path, weights):
    """Edge ids along a vertex path, or None if any edge is masked (inf)."""
    edge_ids = []
    for j in range(len(idx_path) - 1):
        eid = _igraph_graph.get_eid(idx_path[j], idx_path[j + 1])
        if math.isinf(weights[eid]):
            return None
        edge_ids.append(eid)
    return edge_ids


def _igraph_path_obj(idx_path, edge_ids, deceased):
    """The JSON path object for a vertex path: steps with relation and link
    probability, plus the path's probability, band and labels."""
    step_objects = []
    for i in idx_path:
        name = _igraph_nodes[i]
        dd = deceased.get(name.lower()) if deceased else None
        lbl = _get_label(name)
        step_objects.append({"node": name, "label": lbl, "relation": None, "prob": None,
                             "cats": None, "deceased": dd, "sci": _get_node_sci(lbl), "org": _label_is_org(lbl)})
    edge_probs = []
    for j, eid in enumerate(edge_ids):
        p = float(_igraph_prob[eid])
        mask = int(_igraph_cats_mask[eid])
        cats = [_igraph_cats_vocab[b] for b in range(len(_igraph_cats_vocab)) if mask & (1 << b)]
        edge_probs.append(p)
        rel = max(cats, key=lambda c: _CATEGORY_PROB.get(c, 0.0)) if cats else None
        step_objects[j]["relation"] = rel
        step_objects[j]["prob"] = round(p, 4)
        step_objects[j]["cats"] = cats
    path_prob, link_comp, fwd_comp = _path_probability(edge_probs)
    guided_prob, _gl, guided_fwd = _path_probability_guided(edge_probs)
    n_relays = max(0, len(edge_probs) - 1)
    return {
        "length": len(idx_path) - 1,
        "probability": round(path_prob, 6),
        "link_prob": round(link_comp, 6),
        "forward_prob": round(fwd_comp, 6),
        "guided_probability": round(guided_prob, 6),
        "guided_band": _viability_band(guided_prob),
        "guided_prob_label": _one_in(guided_prob),
        "n_relays": n_relays,
        "forward_rate": _FORWARD_PROB,
        "prob_label": _one_in(path_prob),
        "band": _viability_band(path_prob),
        "path": step_objects,
    }


def _find_path_igraph(src_name, tgt_name, k=3, include_deceased=False, src_via=None, tgt_via=None,
                      exclude=None):
    """igraph-backed replacement for _find_path(). Opt-in via
    PATHFINDER_BACKEND=igraph (see _find_path_dispatch()) -- validated
    against _find_path() in webapp/tests/test_pathfinder_igraph.py. Reuses
    _resolve_name() (alias-aware, via _canonical_map / _load_node_lookup())
    and the same probability/label helpers _find_path() uses -- none of
    those touch the graph object directly.

    Deceased-intermediary exclusion (the default, include_deceased=False)
    doesn't copy or subgraph the graph per request the way _find_path()
    does (_graph.subgraph(...) is a real O(V+E) copy in igraph, unlike
    networkx's lazy view) -- instead it swaps in _igraph_living_weight, a
    precomputed alternate weight array (inf on every edge touching a
    deceased vertex) built once at load time. The one case that array alone
    can't handle is a deceased person searched AS an endpoint (still
    allowed -- only intermediaries are excluded): for that rare case, copy
    the living-weight array (a ~120MB numpy copy, milliseconds) and restore
    the original weight on just that endpoint's own incident edges. If no
    living-only path exists, the masked search returns infinite total
    weight, which is treated as no path -- the same outcome _find_path()'s
    subgraph exclusion reaches (a deceased intermediary removed from the
    subgraph can't be routed through either).

    src_via / tgt_via pick WHICH person a common name means (2026-10-07):
    "Mark Peters" is one node holding a DOI commissioner, a union officer,
    an Iowa credit-union director and more, and nothing in the graph tells
    them apart reliably (their links don't connect to each other). The user
    names one connection -- "the Mark Peters at NYC Dept of Investigation" --
    and every other link on that endpoint gets infinite weight, using the
    same copy-and-mask approach as a deceased endpoint.

    exclude (2026-11-01): node names the user ruled out as go-betweens ("Not
    this person?" on a path step -- e.g. a path through "Michael Grunwald" the
    Overbrook trustee that continues as a union officer of the same name).
    Every link on those nodes gets infinite weight; endpoints are never
    excluded. Same copy-and-mask approach again."""
    _load_igraph()
    if _igraph_graph is None or _igraph_graph.vcount() == 0:
        return {"error": "Graph not loaded"}
    src_node = _resolve_name(src_name)
    tgt_node = _resolve_name(tgt_name)
    if not src_node:
        return {"error": f"Source '{src_name}' not found"}
    if not tgt_node:
        return {"error": f"Target '{tgt_name}' not found"}

    src_idx = _igraph_name_to_idx.get(src_node)
    tgt_idx = _igraph_name_to_idx.get(tgt_node)
    if src_idx is None or tgt_idx is None:
        return {"paths": [], "src_found": src_idx is not None, "tgt_found": tgt_idx is not None}

    via_idx = {}
    for end_idx, via in ((src_idx, src_via), (tgt_idx, tgt_via)):
        if via:
            vi = _igraph_name_to_idx.get(via)
            if vi is None or _igraph_graph.get_eid(end_idx, vi, error=False) < 0:
                return {"error": f"Connection '{via}' not found"}
            via_idx[end_idx] = vi

    import math
    deceased = _load_deceased()
    excluded_deceased = 0
    if include_deceased or not deceased or not _igraph_deceased_idx:
        weights = _igraph_weight
    else:
        src_dead = src_idx in _igraph_deceased_idx
        tgt_dead = tgt_idx in _igraph_deceased_idx
        excluded_deceased = len(_igraph_deceased_idx) - int(src_dead) - int(tgt_dead)
        if not src_dead and not tgt_dead:
            weights = _igraph_living_weight
        else:
            weights = _igraph_living_weight.copy()
            for idx in (src_idx, tgt_idx):
                for eid in _igraph_graph.incident(idx):
                    weights[eid] = _igraph_weight[eid]
    if via_idx:
        if weights is _igraph_weight or weights is _igraph_living_weight:
            weights = weights.copy()
        for end, vi in via_idx.items():
            for eid in _igraph_graph.incident(end):
                e = _igraph_graph.es[eid]
                if (e.target if e.source == end else e.source) != vi:
                    weights[eid] = math.inf
    excluded = []
    for name in (exclude or [])[:MAX_EXCLUDE]:
        xi = _igraph_name_to_idx.get(name)
        if xi is None or xi in (src_idx, tgt_idx) or xi in via_idx.values() or name in excluded:
            continue
        if weights is _igraph_weight or weights is _igraph_living_weight:
            weights = weights.copy()
        for eid in _igraph_graph.incident(xi):
            weights[eid] = math.inf
        excluded.append(name)
    # Search between the picked connections and add the endpoint hops
    # afterwards: same paths as searching the masked endpoints directly,
    # but measured 2x faster (26s vs 48s, Gates -> Mark Peters via Iowa
    # Credit Union League) -- Yen's spur searches waste time on inf edges.
    search_src = via_idx.get(src_idx, src_idx)
    search_tgt = via_idx.get(tgt_idx, tgt_idx)

    try:
        if search_src == search_tgt:
            vpaths = [[search_src]]
        else:
            vpaths = _k_shortest_pruned(search_src, search_tgt, k, weights)
            if vpaths is None:
                vpaths = _igraph_graph.get_k_shortest_paths(search_src, search_tgt, k=k, weights=weights,
                                                            output="vpath")
        vpaths = [([src_idx] if search_src != src_idx else []) + list(vp) + ([tgt_idx] if search_tgt != tgt_idx else [])
                  for vp in vpaths]
    except Exception:
        logger.exception("igraph pathfind failed for %r -> %r", src_name, tgt_name)
        return {"error": "pathfind_failed", "detail": "path search failed (see server logs)"}

    paths = []
    for idx_path in vpaths:
        edge_ids = _igraph_finite_edges(idx_path, weights)
        if edge_ids is None:
            continue
        paths.append(_igraph_path_obj(idx_path, edge_ids, deceased))
        if len(paths) >= k:
            break

    return {"paths": paths, "src_found": True, "tgt_found": True,
            "deceased_excluded": excluded_deceased, "include_deceased": include_deceased,
            "src_via": src_via, "tgt_via": tgt_via, "excluded": excluded}


# igraph is the default: validated equivalent to NetworkX (7/7 tests in
# webapp/tests/test_pathfinder_igraph.py) and, measured against the current
# ~15.2M-edge graph, ~8x faster per query and ~5x lighter (1.76GB vs 8.86GB
# RSS) than NetworkX post-load. The pgRouting alternative (_find_path_pg,
# still present below) was rejected: pgr_ksp holds no graph state between
# calls, so it re-materializes its routing graph from a full graph_edges
# scan+join on every request rather than once at cold start -- measured
# 80-125s per query against the real data, worse than either in-process
# backend. PATHFINDER_BACKEND=networkx or =pgrouting remain available as an
# escape hatch (e.g. to roll back igraph without a redeploy of code).
_PATHFINDER_BACKEND = os.environ.get("PATHFINDER_BACKEND", "igraph")


def _find_path_dispatch(src_name, tgt_name, max_depth=6, k=3, include_deceased=False, src_via=None, tgt_via=None,
                        exclude=None):
    if _PATHFINDER_BACKEND == "pgrouting" and db.IS_POSTGRES:
        return _find_path_pg(src_name, tgt_name, k=k, include_deceased=include_deceased)
    if _PATHFINDER_BACKEND == "igraph":
        return _find_path_igraph(src_name, tgt_name, k=k, include_deceased=include_deceased,
                                 src_via=src_via, tgt_via=tgt_via, exclude=exclude)
    # src_via/tgt_via/exclude are igraph-only; the escape-hatch backends ignore them
    return _find_path(src_name, tgt_name, max_depth=max_depth, k=k, include_deceased=include_deceased)


_node_lookup_cache = None  # {lowercased name: original-case canonical name}

def _load_node_lookup():
    """Cheap alternative to _load_graph() for callers that only need to know
    whether a name exists as a node (add_me, suggestion approval) -- not
    compute paths. Skips building the full networkx Graph (15M+ edges, each
    with its own attribute dict), which is by far the expensive part of
    _load_graph(): parsing the same source JSON is unavoidable either way,
    but turning it into O(nodes) dict entries instead of O(edges) graph
    structure is a large constant-factor win in both time and memory. Also
    fixes the O(n) case-insensitive scan _resolve_name() used to fall back
    to -- this is an O(1) dict lookup instead, keyed by lowercase name."""
    global _node_lookup_cache
    if _node_lookup_cache is not None:
        return _node_lookup_cache
    if _graph is not None:
        _node_lookup_cache = {n.lower(): n for n in _graph.nodes()}
        return _node_lookup_cache
    if _igraph_nodes is not None:
        _node_lookup_cache = {n.lower(): n for n in _igraph_nodes}
        return _node_lookup_cache
    import gzip
    shard_paths = sorted(DATA_DIR.glob("graph_scored_[0-9][0-9][0-9].json.gz"))
    lookup = {}
    if shard_paths:
        for shard_path in shard_paths:
            with gzip.open(shard_path, "rt", encoding="utf-8") as f:
                for n in json.load(f).get("nodes", []):
                    lookup[n.lower()] = n
    else:
        spath = DATA_DIR / "graph_scored.json.gz"
        if spath.exists():
            with gzip.open(spath, "rt", encoding="utf-8") as f:
                for n in json.load(f).get("nodes", []):
                    lookup[n.lower()] = n
    _node_lookup_cache = lookup
    return _node_lookup_cache

def _resolve_name(name):
    name_lower = name.strip().lower()
    cmap = _canonical_map or {}
    for node_id, info in cmap.items():
        if info.get("canonical", "").lower() == name_lower:
            return info.get("canonical") if not info.get("is_alias") else node_id
    for node_id, info in cmap.items():
        if info.get("name", "").lower() == name_lower:
            if info.get("is_alias"):
                for nid2, info2 in cmap.items():
                    if info2.get("canonical") == info.get("canonical") and not info2.get("is_alias"):
                        return nid2
            else:
                return info.get("canonical")
    return _load_node_lookup().get(name_lower)

_evidence = None
def _load_evidence():
    global _evidence
    if _evidence is None:
        p = DATA_DIR / "evidence.json.gz"
        if p.exists():
            import gzip
            with gzip.open(p, "rt", encoding="utf-8") as f:
                _evidence = json.load(f)
        else:
            _evidence = {}
    return _evidence

# Source attribution by relation type (for bulk sources without per-edge snippets)
_REL_SOURCE = {
    "CO_DIRECTOR": ("SEC Filings (co-directorship)", "https://www.sec.gov/edgar/search/"),
    "CO_OFFICER": ("SEC Filings (co-officers)", "https://www.sec.gov/edgar/search/"),
    "DIRECTOR": ("SEC / LittleSis", "https://littlesis.org/"),
    "OFFICER": ("SEC / LittleSis", "https://littlesis.org/"),
    "CEO": ("LittleSis / Wikidata", "https://littlesis.org/"),
    "CHAIRMAN": ("LittleSis / Wikidata", "https://littlesis.org/"),
    "MEMBERSHIP": ("LittleSis", "https://littlesis.org/"),
    "DONATION": ("FEC / LittleSis (campaign finance)", "https://www.fec.gov/data/"),
    "MENTIONED_WITH": ("GDELT Global News", "https://www.gdeltproject.org/"),
    "COMMUNICATED_WITH": ("Epstein Estate Documents", "https://oversight.house.gov/"),
    "EMPLOYER": ("Wikidata / LittleSis", "https://www.wikidata.org/"),
    "ALMA_MATER": ("Wikidata", "https://www.wikidata.org/"),
    "ALUMNI_OF": ("Wikidata / LittleSis", "https://www.wikidata.org/"),
    "BOARD_MEMBER_OF": ("LittleSis / Wikidata", "https://littlesis.org/"),
    "VISITING_PROFESSOR": ("LittleSis", "https://littlesis.org/"),
    "FELLOW_JUDGE": ("US Courts (same circuit)", "https://www.uscourts.gov/"),
    "FELLOW_JUSTICE": ("US Supreme Court", "https://www.supremecourt.gov/"),
    "FELLOW_GOVERNOR": ("Wikipedia (US governors)", "https://en.wikipedia.org/"),
    "FELLOW_REPRESENTATIVE": ("State Legislature records", ""),
    "FELLOW_SENATOR": ("State Legislature records", ""),
}

_congress_ties = None


def _load_congress_ties():
    """{"a|b" (display names, lower case, sorted): [explanation, probability]}
    written by build_scored_edges.py from congress_ties.py (2026-11-18)."""
    global _congress_ties
    if _congress_ties is None:
        p = DATA_DIR / "congress_ties.json.gz"
        try:
            with gzip.open(p, "rt", encoding="utf-8") as f:
                _congress_ties = json.load(f)
        except (OSError, ValueError):
            _congress_ties = {}
    return _congress_ties


@app.get("/api/evidence")
async def get_evidence(request: Request, src: str = Query(...), tgt: str = Query(...), rel: str = Query(...)):
    """Return evidence (snippets + sources) for a specific relationship edge."""
    if _is_guest(request):
        # guests: sources for links between public names only (2026-12-30)
        if not (_guest_safe_name(src) and _guest_safe_name(tgt)):
            return {"evidence": []}
        if _demo_rate_limited(request, "guest_evidence"):
            return _guest_limited()
    if rel in ("CONGRESS_COLLEAGUE", "CONGRESS_WEAK_TIE"):
        a, b = sorted([src.lower(), tgt.lower()])
        hit = _load_congress_ties().get(f"{a}|{b}")
        if hit:
            expl, p = hit
            return {"evidence": [{"source": "Congressional records: committee rosters (Stewart & Woon; "
                                            "unitedstates/congress-legislators), bills (GovInfo), caucuses (Wikipedia)",
                                  "snippet": f"{expl}. Estimated strength of this tie: {round(p * 100)}%.",
                                  "doc": "", "page": "", "url": "https://www.congress.gov/"}]}
    ev_idx = _load_evidence()
    key = f"{src.lower()}|{tgt.lower()}|{rel}"
    items = ev_idx.get(key, [])
    if items:
        return {"evidence": items}
    # Fall back to relation-type attribution for bulk sources
    srcinfo = _REL_SOURCE.get(rel)
    if srcinfo:
        return {"evidence": [{"source": srcinfo[0], "snippet": "", "doc": "", "page": "", "url": srcinfo[1]}]}
    return {"evidence": []}

def _get_google_key():
    google_key = None
    env_paths = [
        Path("/c/Users/johnk/AppData/Local/hermes/.env"),
        Path("C:/Users/johnk/AppData/Local/hermes/.env"),
        Path("/c/Users/johnk/.hermes/.env"),
        DATA_DIR.parent / ".env",
        DATA_DIR.parent.parent / ".env"
    ]
    for p in env_paths:
        if p.exists():
            for line in open(p, encoding="utf-8", errors="ignore"):
                line = line.strip()
                if line and not line.startswith('#') and '=' in line:
                    k, v = line.split('=', 1)
                    if k.strip() == "GOOGLE_API_KEY":
                        google_key = v.strip().strip("'").strip('"')
                        break
            if google_key:
                break
                
    if not google_key:
        google_key = os.environ.get("GOOGLE_API_KEY")
    return google_key

_narrative_cache = {}  # {cache_key: narrative text}
_narrative_cache_order = []  # FIFO eviction order, capped at _NARRATIVE_CACHE_MAX
_NARRATIVE_CACHE_MAX = 5000


def _narrative_cache_key(path_steps):
    """Identifies a path by its chain of nodes + relations (not by
    src/tgt query params) -- same chain, same narrative, regardless of how
    the caller arrived at it. Independent of path probability/labels, which
    can change with a data refresh without changing the underlying chain."""
    parts = []
    for step in path_steps:
        parts.append(str(step.get("node", "")))
        parts.append(str(step.get("relation") or ""))
    return "|".join(parts)


_PRIVATE_STEP_RELATIONS = {"MY_LINK", "TEAM_CONTACT"}


def _path_has_private_step(path_steps):
    """True if any step is a user's private link or a team workspace contact."""
    for s in path_steps or []:
        if not isinstance(s, dict):
            continue
        cats = s.get("cats") or []
        if s.get("private") or s.get("relation") in _PRIVATE_STEP_RELATIONS or s.get("team_members") \
                or any(c in _PRIVATE_STEP_RELATIONS for c in cats if isinstance(c, str)):
            return True
    return False


def _get_cached_narrative(path_obj):
    if _path_has_private_step(path_obj.get("path")):
        return None
    return _narrative_cache.get(_narrative_cache_key(path_obj["path"]))


def _generate_and_cache_narrative(path_obj):
    """Blocking (Gemini call) -- callers must run this off the event loop
    thread (see /api/narrative's run_in_executor) so a slow or hung Gemini
    request can't stall every other request on this worker."""
    if _path_has_private_step(path_obj["path"]):
        # A path through someone's private or team link is never cached: the
        # cache is shared by all users, and a cached answer (or how fast it
        # comes back) would tell another user that the private link exists.
        return _generate_path_narrative(path_obj)
    key = _narrative_cache_key(path_obj["path"])
    cached = _narrative_cache.get(key)
    if cached is not None:
        return cached
    narrative = _generate_path_narrative(path_obj)
    if narrative:
        _narrative_cache[key] = narrative
        _narrative_cache_order.append(key)
        if len(_narrative_cache_order) > _NARRATIVE_CACHE_MAX:
            oldest = _narrative_cache_order.pop(0)
            _narrative_cache.pop(oldest, None)
    return narrative


def _generate_path_narrative(path_obj):
    """Generate a highly professional 1-paragraph narrative summary of the best path using Gemini 2.5 Flash."""
    try:
        google_key = _get_google_key()
        if not google_key:
            return None
            
        import requests
        
        # Build path context representation
        steps = path_obj["path"]
        path_chain_desc = []
        evidence_context = []
        ev_idx = _load_evidence()
        
        for j in range(len(steps)):
            label = steps[j]["label"]
            path_chain_desc.append(label)
            
            if j > 0:
                prev = steps[j-1]
                relation = prev.get("relation")
                prev_label = steps[j-1]["label"]
                
                # Fetch snippets
                key = f"{prev_label.lower()}|{label.lower()}|{relation}"
                items = ev_idx.get(key, [])
                snippets = []
                for item in items:
                    snip = item.get("snippet", "").strip()
                    src = item.get("source", "").strip()
                    if snip:
                        snippets.append(f"Source: {src} - '{snip}'")
                
                ev_str = "; ".join(snippets) if snippets else f"Extracted {relation} connection."
                evidence_context.append(f"- {prev_label} is connected to {label} via '{relation}' ({ev_str})")
                
        chain_str = " \u2192 ".join(path_chain_desc)
        evidence_str = "\n".join(evidence_context)
        
        prompt = f"""
Write a highly professional, objective 1-paragraph narrative summary explaining this relationship path.
This is for a political and business power network research intelligence tool.

Path: {chain_str}
Length: {path_obj['length']} hops
Viability success rate: {path_obj.get('guided_probability', 0) * 100:.1f}% using Build My Path

Citable source evidence for the connections:
{evidence_str}

Instructions:
1. Explain who connects to whom and WHY, referencing the specific public records (e.g. board memberships, Senate questionnaires, tax filings, Spouses, etc.) from the evidence.
2. Keep the summary strictly to **1 paragraph (max 4-5 sentences)**.
3. Be highly objective, factual, and cautious. Avoid sensationalizing or implying any misconduct or conspiratorial insinuation. If there is a family relationship (like marriage), frame it as a standard social/family tie.
4. Conclude with a practical note on the viability of this route (e.g. 'This represents a high-probability warm route because...').
5. Output ONLY the raw paragraph text. Do not wrap in markdown quotes or codeblocks.
"""
        url = f"https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent?key={google_key}"
        headers = {"Content-Type": "application/json"}
        payload = {
            "contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": {"responseMimeType": "text/plain"} # get raw text response
        }
        
        response = requests.post(url, json=payload, headers=headers, timeout=25)
        if response.status_code != 200:
            return None
            
        data = response.json()
        content_text = data["candidates"][0]["content"]["parts"][0]["text"].strip()
        return content_text
    except Exception as e:
        print("Error generating narrative:", e)
        return None

def _get_feedback_diagnosis(category: str, feedback_text: str) -> Optional[str]:
    """Automated first-pass triage of a high-priority tester report via
    Gemini -- "repair" scoped deliberately to diagnosis only, not automated
    changes to data or services (see specifications discussion). Returns
    None (never raises) if no API key is configured or the call fails;
    callers must treat that as "no diagnosis available", not an error."""
    try:
        google_key = _get_google_key()
        if not google_key:
            return None
        import requests
        prompt = generate_feedback_diagnosis_prompt(category, feedback_text)
        url = f"https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent?key={google_key}"
        headers = {"Content-Type": "application/json"}
        payload = {
            "contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": {"responseMimeType": "text/plain"},
        }
        response = requests.post(url, json=payload, headers=headers, timeout=25)
        if response.status_code != 200:
            return None
        data = response.json()
        return data["candidates"][0]["content"]["parts"][0]["text"].strip()
    except Exception as e:
        print("Error generating feedback diagnosis:", e)
        return None

class OPRFEvalRequest(BaseModel):
    """Opaque protocol request: deliberately contains no plaintext field."""
    model_config = ConfigDict(extra="forbid")
    key_version: int = Field(..., ge=1)
    points: list[str]

class OPRFEvalResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")
    key_version: int
    points: list[str]

# The daily quota (contact_psi.app.DAILY_MAX_POINTS) stops anyone dumping the
# network through the OPRF. Since the compact manifest (format 2) a contact
# costs 2 points (exact + phonetic) in files of up to PSI_FUZZY_MAX_CONTACTS,
# and 1 (exact only) in bigger ones. A team member's first upload is often
# big, so each logged-in user also gets ONE bulk allowance of 10,000 contacts:
# it starts with the first request the daily quota can't cover and closes 24
# hours later. Kept in the app DB so a deploy doesn't reset it; a site admin
# can grant another.
PSI_POINTS_PER_CONTACT = 1          # bulk files are exact-only
PSI_BULK_CONTACTS = 10_000
PSI_BULK_MAX_POINTS = PSI_BULK_CONTACTS * PSI_POINTS_PER_CONTACT
PSI_BULK_WINDOW_S = 24 * 3600


def _psi_bulk_row(conn, email):
    r = conn.execute("SELECT points_used, started_at FROM psi_bulk WHERE email = ?", (email,)).fetchone()
    return dict(r) if r else None


def _psi_bulk_left(email):
    """Points left in this user's bulk allowance (0 if used up or expired)."""
    if not email or email == "anonymous":
        return 0
    conn = db.connect(_ml_db())
    try:
        r = _psi_bulk_row(conn, email)
    finally:
        conn.close()
    if r is None:
        return PSI_BULK_MAX_POINTS
    started = datetime.fromisoformat(r["started_at"])
    if (datetime.now(timezone.utc) - started).total_seconds() > PSI_BULK_WINDOW_S:
        return 0
    return max(0, PSI_BULK_MAX_POINTS - r["points_used"])


def _psi_bulk_take(email, n):
    if n > _psi_bulk_left(email):
        return False
    conn = db.connect(_ml_db())
    try:
        if _psi_bulk_row(conn, email) is None:
            conn.execute("INSERT INTO psi_bulk (email, points_used, started_at) VALUES (?, ?, ?)",
                         (email, n, datetime.now(timezone.utc).isoformat()))
        else:
            conn.execute("UPDATE psi_bulk SET points_used = points_used + ? WHERE email = ?", (n, email))
        conn.commit()
    finally:
        conn.close()
    return True


# Guests (2026-12-31, /builders "use your contacts anonymously"): matching runs
# in the browser as for members, but each network (client IP) gets its own small
# daily budget, no bulk allowance, and must pass the bot check first. The cap
# limits anyone using the check to test whether private people are in the data.
GUEST_PSI_DAILY_CONTACTS = 100
_guest_psi_used = {}                       # (ip, utc day) -> points used
_guest_psi_lock = threading.Lock()


def _guest_psi_budget() -> int:
    return GUEST_PSI_DAILY_CONTACTS * PSI_POINTS_PER_CONTACT * 2   # exact + sound-alike per contact


def _guest_psi_left(ip: str) -> int:
    day = time.strftime("%Y-%m-%d", time.gmtime())
    with _guest_psi_lock:
        return max(0, _guest_psi_budget() - _guest_psi_used.get((ip, day), 0))


def _guest_psi_take(ip: str, n: int) -> bool:
    day = time.strftime("%Y-%m-%d", time.gmtime())
    with _guest_psi_lock:
        for k in [k for k in _guest_psi_used if k[1] != day]:
            del _guest_psi_used[k]
        used = _guest_psi_used.get((ip, day), 0)
        if used + n > _guest_psi_budget():
            return False
        _guest_psi_used[(ip, day)] = used + n
        return True


@app.get("/api/contacts/quota")
async def contacts_quota(request: Request):
    """How many contacts this user can check right now (daily + bulk)."""
    if _is_guest(request):
        left = _guest_psi_left(_demo_client_ip(request))
        per = PSI_POINTS_PER_CONTACT * 2
        return {"points_per_contact": per, "daily_points": left, "bulk_points": 0,
                "contacts_now": left // per, "daily_contacts": GUEST_PSI_DAILY_CONTACTS, "bulk_contacts": 0,
                "guest": True}
    user = _request_user_email(request) or "anonymous"
    daily = contact_psi_app.remaining_daily(user)
    bulk = _psi_bulk_left(user)
    return {"points_per_contact": PSI_POINTS_PER_CONTACT, "daily_points": daily, "bulk_points": bulk,
            "contacts_now": (daily + bulk) // PSI_POINTS_PER_CONTACT,
            "daily_contacts": contact_psi_app.DAILY_MAX_POINTS // PSI_POINTS_PER_CONTACT,
            "bulk_contacts": PSI_BULK_CONTACTS}


class PsiBulkReset(BaseModel):
    email: str = Field(..., max_length=200)


@app.post("/api/admin/psi-bulk-reset")
async def psi_bulk_reset(req: PsiBulkReset, request: Request):
    """Site admin: give a user another one-time bulk allowance."""
    denied = _require_admin(request)
    if denied:
        return denied
    conn = db.connect(_ml_db())
    try:
        conn.execute("DELETE FROM psi_bulk WHERE email = ?", (req.email.strip().lower(),))
        conn.commit()
    finally:
        conn.close()
    return {"success": True}


@app.post("/api/contacts/oprf-eval", response_model=OPRFEvalResponse)
async def contacts_oprf_eval(body: OPRFEvalRequest, request: Request):
    """Evaluate blinded Ristretto points without receiving contact names."""
    configured_version = contact_psi_app._key_version
    if configured_version is None:
        configured_version = int(os.environ.get("CONTACT_PSI_KEY_VERSION", "1"))
    if body.key_version != configured_version:
        return JSONResponse(status_code=409, content={"detail": "unknown key version"})
    if len(body.points) > contact_psi_app.REQUEST_MAX_POINTS:
        return JSONResponse(status_code=400, content={"detail": "too many points in one request"})
    if _is_guest(request):
        if not _human_ok(request):
            return JSONResponse(status_code=403, content={"detail": "human_check"})
        if not _guest_psi_take(_demo_client_ip(request), len(body.points)):
            return JSONResponse(status_code=429, headers={"Retry-After": "86400"}, content={
                "detail": f"Without an account you can check {GUEST_PSI_DAILY_CONTACTS} contacts a day. "
                          "Try again tomorrow, or become a builder."})
    else:
        user = _request_user_email(request) or "anonymous"
        if not contact_psi_app.consume_quota(user, len(body.points)) and not _psi_bulk_take(user, len(body.points)):
            return JSONResponse(status_code=429, headers={"Retry-After": "86400"}, content={"detail": "daily OPRF point quota exceeded"})
    points = []
    try:
        for encoded in body.points:
            point = base64.b64decode(encoded, validate=True)
            if len(point) != 32 or not pysodium.crypto_core_ristretto255_is_valid_point(point):
                raise ValueError("invalid point")
            points.append(point)
        evaluated = contact_psi_app.evaluate(points, body.key_version)
    except ValueError as exc:
        return JSONResponse(status_code=400, content={"detail": str(exc)})
    return OPRFEvalResponse(key_version=body.key_version, points=[base64.b64encode(p).decode("ascii") for p in evaluated])

@app.get("/api/contacts/manifest-meta")
async def contacts_manifest_meta():
    meta = contact_psi_app.current_manifest_meta()
    if not meta:
        return JSONResponse(status_code=503, content={"detail": "contact manifest unavailable"})
    return meta

@app.get("/api/contacts/manifest-shard/{shard}")
async def contacts_manifest_shard(shard: str):
    # Strict validation before any filesystem access: `shard` must be
    # exactly the configured number of lowercase hex characters. This is
    # the only thing standing between a path parameter and a filesystem
    # path, so it must reject anything else outright (traversal, wrong
    # length, uppercase, etc.) rather than trying to sanitize it.
    expected_len = contact_psi_app.current_manifest_meta().get("shard_hex_chars", contact_psi_manifest.SHARD_HEX_CHARS)
    if not re.fullmatch(r"[0-9a-f]{%d}" % expected_len, shard):
        return JSONResponse(status_code=400, content={"detail": "invalid shard id"})
    path = DATA_DIR / "contact_psi_manifest" / contact_psi_manifest.shard_filename(shard)
    if not path.exists():
        return JSONResponse(status_code=404, content={"detail": "contact manifest shard unavailable"})
    return FileResponse(path, media_type="application/gzip", headers={"Cache-Control": "public, max-age=86400"})

@app.get("/api/contacts/manifest-exact/{part}")
async def contacts_manifest_exact(part: int):
    """One part of the exact-name tier (compact format 2). Every browser
    fetches every part, so the download says nothing about its contacts.
    The URL carries a version (?v=) so it can be cached for good."""
    if not 0 <= part < contact_psi_manifest.EXACT_PARTS:
        return JSONResponse(status_code=404, content={"detail": "Not Found"})
    path = DATA_DIR / "contact_psi_manifest" / contact_psi_manifest.exact_filename(part)
    if not path.exists():
        return JSONResponse(status_code=404, content={"detail": "contact manifest unavailable"})
    return FileResponse(path, media_type="application/octet-stream",
                        headers={"Cache-Control": "private, max-age=31536000, immutable"})


FUZZY_SHARD_BATCH_MAX = 64
PSI_FUZZY_MAX_CONTACTS = 1000   # larger files are checked by exact name only
PSI_FUZZY_MIN_SHARDS = 32       # the browser pads its fuzzy requests with random shards


class FuzzyShardsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    shards: list[str]


@app.post("/api/contacts/manifest-fuzzy")
async def contacts_manifest_fuzzy(body: FuzzyShardsRequest):
    """Several phonetic-tier shards in one response: for each, 1 byte shard id
    + 4-byte little-endian length + the compact file (missing shards: length 0)."""
    if not body.shards or len(body.shards) > FUZZY_SHARD_BATCH_MAX \
            or not all(re.fullmatch(r"[0-9a-f]{2}", s) for s in body.shards):
        return JSONResponse(status_code=400, content={"detail": f"1-{FUZZY_SHARD_BATCH_MAX} two-hex-digit shard ids"})
    out = []
    for s in dict.fromkeys(body.shards):
        p = DATA_DIR / "contact_psi_manifest" / contact_psi_manifest.fuzzy_filename(s)
        data = p.read_bytes() if p.exists() else b""
        out.append(bytes([int(s, 16)]) + len(data).to_bytes(4, "little") + data)
    return Response(b"".join(out), media_type="application/octet-stream", headers={"Cache-Control": "no-store"})


class ManifestShardsBatchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    shards: list[str]

MANIFEST_SHARD_BATCH_MAX = 25

@app.post("/api/contacts/manifest-shards")
async def contacts_manifest_shards(body: ManifestShardsBatchRequest):
    # Fetching shards one-at-a-time (one GET per shard) reliably tripped
    # Cloudflare's edge rate limiting: a contact list of a few hundred people
    # commonly needs 150+ of the 256 total shards, since each shard covers
    # tens of thousands of hash-prefix buckets but the corpus has grown large
    # enough that queries spread across nearly the whole shard space. This
    # batches many shard IDs into one request/response so total data
    # transferred is unchanged but request COUNT (what the rate limit
    # actually counts) drops by ~20x.
    if not body.shards or len(body.shards) > MANIFEST_SHARD_BATCH_MAX:
        return JSONResponse(status_code=400, content={"detail": f"shards must be 1-{MANIFEST_SHARD_BATCH_MAX} per request"})
    expected_len = contact_psi_app.current_manifest_meta().get("shard_hex_chars", contact_psi_manifest.SHARD_HEX_CHARS)
    shard_pattern = re.compile(r"[0-9a-f]{%d}" % expected_len)
    import gzip
    merged_buckets = {}
    for shard in body.shards:
        if not shard_pattern.fullmatch(shard):
            return JSONResponse(status_code=400, content={"detail": f"invalid shard id: {shard}"})
        path = DATA_DIR / "contact_psi_manifest" / contact_psi_manifest.shard_filename(shard)
        if not path.exists():
            continue  # shard has no entries for this prefix range -- not an error
        with gzip.open(path, "rt", encoding="utf-8") as f:
            merged_buckets.update(json.load(f).get("buckets", {}))
    return JSONResponse(content={"buckets": merged_buckets})

@app.get("/api/crawlie")
async def crawlie():
    """Homepage ticker factoids. Public, no auth -- same trust level as the
    already-unauthenticated /api/service/queue. Merges the nightly-rebuilt
    crawlie_facts.json.gz with user_submitted_facts.json (live-appended by
    the Q&A worker, see _qa_worker_tick()) at READ time -- see that file's
    module docstring for why the two are kept separate on disk."""
    data = _load_crawlie_facts()
    user_facts = [f["sentence"] for f in _load_user_submitted_facts()]
    return {"facts": data.get("facts", []) + user_facts}

# Typing in a search box fires one query per pause. Each runs in its own
# worker thread, and short prefixes ("al", "ma") take 0.3-2 s of pure-Python
# work, so a fast typist used to pile up a queue of stale queries that all
# fought over the GIL -- autocomplete stalled until the queue drained (beta
# tester report, 2026-11-21). Now each search box sends an id (sid) and a
# counter (seq); queries from the same box run one at a time, and one that a
# newer keystroke has already replaced returns at once without being computed.
_search_box_latest = {}          # sid -> highest seq seen
_search_box_locks = {}           # sid -> threading.Lock
_search_box_guard = threading.Lock()


def _search_box_lock(sid, seq):
    with _search_box_guard:
        if len(_search_box_locks) > 5000:        # boxes from old page loads
            for k in list(_search_box_locks)[:2500]:
                if not _search_box_locks[k].locked():
                    _search_box_locks.pop(k, None)
                    _search_box_latest.pop(k, None)
        if seq > _search_box_latest.get(sid, -1):
            _search_box_latest[sid] = seq
        return _search_box_locks.setdefault(sid, threading.Lock())


@app.get("/api/search")
def search(request: Request, q: str = Query(default=""),
           sid: str = Query(default="", max_length=64), seq: int = Query(default=-1)):
    # plain def: FastAPI runs it in a worker thread, so a slow search can't
    # stall every other request on the event loop the way async def did
    if not q or len(q.strip()) < 2:
        return []
    if _is_guest(request):
        # guests: public figures and organizations only (2026-12-30)
        if _demo_rate_limited(request, "guest_search"):
            return _guest_limited()
        return [e for e in _find_entry(q.strip()) if _guest_safe_name(e.get("canonical"))]
    if not sid or seq < 0:                       # older pages, other callers
        _log_tester_usage(request, "search", {"query": q.strip()})
        return _find_entry(q.strip())
    with _search_box_lock(sid, seq):
        if seq < _search_box_latest.get(sid, -1):
            return []                            # superseded; the page ignores it
        _log_tester_usage(request, "search", {"query": q.strip()})
        return _find_entry(q.strip())

@app.get("/api/path")
async def path(request: Request, src_name: str = Query(default=""), tgt_name: str = Query(default=""),
               include_deceased: bool = Query(default=False),
               src_via: str = Query(default=""), tgt_via: str = Query(default=""),
               exclude: List[str] = Query(default=[])):
    if not src_name or not tgt_name:
        return {"error": "Both src_name and tgt_name required"}
    guest = _is_guest(request)
    if guest:
        # guests (2026-12-30): a bot check, rate limits, and the result redacted
        # by _guest_redact_result below. One end may be a private person (a
        # contact matched in the guest's browser, 2026-12-31, user OK); the
        # other must be public. The private end comes back anonymous too.
        src_ok, tgt_ok = _guest_safe_name(src_name), _guest_safe_name(tgt_name)
        if not (src_ok or tgt_ok):
            return {"error": "Without an account, one end of the path must be a public figure or organization. "
                             "Pick a name from the suggestions.", "build_cta": True}
        if not _human_ok(request):
            return JSONResponse(status_code=403, content={"error": "human_check"})
        if _demo_rate_limited(request, "guest_path"):
            return _guest_limited()
        if not (src_ok and tgt_ok) and _demo_rate_limited(request, "guest_private_path"):
            return _guest_limited()
        exclude = [x for x in exclude if _guest_safe_name(x)]
        src_via = src_via if _guest_safe_name(src_via) else ""
        tgt_via = tgt_via if _guest_safe_name(tgt_via) else ""
    exclude = [x.strip() for x in exclude if x and x.strip()][:MAX_EXCLUDE] or None
    if not _graph_backend_ready():
        # Cold-boot warm-up window (see _warm_up_graph()) -- never load the
        # graph inline here: a synchronous load takes well past DO's hard
        # 100s request timeout. Fail fast instead so the client can retry.
        if _graph_load_error:
            return {"error": "graph_unavailable", "detail": _graph_load_error}
        return {"error": "warming_up", "detail": "Graph is still loading at startup -- try again shortly."}
    # 2026-09-18: route through the process pool (see _create_path_process_pool())
    # when available -- this is CPU-bound work that never released the GIL
    # under threading, confirmed live (see that function's docstring).
    # Falls back to a direct call for the pgrouting backend (I/O-bound, no
    # pool needed) or if the pool hasn't finished warming up yet.
    src_via, tgt_via = src_via.strip() or None, tgt_via.strip() or None
    if _path_process_pool is not None:
        loop = asyncio.get_event_loop()
        try:
            res = await loop.run_in_executor(
                _path_process_pool, _find_path_dispatch, src_name.strip(), tgt_name.strip(), 6, 3, include_deceased,
                src_via, tgt_via, exclude
            )
        except concurrent.futures.process.BrokenProcessPool:
            logger.exception("path process pool broken -- falling back to inline call for this request")
            res = _find_path_dispatch(src_name.strip(), tgt_name.strip(), include_deceased=include_deceased,
                                      src_via=src_via, tgt_via=tgt_via, exclude=exclude)
    else:
        res = _find_path_dispatch(src_name.strip(), tgt_name.strip(), include_deceased=include_deceased,
                                  src_via=src_via, tgt_via=tgt_via, exclude=exclude)
    _log_tester_usage(
        request,
        "path_found" if "paths" in res and len(res.get("paths", [])) > 0 else "path_not_found",
        {"src_name": src_name.strip(), "tgt_name": tgt_name.strip(), "include_deceased": include_deceased,
         "exclude": exclude or []},
    )

    # deleted public self-reported links: honoured at once (my_links, decision 10)
    res = _drop_removed_link_paths(res)
    # verified public figures skip the "not the one you meant?" hint
    if res.get("paths"):
        chain = res["paths"][0]["path"]
        res["src_public"] = _is_verified_public(chain[0]["label"])
        res["tgt_public"] = _is_verified_public(chain[-1]["label"])

    # AI Narrative Briefing: attach it only if already cached from a prior
    # request for this same path chain -- never call Gemini inline here.
    # That blocking network call (2-6s+) used to run synchronously inside
    # this request; now the client fetches it separately via
    # /api/narrative after rendering the path results, so a slow or down
    # Gemini API no longer delays the part of the response people actually
    # wait on.
    if "paths" in res and len(res["paths"]) > 0:
        cached = _get_cached_narrative(res["paths"][0])
        if cached:
            res["narrative"] = cached
    elif "paths" in res and res.get("src_found") and res.get("tgt_found"):
        # No path in the primary graph and both names resolved -- there may
        # already be a cached last-resort classification (see
        # mentioned_with_fallback.py) from a prior /api/path/fallback call
        # for this exact pair. Cache-only: never do the live GDELT/Haiku
        # work inline here, same reasoning as narratives -- it can take
        # seconds and must not block this response. A cache miss means the
        # client should call /api/path/fallback separately if it wants one.
        cached_fb = mentioned_with_fallback.get_cached_only(
            src_name.strip(), tgt_name.strip(), str(DATA_DIR / "mentioned_with_cache.db"))
        res["fallback_cached"] = cached_fb
    if guest:
        return _guest_redact_result(res)
    return res


class NarrativeRequest(BaseModel):
    path: list = Field(..., max_length=12)
    length: int = Field(..., ge=0, le=20)
    guided_probability: Optional[float] = None


@app.get("/api/path/fallback")
async def path_fallback(src_name: str = Query(default=""), tgt_name: str = Query(default="")):
    """Live last-resort lookup for a pair the primary graph can't connect
    at all -- called by the client as a separate round-trip after /api/path
    comes back empty (mirrors /api/narrative's pattern: a GDELT search plus
    a Haiku classification call can take a few seconds and must never block
    the fast path). See mentioned_with_fallback.py for why this queries
    GDELT live instead of pre-loading MENTIONED_WITH data into the graph."""
    if not src_name or not tgt_name:
        return {"error": "Both src_name and tgt_name required"}
    src_node = _resolve_name(src_name.strip())
    tgt_node = _resolve_name(tgt_name.strip())
    if not src_node or not tgt_node:
        return {"error": "src_name or tgt_name not found"}

    import asyncio
    loop = asyncio.get_event_loop()
    result = await loop.run_in_executor(
        None, mentioned_with_fallback.get_fallback_path,
        src_node, tgt_node, str(DATA_DIR / "mentioned_with_cache.db"))

    if not result.get("found"):
        return {"paths": [], "src_found": True, "tgt_found": True, "fallback_checked": True,
                "fallback_unavailable": result.get("unavailable", False)}

    category = result["category"]
    prob = _CATEGORY_PROB.get(category, 0.05)
    path_prob, link_comp, fwd_comp = _path_probability([prob])
    guided_prob, _gl, guided_fwd = _path_probability_guided([prob])
    src_label, tgt_label = _get_label(src_node), _get_label(tgt_node)
    path_obj = {
        "length": 1,
        "probability": round(path_prob, 6),
        "link_prob": round(link_comp, 6),
        "forward_prob": round(fwd_comp, 6),
        "guided_probability": round(guided_prob, 6),
        "guided_band": _viability_band(guided_prob),
        "guided_prob_label": _one_in(guided_prob),
        "n_relays": 0,
        "forward_rate": _FORWARD_PROB,
        "prob_label": _one_in(path_prob),
        "band": _viability_band(path_prob),
        "path": [
            {"node": src_node, "label": src_label, "relation": category, "prob": round(prob, 4),
             "cats": [category], "deceased": None, "sci": _get_node_sci(src_label), "org": _label_is_org(src_label)},
            {"node": tgt_node, "label": tgt_label, "relation": None, "prob": None,
             "cats": None, "deceased": None, "sci": _get_node_sci(tgt_label), "org": _label_is_org(tgt_label)},
        ],
        "fallback": True,
        "fallback_evidence": {
            "source_url": result["source_url"],
            "article_title": result["article_title"],
            "article_date": result["article_date"],
            "reason": result["reason"],
        },
    }
    return {"paths": [path_obj], "src_found": True, "tgt_found": True, "fallback_checked": True}


@app.post("/api/narrative")
async def narrative(req: NarrativeRequest):
    """Generates (or returns the cached) AI narrative for a path the client
    already has from /api/path -- takes the path data directly instead of
    src/tgt so it doesn't have to redo the graph search. Runs the blocking
    Gemini call in a thread so it can't stall other requests on this worker
    the way it used to when this ran inline in /api/path."""
    path_obj = {"path": req.path, "length": req.length, "guided_probability": req.guided_probability}
    import asyncio
    loop = asyncio.get_event_loop()
    narrative_text = await loop.run_in_executor(None, _generate_and_cache_narrative, path_obj)
    return {"narrative": narrative_text}

@app.get("/api/relation-info")
async def relation_info(rtype: str = Query(default="")):
    info = RELATION_INFO.get(rtype)
    if info:
        return info
    return {"title": rtype, "desc": "Relationship type from document analysis or data extraction."}

@app.get("/api/category-info")
async def category_info(cat: str = Query(default="")):
    """Per-category call-acceptance probability + how it was established."""
    label, desc = _CATEGORY_DESC.get(cat, (cat, "Uncategorized relationship; treated as weak evidence."))
    return {
        "category": cat,
        "label": label,
        "probability": _CATEGORY_PROB.get(cat, _CATEGORY_PROB.get("OTHER", 0.05)),
        "desc": desc,
    }

@app.get("/api/entity")
async def entity_info(request: Request, name: str = Query(default=""),
                      limit: int = Query(default=12, ge=1, le=40)):
    """Identity card for a single name: who this person is connected to,
    so a user can tell two same-named people apart before running a path
    (e.g. which "Louis Cohen"). Graph-only and instant -- no network
    calls. Live news headlines are a separate opt-in round-trip
    (/api/entity/news), never fetched inline here."""
    if _is_guest(request):
        # guests: public names only, and only their public connections
        if not _guest_safe_name(name):
            return {"found": False}
        if _demo_rate_limited(request, "guest_entity"):
            return _guest_limited()
        info = _entity_info(name, 40)
        if not info.get("found") or not _guest_safe_name(info.get("name")):
            return {"found": False}
        conns = [c for c in info["connections"] if _guest_safe_name(c.get("name")) and _guest_safe_name(c.get("label"))]
        info["connections"] = conns[:limit]
        info["aliases"] = [a for a in info.get("aliases") or [] if _guest_safe_name(a)]
        return info
    return _entity_info(name, limit)


def _entity_info(name, limit=12):
    q = name.strip()
    if not q:
        return {"found": False}
    node = _resolve_name(q)
    if not node:
        return {"found": False}
    label = _get_label(node)
    entry = _get_search_entry(label) or _get_search_entry(node) or {}

    conns = []
    total = 0
    # igraph is the production backend (PATHFINDER_BACKEND default). Only
    # it exposes a cheap per-node incidence scan; other backends just get
    # the header fields (name/sci/aliases) with an empty connection list.
    if _PATHFINDER_BACKEND == "igraph":
        _load_igraph()
        if _igraph_graph is not None:
            idx = _igraph_name_to_idx.get(node)
            if idx is None:
                idx = _igraph_name_to_idx.get(label)
            if idx is not None:
                # Collapse parallel edges to one row per neighbour, keeping
                # the highest-probability relation (same "best category"
                # rule the pathfinder uses when decoding a step).
                best = {}
                for eid in _igraph_graph.incident(idx):
                    e = _igraph_graph.es[eid]
                    other = e.target if e.source == idx else e.source
                    if other == idx:
                        continue  # skip any self-loop
                    oname = _igraph_nodes[other]
                    p = float(_igraph_prob[eid])
                    if oname not in best or p > best[oname][0]:
                        mask = int(_igraph_cats_mask[eid])
                        cats = [_igraph_cats_vocab[b] for b in range(len(_igraph_cats_vocab)) if mask & (1 << b)]
                        rel = max(cats, key=lambda c: _CATEGORY_PROB.get(c, 0.0)) if cats else None
                        best[oname] = (p, rel)
                total = len(best)
                for oname, (p, rel) in sorted(best.items(), key=lambda kv: -kv[1][0])[:limit]:
                    olabel = _get_label(oname)
                    rel_label = None
                    if rel:
                        rel_label = (_CATEGORY_DESC.get(rel) or (None,))[0] \
                            or (RELATION_INFO.get(rel) or {}).get("title") \
                            or rel.replace("_", " ").title()
                    conns.append({
                        "name": oname,
                        "label": olabel,
                        "relation": rel,
                        "relation_label": rel_label,
                        "prob": round(p, 4),
                        "is_org": not _looks_like_person(olabel),
                        "sci": _get_node_sci(olabel),
                    })

    return {
        "found": True,
        "name": label,
        "node": node,
        "sci": entry.get("sci", _get_node_sci(label)),
        "degree": entry.get("degree", total),
        "aliases": entry.get("aliases", []),
        "total_connections": total,
        "connections": conns,
    }


@app.get("/api/entity/news")
async def entity_news(request: Request, name: str = Query(default="", max_length=200)):
    """Opt-in live GDELT headline lookup for one name -- the "get more
    information" action on the identity card. Its own round-trip because
    the GDELT DOC query can take several seconds (same reasoning as
    /api/narrative and /api/path/fallback); /api/entity never calls it."""
    q = name.strip()
    if not q:
        return {"name": q, "articles": [], "unavailable": False}
    if _is_guest(request):
        if not _guest_safe_name(q):
            return {"name": q, "articles": [], "unavailable": False}
        if _demo_rate_limited(request, "guest_news"):
            return _guest_limited()
    import asyncio
    loop = asyncio.get_event_loop()
    res = await loop.run_in_executor(None, mentioned_with_fallback.get_single_name_news, q)
    return {
        "name": q,
        "articles": [
            {"url": a["url"], "title": a["title"], "date": (a.get("seendate") or "")[:8]}
            for a in res.get("articles", [])
        ],
        "unavailable": res.get("unavailable", False),
    }


@app.get("/api/methodology")
async def methodology():
    return {"text": _METHODOLOGY}

# --- USER CONTRIBUTION & QUALITY CONTROL (MVP PHASE 1) ---

class ExtractRequest(BaseModel):
    text: str = Field(..., min_length=10, max_length=15000)

@app.post("/api/extract-proof")
async def extract_proof(req: ExtractRequest):
    try:
        import requests
        google_key = _get_google_key()
        if not google_key:
            return JSONResponse(status_code=500, content={"success": False, "error": "Google API key not found in server environment."})
            
        url = f"https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent?key={google_key}"
        
        prompt = f"""
Analyze the following unstructured raw text containing an AI chat transcript or proof of a connection between two entities.
Extract the core relationship connection.

Format the output strictly as a JSON object matching this schema (do NOT wrap in markdown codeblocks or quotes):
{{
  "subject": "The main person or organization A (proper capitalization, e.g. Bonnie R. Cohen)",
  "predicate": "The exact relationship predicate from this controlled list: FAMILY, FRIEND, EMPLOYMENT, CO_DIRECTOR, CO_OFFICER, CO_EXECUTIVE, MEMBERSHIP, ADVISORY, DONATION, LOBBYING, TRAVEL_MET, PUBLIC_OFFICE",
  "object": "The secondary person or organization B (proper capitalization, e.g. Louis R. Cohen)",
  "source_name": "The authoritative source publication, book, record, or site (e.g. U.S. Senate Confirmation Questionnaire)",
  "source_url": "The source URL link if mentioned in text (or empty string if not found)",
  "snippet": "A brief quote, sentence, or snippet from the text proving this connection"
}}
Ensure the returned JSON is valid and matches the fields exactly. If multiple relationships are mentioned, extract the strongest or most specific one.

Text to analyze:
---
{req.text}
---
"""
        headers = {"Content-Type": "application/json"}
        payload = {
            "contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": {"responseMimeType": "application/json"}
        }
        
        response = requests.post(url, json=payload, headers=headers, timeout=30)
        if response.status_code != 200:
            logger.error("Gemini API error in extract-proof: %s", response.text)
            return JSONResponse(status_code=500, content={"success": False, "error": "AI extraction service error (see server logs)"})

        data = response.json()
        content_text = data["candidates"][0]["content"]["parts"][0]["text"].strip()
        parsed = json.loads(content_text)
        return {"success": True, "claim": parsed}
    except Exception:
        logger.exception("extract-proof failed")
        return JSONResponse(status_code=500, content={"success": False, "error": "extraction failed (see server logs)"})

class TesterInviteRequest(BaseModel):
    invitee_email: str = Field(..., min_length=3, max_length=255)
    invitee_name: Optional[str] = Field(default=None, max_length=255)
    inviter_email: Optional[str] = Field(default=None, max_length=255)
    inviter_name: Optional[str] = Field(default=None, max_length=255)
    subject: Optional[str] = Field(default=None, max_length=500)
    body: Optional[str] = Field(default=None, max_length=20000)
    sent_at: Optional[str] = None

class TesterFeedbackRequest(BaseModel):
    tester_email: str = Field(..., min_length=3, max_length=255)
    feedback_text: str = Field(..., min_length=3, max_length=20000)
    source: str = Field(default="forwarded_email", max_length=50)
    subject: Optional[str] = Field(default=None, max_length=500)
    received_at: Optional[str] = None
    category: Optional[str] = Field(default=None, max_length=50)
    raw_payload: Optional[str] = Field(default=None, max_length=50000)

class TesterNoteRequest(BaseModel):
    tester_email: str = Field(..., min_length=3, max_length=255)
    note_text: str = Field(..., min_length=3, max_length=20000)
    author_email: Optional[str] = Field(default=None, max_length=255)
    source: str = Field(default="conversation_note", max_length=50)
    noted_at: Optional[str] = None

class LegalTriggerRequest(BaseModel):
    source_url: str
    
def _get_pipeline_db_path() -> str:
    path = r"C:\Users\johnk\data\pipeline_cache.db"
    if os.path.exists(path):
        return path
    local_path = os.path.join(os.path.dirname(__file__), "data", "pipeline_cache.db")
    if os.path.exists(local_path):
        return local_path
    parent_path = os.path.join(os.path.dirname(os.path.dirname(__file__)), "data", "pipeline_cache.db")
    return parent_path

class ReviewRequest(BaseModel):
    reviewed_by: Optional[str] = None
    status: str = Field(..., description="approved, rejected, needs_review, resolved, archived")
    note: Optional[str] = None

class ResolveRequest(BaseModel):
    resolved_by: Optional[str] = None
    resolution_note: Optional[str] = None

@app.post("/api/test-department/invite-bcc")
async def td_invite_bcc(req: TesterInviteRequest):
    db_path = _test_department_db_path()
    event_id = td_record_invitation(
        db_path,
        invitee_email=req.invitee_email,
        invitee_name=req.invitee_name,
        inviter_email=req.inviter_email,
        inviter_name=req.inviter_name,
        subject=req.subject,
        body=req.body,
        sent_at=req.sent_at,
    )
    
    # SMTP Email Integration (SPEC 1)
    # Use top-level send_email import
    subject = req.subject or "Invitation to test sixdegrees.net"
    html_content = req.body or f"<p>You have been invited to test sixdegrees.net by {req.inviter_name or 'a team member'}.</p>"
    text_content = f"You have been invited to test sixdegrees.net by {req.inviter_name or 'a team member'}."
    
    res = send_email(req.invitee_email, subject, html_content, text_content)
    delivery_status = "sent" if res["success"] else "failed"
    msg_id = res.get("message_id")
    
    try:
        conn = db.connect(db_path)
        conn.execute(
            "UPDATE testers SET invite_delivery_status = ?, invite_message_id = ? WHERE email = ?",
            (delivery_status, msg_id, req.invitee_email.strip().lower())
        )
        conn.commit()
        conn.close()
    except Exception as e:
        print(f"[invite-bcc] Error updating testers delivery status: {e}")
        
    return {
        "success": True, 
        "event_id": event_id, 
        "delivery_status": delivery_status, 
        "message_id": msg_id
    }

def _notify_operator_of_new_case(category: str, tester_email: str, feedback_text: str, feedback_id: int) -> dict:
    """Email the operator (not the submitter) when new feedback opens a
    case -- previously nothing alerted the operator at all; the queue had
    to be polled manually via /api/test-department/summary. Includes an
    automated first-pass diagnosis (Gemini) when a key is configured --
    "repair" is scoped to diagnosis only, never automated changes to data
    or services; the operator still decides and takes any actual fix."""
    operator_email = os.environ.get("OPERATOR_EMAIL")
    if not operator_email:
        return {"success": False, "error": "OPERATOR_EMAIL not configured"}
    subject = f"[sixdegrees] New {category} report from {tester_email}"
    snippet = feedback_text.strip()[:500]
    diagnosis = _get_feedback_diagnosis(category, feedback_text)
    diagnosis_html = (
        f"<p><strong>Automated diagnosis:</strong><br>{html.escape(diagnosis).replace(chr(10), '<br>')}</p>"
        if diagnosis else "<p><em>Automated diagnosis unavailable (no API key configured, or the call failed).</em></p>"
    )
    diagnosis_text = f"\n\nAutomated diagnosis:\n{diagnosis}" if diagnosis else "\n\n(Automated diagnosis unavailable.)"
    html_body = (
        f"<p>New tester feedback opened a <strong>{html.escape(category)}</strong> case "
        f"(feedback #{feedback_id}).</p>"
        f"<p><strong>From:</strong> {html.escape(tester_email)}</p>"
        f"<p><strong>Feedback:</strong> {html.escape(snippet)}</p>"
        f"{diagnosis_html}"
        f"<p>View the queue: /api/test-department/summary</p>"
    )
    text = f"New {category} case from {tester_email} (feedback #{feedback_id}):\n\n{snippet}{diagnosis_text}\n\nView the queue: /api/test-department/summary"
    return send_email(operator_email, subject, html_body, text)

def _notify_operator_of_new_submission(item_type: str, subject: str, body: str, submitter_email: Optional[str]) -> dict:
    """Email the operator when a new suggestion/dispute/add-me submission
    lands in service_items -- previously nothing alerted anyone on new
    submissions (only on review/resolve, which never happened because no one
    knew to look): confirmed real user Add Me submissions sitting unreviewed
    for days with no signal to either party. Mirrors
    _notify_operator_of_new_case's pattern for tester feedback."""
    operator_email = os.environ.get("OPERATOR_EMAIL")
    if not operator_email:
        return {"success": False, "error": "OPERATOR_EMAIL not configured"}
    email_subject = f"[sixdegrees] New {item_type} submission"
    from_line = html.escape(submitter_email or "anonymous")
    body_snippet = html.escape(body.strip()[:500])
    html_body = (
        f"<p>New <strong>{html.escape(item_type)}</strong> submitted for review.</p>"
        f"<p><strong>From:</strong> {from_line}</p>"
        f"<p><strong>Subject:</strong> {html.escape(subject)}</p>"
        f"<p><strong>Details:</strong> {body_snippet}</p>"
        f"<p>Review the queue: /api/service/queue?status=new</p>"
    )
    text = (f"New {item_type} from {submitter_email or 'anonymous'}:\n\n{subject}\n{body.strip()[:500]}"
            f"\n\nReview the queue: /api/service/queue?status=new")
    return send_email(operator_email, email_subject, html_body, text)


@app.post("/api/test-department/feedback")
async def td_feedback(req: TesterFeedbackRequest):
    feedback_id = td_add_feedback(
        _test_department_db_path(),
        tester_email=req.tester_email,
        feedback_text=req.feedback_text,
        source=req.source,
        subject=req.subject,
        received_at=req.received_at,
        category=req.category,
        raw_payload=req.raw_payload,
    )
    category = req.category or td_classify_feedback(req.feedback_text)
    operator_notified = False
    if category in TD_CASE_OPEN_CATEGORIES:
        try:
            result = _notify_operator_of_new_case(category, req.tester_email, req.feedback_text, feedback_id)
            operator_notified = bool(result.get("success"))
        except Exception as e:
            # A notification failure must never fail the feedback submission
            # itself -- the feedback is already durably stored either way.
            print(f"[operator-notify] Error sending operator alert: {e}")
    return {"success": True, "feedback_id": feedback_id, "category": category, "operator_notified": operator_notified}

@app.post("/api/test-department/note")
async def td_note(req: TesterNoteRequest):
    note_id = td_add_note(
        _test_department_db_path(),
        tester_email=req.tester_email,
        note_text=req.note_text,
        author_email=req.author_email,
        source=req.source,
        noted_at=req.noted_at,
    )
    return {"success": True, "note_id": note_id}

@app.get("/api/test-department/testers/{tester_email}")
async def td_tester_snapshot(tester_email: str):
    try:
        return td_get_tester_snapshot(_test_department_db_path(), tester_email)
    except KeyError:
        return JSONResponse(status_code=404, content={"error": "tester not found"})

@app.get("/api/test-department/summary")
async def td_summary():
    items = td_list_attention_queue(_test_department_db_path())
    counts = {}
    for item in items:
        counts[item["status"]] = counts.get(item["status"], 0) + 1
    return {"counts": counts, "total": len(items), "queue": items[:25]}

@app.post("/api/legal/trigger-review")
async def trigger_legal_review(req: LegalTriggerRequest):
    # 1. Fetch live ToS (placeholder for logic)
    import requests
    try:
        r = requests.get(req.source_url, timeout=10)
        r.raise_for_status()
        raw_text = r.text
        
        # 2. Check for changes
        from webapp.legal_compliance import check_for_changes, register_obligation
        legal_db_path = DATA_DIR / "legal_compliance.db"
        test_dept_db_path = DATA_DIR / "test_department.db"
        
        change = check_for_changes(str(legal_db_path), req.source_url, raw_text)
        if change:
            # Save the current terms hash so future calls detect real changes
            register_obligation(str(legal_db_path), req.source_url, raw_text, {})
            # Also log as a legal_review item in service_items (Phase 1/2)
            try:
                conn = db.connect(str(test_dept_db_path))
                conn.execute("""
                    INSERT INTO service_items (item_type, status, priority, subject, body, submitter_email, metadata)
                    VALUES ('legal_review', 'needs_review', 'high', ?, ?, 'legal@sixdegrees.net', ?)
                """, (
                    f"Legal Compliance: Terms changed for {req.source_url}",
                    f"Obligation changes detected: {json.dumps(change)}",
                    json.dumps({"source_url": req.source_url, "change": change})
                ))
                conn.commit()
                conn.close()
            except Exception as le:
                print(f"[legal] Error logging service item: {le}")
                
            return {"success": True, "status": "change_detected", "change": change}

        return {"success": True, "status": "no_change"}
    except Exception:
        logger.exception("legal trigger-review failed for %r", req.source_url)
        return JSONResponse(status_code=500, content={"error": "legal review check failed (see server logs)"})

class SuggestionRequest(BaseModel):
    subject: str = Field(..., min_length=2, max_length=100)
    predicate: str = Field(..., min_length=2, max_length=50)
    object: str = Field(..., min_length=2, max_length=100)
    source_name: str = Field(..., min_length=2, max_length=100)
    source_url: str = Field(...)
    snippet: str = Field(..., min_length=5, max_length=1000)
    email: Optional[str] = None

class DisputeRequest(BaseModel):
    edge_key: str = Field(..., min_length=2, max_length=250)
    reason: str = Field(..., min_length=5, max_length=1000)
    source_url: Optional[str] = None
    email: Optional[str] = None

class AddMeRequest(BaseModel):
    person_name: str = Field(..., min_length=2, max_length=100)
    # "contacts" (default, phone contacts / vCard) or "linkedin" (imported
    # LinkedIn connections) -- anything else falls back to "contacts" rather
    # than rejecting the request, since this only selects which predicate/
    # copy to use, not a trust boundary (see add_me() below).
    source: str = "contacts"
    # Visible by default since 2026-11-27; the import screen's "Make these
    # links visible" box sends false when unticked.
    visible: bool = True

class QuestionRequest(BaseModel):
    question: str = Field(..., min_length=5, max_length=500)
    email: Optional[str] = None

@app.post("/api/ask-question")
async def ask_question(req: QuestionRequest, request: Request):
    """Free-text PageRank/comparison questions, answered asynchronously by
    the Q&A worker (_qa_worker_tick(), a background loop kicked off from
    startup()) -- not live. Deliberately skips
    _notify_operator_of_new_submission() (unlike suggest/dispute): this queue
    is worked by the worker, not a human reviewer, so an operator email per
    question would just be noise."""
    try:
        email = _request_user_email(request) or req.email
        db_path = _test_department_db_path()
        conn = db.connect(db_path)
        c = conn.cursor()
        c.execute("""
            INSERT INTO service_items (item_type, status, priority, subject, body, submitter_email)
            VALUES ('qa_question', 'new', 'normal', ?, ?, ?)
        """, (req.question.strip()[:100], req.question.strip(), email))
        conn.commit()
        conn.close()
        return {"success": True, "message": (
            "Thanks! We'll compute a real answer and add it to the ticker within 24 hours"
            + (" and email it to you." if email else ". Leave an email next time to get it sent directly.")
        )}
    except Exception:
        logger.exception("ask-question failed")
        return JSONResponse(status_code=500, content={"success": False, "error": "submission failed (see server logs)"})


# --- Q&A worker: background asyncio loop, started from startup() ---------
#
# Runs inside this same deployed process rather than as a separate local
# script + Windows Task Scheduler job (the original design) -- confirmed
# 2026-09-02 that this local machine has neither ANTHROPIC_API_KEY nor SMTP
# credentials configured (only the deployed app does), so a local worker
# would need its own new secrets-management story for no real benefit. This
# way it reuses the exact credentials and data-loading already working here.
#
# Two-call compute-then-phrase pattern (same principle as
# mentioned_with_fallback.py / _generate_path_narrative()): Call 1 classifies
# the free-text question into a fixed template + extracts name(s); the
# answer's actual number(s) ALWAYS come from real code reading
# search_index.json.gz / group_rankings.json.gz, never from the LLM, so a
# hallucinated PageRank claim can never go out under the site's name. A
# failed lookup (name not found) is treated as unanswerable even when
# classification "succeeded" -- covers a hallucinated/misspelled name from
# Call 1. Call 2 (only if answerable) phrases the computed fact(s) as one
# ticker-voice sentence.
QA_HAIKU_MODEL = "claude-haiku-4-5"
QA_MONTHLY_CALL_CAP = 1000  # ~500 questions at up to 2 calls each
QA_WORKER_INTERVAL_SECONDS = 600  # not live -- a 10min poll is plenty
QA_BATCH_SIZE = 5  # bound cost/time per tick


def _qa_classify(question: str, group_names: list) -> Optional[dict]:
    """Call 1. Returns None on any failure (no API key, network error, bad
    JSON) -- caller treats that the same as UNANSWERABLE."""
    api_key = mentioned_with_fallback._get_anthropic_key()
    if not api_key:
        return None
    try:
        import anthropic
    except ImportError:
        return None
    group_list = "\n".join(f"- {g}" for g in group_names)
    prompt = (
        f'A visitor to a network-analysis site asked: "{question}"\n\n'
        f"The site can answer PageRank/network-reach questions about individual people (by "
        f"name) and about these organizations (match ONLY to one of these exact names -- do "
        f"not invent one that isn't listed):\n{group_list}\n\n"
        f'Classify the question into exactly one template and respond with ONLY a JSON '
        f"object, no other text:\n"
        f'  {{"template": "TOP_PAGERANK"}}\n'
        f'  {{"template": "PERSON_LOOKUP", "person": "<name>"}}\n'
        f'  {{"template": "GROUP_LOOKUP", "group": "<exact org name from the list>"}}\n'
        f'  {{"template": "PERSON_VS_PERSON", "person_a": "<name>", "person_b": "<name>"}}\n'
        f'  {{"template": "GROUP_VS_GROUP", "group_a": "<exact org name>", "group_b": "<exact org name>"}}\n'
        f'  {{"template": "PERSON_VS_GROUP", "person": "<name>", "group": "<exact org name>"}}\n'
        f'  {{"template": "UNANSWERABLE", "reason": "<one short sentence>"}}\n'
        f"Use UNANSWERABLE if the question isn't about PageRank/influence/network reach of a "
        f"person or one of the listed orgs, or doesn't name anyone/anything specific enough."
    )
    try:
        client = anthropic.Anthropic(api_key=api_key)
        response = client.messages.create(
            model=QA_HAIKU_MODEL, max_tokens=200,
            messages=[{"role": "user", "content": prompt}],
        )
        text = next((b.text for b in response.content if b.type == "text"), "").strip()
        if text.startswith("```"):
            text = text.strip("`").lstrip("json").strip()
        return json.loads(text)
    except Exception:
        logger.exception("qa-worker: classify call failed")
        return None


def _qa_find_group(name: Optional[str]) -> Optional[dict]:
    name_l = (name or "").strip().lower()
    if not name_l:
        return None
    groups = _load_group_rankings()
    for g in groups:
        if g["name"].lower() == name_l:
            return g
    for g in groups:
        if name_l in g["name"].lower() or g["name"].lower() in name_l:
            return g
    return None


def _qa_find_person(name: Optional[str]) -> Optional[dict]:
    """_find_entry()'s top hit, gated by a confidence check specific to this
    caller. _find_entry() intentionally has a permissive slow-path tier (any
    partial token overlap) tuned for typeahead-as-you-type UX, where a loose
    match still helps a human scanning a dropdown -- but a Q&A answer is
    unattended and goes out under the site's name, so it needs a much
    stronger bar. Confirmed via smoke test 2026-09-02: an unresolvable
    classifier query ("Not A Real Person Xyz123") matched a run-on data-
    artifact "name" ("Credit Abuse Resistance Education Corp., ... founded
    by person reporting...") purely because both strings contain the word
    "person" -- exactly the false-positive this guards against."""
    q = (name or "").strip().lower()
    if not q:
        return None
    matches = _find_entry(name.strip())
    if not matches:
        return None
    top = matches[0]
    canon_l = top["canonical"].lower()
    if canon_l == q:
        return top
    if len(canon_l.split()) > 5:
        return None  # real person/org names aren't run-on sentences
    q_tokens = set(q.split())
    canon_tokens = set(canon_l.split())
    if not q_tokens:
        return None
    overlap = len(q_tokens & canon_tokens) / len(q_tokens)
    return top if overlap >= 0.5 else None


def _qa_compute(classified: dict):
    """Dispatch on the classified template to real code (never the LLM).
    Returns a small dict of computed facts for _qa_phrase() to embed, or
    None if unanswerable (bad template, or any referenced name/org doesn't
    resolve)."""
    template = classified.get("template")

    if template == "TOP_PAGERANK":
        _load_search()
        people = [
            (e, meta) for e, meta in zip(_search_index, _search_index_meta)
            if meta[2]  # meta = (canon_lower, tokens, is_person)
        ]
        if not people:
            return None
        top = max(people, key=lambda pm: (pm[0]["sci"], pm[0]["degree"]))[0]
        return {"kind": "top_pagerank", "name": top["canonical"]}

    if template == "PERSON_LOOKUP":
        p = _qa_find_person(classified.get("person"))
        if not p:
            return None
        return {"kind": "person_lookup", "name": p["canonical"], "sci": p["sci"], "degree": p["degree"]}

    if template == "GROUP_LOOKUP":
        g = _qa_find_group(classified.get("group"))
        if not g:
            return None
        return {"kind": "group_lookup", "name": g["name"], "percentile": g["percentile"],
                "reach": g["external_neighbor_count"]}

    if template == "PERSON_VS_PERSON":
        a = _qa_find_person(classified.get("person_a"))
        b = _qa_find_person(classified.get("person_b"))
        if not a or not b or a["canonical"] == b["canonical"]:
            return None
        higher, lower = (a, b) if a["sci"] >= b["sci"] else (b, a)
        return {"kind": "person_vs_person", "higher_name": higher["canonical"], "higher_degree": higher["degree"],
                "lower_name": lower["canonical"], "lower_degree": lower["degree"]}

    if template == "GROUP_VS_GROUP":
        a = _qa_find_group(classified.get("group_a"))
        b = _qa_find_group(classified.get("group_b"))
        if not a or not b or a["name"] == b["name"]:
            return None
        # Rank by raw pagerank, not percentile -- confirmed 2026-09-02 that
        # nearly all groups land at percentile=100 (a handful of high-reach
        # synthetic nodes among ~847K real ones all round into the top
        # bucket), which would make ">=" an arbitrary tiebreak even though
        # the real pageranks are clearly differentiated. See
        # build_crawlie_facts.py's group_facts() for the same fix.
        higher, lower = (a, b) if a["pagerank"] >= b["pagerank"] else (b, a)
        return {"kind": "group_vs_group", "higher_name": higher["name"], "higher_reach": higher["external_neighbor_count"],
                "lower_name": lower["name"], "lower_reach": lower["external_neighbor_count"]}

    if template == "PERSON_VS_GROUP":
        p = _qa_find_person(classified.get("person"))
        g = _qa_find_group(classified.get("group"))
        if not p or not g:
            return None
        return {"kind": "person_vs_group", "person_name": p["canonical"], "person_sci": p["sci"],
                "group_name": g["name"], "group_percentile": g["percentile"]}

    return None


def _qa_phrase(fact: dict, style_anchor_facts: list) -> Optional[str]:
    """Call 2. Embeds the already-computed fact dict as literal context (the
    LLM only phrases, never invents numbers) plus 1-2 existing ticker
    sentences as a style anchor. Returns None on any failure -- caller falls
    back to a plain, ungenerated sentence built from the fact dict directly
    (see _qa_process_one()), so an LLM outage never blocks an answer."""
    api_key = mentioned_with_fallback._get_anthropic_key()
    if not api_key:
        return None
    try:
        import anthropic
    except ImportError:
        return None
    anchors = "\n".join(f"- {s}" for s in style_anchor_facts[:2])
    prompt = (
        f"Write ONE short, factual sentence for a homepage news-ticker, in the same voice as "
        f"these existing examples:\n{anchors}\n\n"
        f"Use ONLY these facts (do not add, guess, or round any number not given):\n{json.dumps(fact)}\n\n"
        f"Respond with ONLY the sentence, no quotes, no preamble."
    )
    try:
        client = anthropic.Anthropic(api_key=api_key)
        response = client.messages.create(
            model=QA_HAIKU_MODEL, max_tokens=100,
            messages=[{"role": "user", "content": prompt}],
        )
        text = next((b.text for b in response.content if b.type == "text"), "").strip().strip('"')
        return text or None
    except Exception:
        logger.exception("qa-worker: phrase call failed")
        return None


def _qa_fallback_sentence(fact: dict) -> str:
    """Plain-English sentence built directly from the fact dict, used when
    _qa_phrase() is unavailable/fails -- never blocks an answer on the LLM."""
    kind = fact["kind"]
    if kind == "top_pagerank":
        return f"{fact['name']} currently has the highest PageRank in the entire network."
    if kind == "person_lookup":
        return f"{fact['name']} has {fact['degree']:,} contacts and ranks in the {fact['sci']}th percentile by PageRank."
    if kind == "group_lookup":
        return f"The {fact['name']} reaches {fact['reach']:,} people outside itself — the {fact['percentile']}th percentile of network reach."
    if kind == "person_vs_person":
        return (f"{fact['higher_name']} ({fact['higher_degree']:,} contacts) outranks "
                f"{fact['lower_name']} ({fact['lower_degree']:,} contacts) in PageRank.")
    if kind == "group_vs_group":
        return (f"The {fact['higher_name']} (reaches {fact['higher_reach']:,} people) outranks "
                f"the {fact['lower_name']} ({fact['lower_reach']:,} people) in PageRank.")
    if kind == "person_vs_group":
        return (f"{fact['person_name']} (percentile {fact['person_sci']}) compares to the "
                f"{fact['group_name']} (percentile {fact['group_percentile']}) in PageRank.")
    return "Answer computed."


async def _qa_process_one(item: dict, conn):
    """Process a single service_items row end to end: classify, compute,
    phrase, update the row, email if requested, append to the live ticker
    feed on success. All LLM calls are best-effort -- any failure degrades
    to a plain fallback sentence or a decline, never leaves the item stuck
    in 'new' forever (marked 'resolved' either way)."""
    import asyncio
    question = item["body"]
    submitter_email = item["submitter_email"]
    group_names = [g["name"] for g in _load_group_rankings()]

    loop = asyncio.get_event_loop()
    classified = await loop.run_in_executor(None, _qa_classify, question, group_names)

    resolution_note = None
    answered = False
    if classified and classified.get("template") != "UNANSWERABLE":
        cache_conn = db.connect(str(DATA_DIR / "mentioned_with_cache.db"))
        under_cap = mentioned_with_fallback._check_and_increment_spend_cap(cache_conn, QA_MONTHLY_CALL_CAP, period_prefix="qa:")
        cache_conn.close()
        fact = await loop.run_in_executor(None, _qa_compute, classified)
        if fact and under_cap:
            crawlie_data = _load_crawlie_facts()
            phrased = await loop.run_in_executor(None, _qa_phrase, fact, crawlie_data.get("facts", []))
            resolution_note = phrased or _qa_fallback_sentence(fact)
            answered = True
        elif fact:
            resolution_note = _qa_fallback_sentence(fact)
            answered = True

    if not answered:
        reason = (classified or {}).get("reason") if classified else None
        resolution_note = (
            "We couldn't compute a specific answer to this one"
            + (f" ({reason})" if reason else "")
            + " -- try naming a specific person or one of the organizations we track."
        )

    conn.execute("""
        UPDATE service_items SET status='resolved', reviewed_by='qa-worker',
        reviewed_at=CURRENT_TIMESTAMP, resolution_note=? WHERE id=?
    """, (resolution_note, item["id"]))
    conn.commit()

    if answered:
        _append_user_submitted_fact(resolution_note)
    if submitter_email:
        subject = "Your sixdegrees.net question has an answer" if answered else "About your sixdegrees.net question"
        html_body = f"<p><strong>Your question:</strong> {question}</p><p><strong>Answer:</strong> {resolution_note}</p>"
        try:
            # send_email() does NOT raise on failure (e.g. missing SMTP
            # creds) -- it returns {"success": False, "error": ...}. Confirmed
            # 2026-09-02: the try/except alone silently missed this for the
            # first real test question (DB update + ticker append both
            # succeeded, no email ever arrived, no exception logged either).
            #
            # 2026-09-03: send_email() is synchronous smtplib (blocking network
            # I/O, up to several seconds for connect+starttls+login+sendmail),
            # and was being called directly here instead of via
            # run_in_executor like the LLM calls above it in this same
            # function -- meaning it blocked the ONE FastAPI event loop thread
            # for the whole app, not just this task. Confirmed intermittent
            # real-world failure (item 74 emailed fine, item 75 -- identical
            # code path, same day -- silently didn't) is consistent with a
            # platform health-check/restart landing mid-blocking-call, right
            # after the DB commit above but before the send finishes. Fixed by
            # moving it off the event loop thread; not fully proven as root
            # cause without server-log access, but a real bug regardless.
            result = await loop.run_in_executor(None, send_email, submitter_email, subject, html_body)
            if not result.get("success"):
                logger.warning("qa-worker: email send returned failure for item_id=%s: %s",
                                item["id"], result.get("error"))
        except Exception:
            logger.exception("qa-worker: email send failed for item_id=%s", item["id"])


async def _qa_worker_tick():
    """One poll of the qa_question queue -- called periodically by
    _qa_worker_loop(). A small bounded batch per tick (QA_BATCH_SIZE), not
    the whole queue, so one slow LLM call can't stall the loop indefinitely."""
    try:
        db_path = _test_department_db_path()
        conn = db.connect(db_path)
        rows = conn.execute(
            "SELECT * FROM service_items WHERE item_type='qa_question' AND status='new' "
            "ORDER BY created_at ASC LIMIT ?", (QA_BATCH_SIZE,)
        ).fetchall()
        for row in rows:
            item = dict(row)
            try:
                await _qa_process_one(item, conn)
            except Exception:
                logger.exception("qa-worker: failed processing item_id=%s", item.get("id"))
        conn.close()
    except Exception:
        logger.exception("qa-worker: tick failed")


async def _qa_worker_loop():
    """Background loop kicked off from startup() -- see module note above
    _qa_classify() for why this runs in-process instead of a separate local
    script + scheduled task.

    Tick FIRST, then sleep -- deliberately not sleep-then-tick. Confirmed
    2026-09-02: a real submitted question sat untouched (status='new',
    reviewed_at=null) for 24+ min in production, well past two 10-min
    cycles under any reasonable startup-alignment. App Platform apparently
    doesn't guarantee this process stays continuously warm between requests
    (this project already has a documented "send a warm-up request after
    deploy" pattern for exactly that reason) -- a sleep-first loop needs a
    full uninterrupted 600s of uptime before its very first tick, which a
    process that gets recycled between requests may never accumulate. A
    short-lived process still gets one real chance to drain the queue this
    way, on every cold start."""
    import asyncio
    while True:
        await _qa_worker_tick()
        await asyncio.sleep(QA_WORKER_INTERVAL_SECONDS)



@app.post("/api/suggest-link")
async def suggest_link(req: SuggestionRequest, request: Request):
    try:
        email = _request_user_email(request) or req.email
        db_path = _test_department_db_path()
        conn = db.connect(db_path)
        c = conn.cursor()
        
        # 1. Legacy insert
        c.execute("""
            INSERT INTO claims (subject, predicate, object, source_name, source_url, snippet, user_email)
            VALUES (?, ?, ?, ?, ?, ?, ?)
        """, (req.subject.strip(), req.predicate.strip(), req.object.strip(), req.source_name.strip(), req.source_url.strip(), req.snippet.strip(), email))
        
        # 2. Unified service_items insert
        meta = json.dumps({
            "subject": req.subject.strip(),
            "predicate": req.predicate.strip(),
            "object": req.object.strip(),
            "source_name": req.source_name.strip(),
            "source_url": req.source_url.strip(),
            "snippet": req.snippet.strip()
        })
        c.execute("""
            INSERT INTO service_items (item_type, status, priority, subject, body, submitter_email, metadata)
            VALUES ('suggestion', 'new', 'normal', ?, ?, ?, ?)
        """, (f"Suggestion: {req.subject.strip()} {req.predicate.strip()} {req.object.strip()}", req.snippet.strip(), email, meta))
        
        conn.commit()
        conn.close()
        try:
            _notify_operator_of_new_submission(
                "suggestion", f"{req.subject.strip()} {req.predicate.strip()} {req.object.strip()}",
                req.snippet.strip(), email)
        except Exception as e:
            print(f"[operator-notify] Error sending operator alert: {e}")
        return {"success": True, "message": "Thank you! Your connection suggestion has been submitted for review."}
    except Exception:
        logger.exception("suggest-link failed")
        return JSONResponse(status_code=500, content={"success": False, "error": "submission failed (see server logs)"})

@app.post("/api/dispute-link")
async def dispute_link(req: DisputeRequest, request: Request):
    try:
        email = _request_user_email(request) or req.email
        db_path = _test_department_db_path()
        conn = db.connect(db_path)
        c = conn.cursor()
        
        # 1. Legacy insert
        c.execute("""
            INSERT INTO disputes (edge_key, reason, source_url, user_email)
            VALUES (?, ?, ?, ?)
        """, (req.edge_key.strip(), req.reason.strip(), req.source_url.strip() if req.source_url else None, email))
        
        # 2. Unified service_items insert
        meta = json.dumps({
            "edge_key": req.edge_key.strip(),
            "reason": req.reason.strip(),
            "source_url": req.source_url.strip() if req.source_url else None
        })
        c.execute("""
            INSERT INTO service_items (item_type, status, priority, subject, body, submitter_email, edge_key, metadata)
            VALUES ('dispute', 'new', 'normal', ?, ?, ?, ?, ?)
        """, (f"Dispute: {req.edge_key.strip()}", req.reason.strip(), email, req.edge_key.strip(), meta))
        
        conn.commit()
        conn.close()
        try:
            _notify_operator_of_new_submission("dispute", req.edge_key.strip(), req.reason.strip(), email)
        except Exception as e:
            print(f"[operator-notify] Error sending operator alert: {e}")
        return {"success": True, "message": "Thank you! Your dispute/correction has been submitted for review."}
    except Exception:
        logger.exception("dispute-link failed")
        return JSONResponse(status_code=500, content={"success": False, "error": "submission failed (see server logs)"})

def _display_name_for_email(email):
    """A user's name as a graph node: their tester-profile name, else their
    email's local part tidied up ("john.kalb@..." -> "John Kalb")."""
    if not email:
        return None
    try:
        conn = db.connect(_test_department_db_path())
        row = conn.execute("SELECT name FROM testers WHERE email = ?", (email.strip().lower(),)).fetchone()
        conn.close()
        if row and row["name"] and row["name"].strip():
            return row["name"].strip()
    except Exception:
        logger.exception("tester name lookup failed")
    try:
        b = _builder_row(email.strip().lower())     # builders give their name at sign-up
        if b and b.get("name"):
            return b["name"].strip()
    except Exception:
        logger.exception("builder name lookup failed")
    local = email.split("@", 1)[0]
    parts = [p for p in re.split(r"[._\-+]+", re.sub(r"\d+", "", local)) if p]
    return " ".join(p.capitalize() for p in parts) or None


@app.get("/api/internal/user-links")
async def internal_user_links(request: Request, since_id: int = Query(default=0, ge=0)):
    """Approved user links for the nightly rebuild (graphfinder-clean
    rebuild_and_deploy.py -> sync_user_links.py). Public path (Cloudflare
    Bypass), so it answers only with the USER_LINKS_SYNC_TOKEN header and
    looks absent (404) otherwise."""
    import hmac
    token = os.environ.get("USER_LINKS_SYNC_TOKEN") or ""
    supplied = request.headers.get("X-Sync-Token") or ""
    if not token or not hmac.compare_digest(supplied.encode(), token.encode()):
        return JSONResponse(status_code=404, content={"detail": "Not Found"})
    conn = db.connect(_test_department_db_path())
    rows = conn.execute(
        "SELECT id, subject, subject_type, object, object_type, predicate, submitter_email, evidence, approved_at "
        "FROM user_links WHERE id > ? ORDER BY id LIMIT 5000", (since_id,)).fetchall()
    conn.close()
    out = {"links": [dict(r) for r in rows]}
    if since_id == 0:
        # my_links: public ones join the shared graph; deleted/withdrawn public
        # ones must leave it (the sync deletes them from the harvest DB)
        p = _ml_db()
        def shaped(l):
            return {"owner": _display_name_for_email(l["owner_email"]), "contact": l["contact"],
                    "contact_type": l.get("contact_type") or "PERSON", "relation": l["relation"], "my_link_id": l["id"]}
        out["public_links"] = [shaped(l) for l in _ml.public_links(p)]
        out["removed_links"] = [shaped(dict(l, contact_type="PERSON")) for l in _ml.removed_public_links(p)]
    return out


@app.get("/api/internal/user-links/latency")
async def internal_latency(request: Request, hours: float = Query(default=24, gt=0, le=24 * 30),
                           slow_ms: float = Query(default=3000, gt=0)):
    """Response-time percentiles per route from request_logs (written by the
    log_requests middleware), for check_latency.py (2026-10-18). Lives under
    the user-links path only because that prefix is already a Cloudflare
    Bypass; same token, and 404 without it."""
    import hmac
    token = os.environ.get("USER_LINKS_SYNC_TOKEN") or ""
    supplied = request.headers.get("X-Sync-Token") or ""
    if not token or not hmac.compare_digest(supplied.encode(), token.encode()):
        return JSONResponse(status_code=404, content={"detail": "Not Found"})
    from datetime import timedelta
    cutoff = (datetime.now(timezone.utc) - timedelta(hours=hours)).strftime("%Y-%m-%d %H:%M:%S")
    conn = db.connect(DATA_DIR / "ops_metrics.db")
    rows = conn.execute("SELECT route, latency_ms, status_code, timestamp FROM request_logs "
                        "WHERE timestamp >= ? ORDER BY id DESC LIMIT 200000", (cutoff,)).fetchall()
    conn.close()
    by_route = collections.defaultdict(list)
    slowest = []
    for r in rows:
        r = dict(r)
        by_route[r["route"]].append(r["latency_ms"])
        slowest.append(r)

    def pct(xs, p):
        return round(xs[min(len(xs) - 1, int(p / 100 * len(xs)))], 1)
    routes = []
    for route, xs in by_route.items():
        xs.sort()
        routes.append({"route": route, "n": len(xs), "p50": pct(xs, 50), "p90": pct(xs, 90),
                       "p99": pct(xs, 99), "max": round(xs[-1], 1), "slow": sum(1 for x in xs if x > slow_ms)})
    routes.sort(key=lambda d: -d["n"])
    slowest.sort(key=lambda r: -r["latency_ms"])
    shown = routes[:40] + [d for d in routes[40:] if d["slow"]]   # busiest, plus any slow one
    return {"hours": hours, "slow_ms": slow_ms, "rows": len(rows), "routes": shown,
            "slowest": [{"route": r["route"], "ms": round(r["latency_ms"]), "status": r["status_code"],
                         "at": str(r["timestamp"])} for r in slowest[:25]],
            "memory": _memory_snapshot(), "detail": _detail_status_with_disk()}


def _detail_status_with_disk():
    import shutil
    st = _detail_store.status()
    try:
        du = shutil.disk_usage(os.path.dirname(_detail_store.db_path) or ".")
        st["disk_free_mb"], st["disk_total_mb"] = round(du.free / 2**20), round(du.total / 2**20)
    except OSError:
        pass
    return st


def _memory_snapshot():
    """Container and process memory in MB (2026-10-18), for check_latency.py.
    Pss splits pages shared by the forked path workers between them, so the
    per-process numbers add up to real use; Linux only, {} elsewhere."""
    def kb_field(path, key):
        try:
            with open(path) as f:
                for line in f:
                    if line.startswith(key + ":"):
                        return int(line.split()[1])
        except OSError:
            return None
        return None

    def read_int(path):
        try:
            with open(path) as f:
                v = f.read().strip()
            return None if v == "max" else int(v)
        except (OSError, ValueError):
            return None

    mb = lambda b: None if b is None else round(b / 2**20)
    out = {}
    for cur, lim in (("/sys/fs/cgroup/memory.current", "/sys/fs/cgroup/memory.max"),
                     ("/sys/fs/cgroup/memory/memory.usage_in_bytes", "/sys/fs/cgroup/memory/memory.limit_in_bytes")):
        if os.path.exists(cur):
            out["cgroup_used_mb"], out["cgroup_limit_mb"] = mb(read_int(cur)), mb(read_int(lim))
            break
    for key in ("MemTotal", "MemAvailable"):
        v = kb_field("/proc/meminfo", key)
        if v is not None:
            out[key + "_mb"] = round(v / 1024)
    me = os.getpid()
    procs = []
    try:
        pids = [int(d) for d in os.listdir("/proc") if d.isdigit()]
    except OSError:
        pids = []
    for pid in pids:
        if pid != me and kb_field(f"/proc/{pid}/status", "PPid") != me:
            continue
        pss = kb_field(f"/proc/{pid}/smaps_rollup", "Pss")
        rss = kb_field(f"/proc/{pid}/status", "VmRSS")
        procs.append({"pid": pid, "role": "app" if pid == me else "child",
                      "pss_mb": None if pss is None else round(pss / 1024),
                      "rss_mb": None if rss is None else round(rss / 1024)})
    if procs:
        out["processes"] = procs
    return out


@app.post("/api/contacts/add-me")
async def add_me(req: AddMeRequest, request: Request):
    try:
        email = _request_user_email(request) or _builder_email(request)
        if not email:
            return JSONResponse(status_code=401, content={"success": False, "error": "authentication required"})

        obj_canonical = _resolve_name(req.person_name)
        if not obj_canonical:
            return JSONResponse(status_code=400, content={"success": False, "error": "person not found in graph"})

        db_path = _test_department_db_path()
        conn = db.connect(db_path)
        c = conn.cursor()
        row = c.execute("SELECT name FROM testers WHERE email = ?", (email,)).fetchone()
        display_name = _display_name_for_email(email) or email.split("@")[0]

        is_linkedin = req.source == "linkedin"
        predicate = "LINKEDIN_CONNECTION" if is_linkedin else "SELF_ATTESTED_CONTACT"
        if _private_links_enabled(email):
            # private-service beta: your own link, private, immediately -- no
            # review needed because only you see it (spec decisions 1 and 3)
            conn.close()
            if not _ml.agreement_accepted(_ml_db(), email):
                return JSONResponse(status_code=428, content={"success": False, "error": "agreement_required",
                                                               "agreement_url": "/terms"})
            want = "public" if req.visible else "private"
            if want == "public" and _ml.opted_out(_ml_db(), email, obj_canonical):
                want = "private"     # the other person opted out of user-added links
            link, e = _ml.add_link(_ml_db(), email, obj_canonical, relation=predicate,
                                   source="linkedin" if is_linkedin else "contacts", visibility=want)
            if e:
                return JSONResponse(status_code=400, content={"success": False, "error": e})
            visible = link and link.get("visibility") == "public"
            return {"success": True, "private_link": not visible, "visible_link": visible,
                    "message": ("Added -- visible to other members as a self-reported link. You or they can hide it."
                                if visible else "Added to your private links -- only you can see it.")}
        body_label = "LinkedIn connection" if is_linkedin else "Self-reported contact"
        snippet = ("Submitted via Check My Contacts → Check My LinkedIn Connections → Add Me."
                   if is_linkedin else "Submitted via Check My Contacts → Add Me.")

        # Same person already waiting in the queue from this user (a second
        # upload, or "Add all" pressed again) -- don't file it twice.
        subject_line = f"Add Me: {display_name} ↔ {obj_canonical}"
        dup = c.execute("SELECT id FROM service_items WHERE item_type = 'suggestion' AND status = 'new' "
                        "AND submitter_email = ? AND subject = ?", (email, subject_line)).fetchone()
        if dup:
            conn.close()
            return {"success": True, "duplicate": True, "message": "Already submitted -- waiting for review."}

        meta = json.dumps({
            "subject": display_name,
            "predicate": predicate,
            "object": obj_canonical,
            "source_name": f"Self-reported by {email}",
            "source_url": None,
            "snippet": snippet,
        })
        c.execute("""
            INSERT INTO service_items (item_type, status, priority, subject, body, submitter_email, metadata)
            VALUES ('suggestion', 'new', 'normal', ?, ?, ?, ?)
        """, (subject_line, body_label, email, meta))

        conn.commit()
        conn.close()
        try:
            _notify_operator_of_new_submission(
                "Add Me", f"{display_name} ↔ {obj_canonical}", body_label, email)
        except Exception as e:
            print(f"[operator-notify] Error sending operator alert: {e}")
        return {"success": True, "message": "Submitted for review."}
    except Exception:
        logger.exception("add-me failed")
        return JSONResponse(status_code=500, content={"success": False, "error": "submission failed (see server logs)"})

# --------------------------------------------------------------------------
# Public access requests. /request-access and /request-access/submit are the
# only paths outside the Cloudflare Access gate (a separate path-scoped
# Bypass app in Cloudflare) -- everything else stays gated. Requests land in
# service_items as item_type='access_request'; approving one in /admin adds
# the email to the Access allow-list policy via the Cloudflare API.
# --------------------------------------------------------------------------
_CF_ACCESS_POLICY_ID = os.environ.get("CF_ACCESS_POLICY_ID", "f3fa602f-88e7-467b-99ca-1e324fc895e0")
# hooconnex.com requests are approved onto their own policy, attached only to
# the hooconnex Access app, so they can't sign in to sixdegrees.net (2026-10-30).
_CF_ACCESS_POLICY_ID_HOOCONNEX = os.environ.get("CF_ACCESS_POLICY_ID_HOOCONNEX", "").strip()
_EMAIL_RE = re.compile(r"^[^@\s<>\"']{1,64}@[A-Za-z0-9.-]{1,190}\.[A-Za-z]{2,24}$")
_FEDI_HANDLE_RE = re.compile(r"^@?[A-Za-z0-9_.-]{1,64}@[A-Za-z0-9.-]{1,190}\.[A-Za-z]{2,24}$")
_ACCESS_REQUEST_LIMIT_PER_HOUR = 5
_access_request_hits: dict = {}


def _cf_access_allow_email(email: str, policy_id: Optional[str] = None) -> tuple:
    """Add email to a reusable Access policy's include list (default: the
    sixdegrees.net one). Returns (ok, message). Reads the policy first and
    writes back name/decision and all three rule lists, so nothing else on
    the policy is dropped."""
    import requests
    token = os.environ.get("CLOUDFLARE_API_TOKEN")
    account = os.environ.get("CLOUDFLARE_ACCOUNT_ID")
    if not token or not account:
        return False, "CLOUDFLARE_API_TOKEN / CLOUDFLARE_ACCOUNT_ID not configured"
    url = f"https://api.cloudflare.com/client/v4/accounts/{account}/access/policies/{policy_id or _CF_ACCESS_POLICY_ID}"
    headers = {"Authorization": f"Bearer {token}"}
    try:
        got = requests.get(url, headers=headers, timeout=15).json()
        if not got.get("success"):
            return False, f"read policy: {got.get('errors')}"
        policy = got["result"]
        include = policy.get("include") or []
        if any((r.get("email") or {}).get("email", "").lower() == email for r in include):
            return True, "already on the allow-list"
        body = {"name": policy["name"], "decision": policy["decision"],
                "include": include + [{"email": {"email": email}}],
                "exclude": policy.get("exclude") or [], "require": policy.get("require") or []}
        put = requests.put(url, headers=headers, json=body, timeout=15).json()
        if not put.get("success"):
            return False, f"update policy: {put.get('errors')}"
        return True, "added to the allow-list"
    except Exception as e:
        logger.exception("Cloudflare Access allow-list update failed")
        return False, str(e)


# Cloudflare's free Zero Trust plan has 50 seats, shared by every Access app
# on the account. Once this many people are on the allow-lists, new requests
# go on a waiting list with a "sorry, we're full" reply instead (2026-11-09).
# The count is every email on every "allow" policy in the account (both sites,
# plus lists like Kenya_network); it can't see access granted by other rule
# types (email domains, groups).
_ACCESS_SEAT_CAP = int(os.environ.get("ACCESS_SEAT_CAP", "45"))
_access_user_count_cache = {"at": 0.0, "count": None}

# Auto-approval for hooconnex.com (2026-12-07, Facebook boost test): the first
# AUTO_APPROVE_LIMIT requests are approved on the spot (added to the hooconnex
# Access policy, approval email sent). Once that many have been auto-approved,
# new hooconnex requests go on the waiting list. 0 = off (manual review).
# Counted from rows with reviewed_by = 'auto-approve', so restarts don't reset
# it. sixdegrees.net requests are never auto-approved.
_AUTO_APPROVE_LIMIT = int(os.environ.get("AUTO_APPROVE_LIMIT", "20"))
_AUTO_APPROVER = "auto-approve"


def _cf_access_user_count() -> Optional[int]:
    """Unique emails across the account's allow policies, cached 5 minutes.
    None if Cloudflare can't be read -- callers then treat the site as open."""
    import time
    import requests
    if time.time() - _access_user_count_cache["at"] < 300:
        return _access_user_count_cache["count"]
    token = os.environ.get("CLOUDFLARE_API_TOKEN")
    account = os.environ.get("CLOUDFLARE_ACCOUNT_ID")
    if not token or not account:
        return None
    emails = set()
    try:
        page = 1
        while True:
            got = requests.get(f"https://api.cloudflare.com/client/v4/accounts/{account}/access/policies",
                               params={"page": page, "per_page": 50},
                               headers={"Authorization": f"Bearer {token}"}, timeout=15).json()
            if not got.get("success"):
                logger.warning("access user count: list policies failed: %s", got.get("errors"))
                return None
            for policy in got.get("result") or []:
                if policy.get("decision") != "allow":
                    continue
                for rule in policy.get("include") or []:
                    e = ((rule.get("email") or {}).get("email") or "").strip().lower()
                    if e:
                        emails.add(e)
            info = got.get("result_info") or {}
            if page >= (info.get("total_pages") or 1):
                break
            page += 1
    except Exception:
        logger.exception("access user count failed")
        return None
    _access_user_count_cache.update(at=time.time(), count=len(emails))
    return len(emails)


# Live seat count (2026-12-11). Cloudflare now drops users inactive for a
# month, freeing their seat, but their emails stay on the allow policies --
# so the policy count above only grows. Seat holders come from the Access
# users list (needs the token's "Access: Users Read"); auto-approval runs
# while fewer than AUTO_APPROVE_SEATS of the plan's 50 are taken, keeping a
# few free for hand-added testers. If the list can't be read, the old rules
# apply (policy count vs ACCESS_SEAT_CAP, AUTO_APPROVE_LIMIT approvals).
_AUTO_APPROVE_SEATS = int(os.environ.get("AUTO_APPROVE_SEATS", "47"))
_SEAT_PENDING_DAYS = 7      # approved but not signed in yet: holds a seat for this long
_seat_holders_cache = {"at": 0.0, "emails": None}


def _cf_access_seat_holders() -> Optional[set]:
    """Lower-cased emails holding a Zero Trust seat (Access or Gateway) now,
    cached 5 minutes. None if Cloudflare can't be read."""
    import time
    import requests
    if time.time() - _seat_holders_cache["at"] < 300:
        return _seat_holders_cache["emails"]
    token = os.environ.get("CLOUDFLARE_API_TOKEN")
    account = os.environ.get("CLOUDFLARE_ACCOUNT_ID")
    if not token or not account:
        return None
    emails = set()
    try:
        page = 1
        while True:
            got = requests.get(f"https://api.cloudflare.com/client/v4/accounts/{account}/access/users",
                               params={"page": page, "per_page": 50},
                               headers={"Authorization": f"Bearer {token}"}, timeout=15).json()
            if not got.get("success"):
                logger.warning("seat holders: list users failed: %s", got.get("errors"))
                emails = None
                break
            for u in got.get("result") or []:
                if u.get("access_seat") or u.get("gateway_seat"):
                    e = (u.get("email") or "").strip().lower()
                    if e:
                        emails.add(e)
            info = got.get("result_info") or {}
            if page >= (info.get("total_pages") or 1):
                break
            page += 1
    except Exception:
        logger.exception("seat holders failed")
        emails = None
    _seat_holders_cache.update(at=time.time(), emails=emails)
    return emails


def _signup_capacity(c, site: str) -> dict:
    """Is there room, and would a request from `site` be auto-approved?
    `c` is a cursor on the access-request db. Returns
    {"mode": "seats"|"legacy", "taken", "limit", "full", "auto", "auto_used"}."""
    auto_on = site == "hooconnex.com" and _AUTO_APPROVE_LIMIT > 0 and bool(_CF_ACCESS_POLICY_ID_HOOCONNEX)
    holders = _cf_access_seat_holders()
    if holders is not None:
        since = (datetime.now(timezone.utc) - timedelta(days=_SEAT_PENDING_DAYS)).isoformat()
        pending = {(r["submitter_email"] or "").strip().lower() for r in c.execute(
            "SELECT submitter_email FROM service_items WHERE item_type = 'access_request' "
            "AND status = 'approved' AND reviewed_at >= ?", (since,)).fetchall()}
        taken = len(holders | (pending - {""}))
        full = taken >= _AUTO_APPROVE_SEATS
        return {"mode": "seats", "taken": taken, "limit": _AUTO_APPROVE_SEATS, "full": full,
                "auto": auto_on and not full, "auto_used": None}
    users = _cf_access_user_count()
    full = users is not None and users >= _ACCESS_SEAT_CAP
    auto, auto_used = False, None
    if auto_on and not full:
        auto_used = c.execute("SELECT COUNT(*) AS n FROM service_items WHERE item_type = 'access_request' "
                              "AND reviewed_by = ?", (_AUTO_APPROVER,)).fetchone()["n"]
        full = auto_used >= _AUTO_APPROVE_LIMIT
        auto = not full
    return {"mode": "legacy", "taken": users, "limit": _ACCESS_SEAT_CAP, "full": full,
            "auto": auto, "auto_used": auto_used}


def _access_request_site(item) -> str:
    """The site an access request came from (metadata.site, set at submit
    time). Requests from before hooconnex existed have none: sixdegrees.net."""
    try:
        site = (json.loads(item["metadata"] or "{}") or {}).get("site")
    except (TypeError, ValueError):
        site = None
    return "hooconnex.com" if site == "hooconnex.com" else "sixdegrees.net"


def _send_access_approved_email(email: str, site: str) -> dict:
    """Tell the requester they're in, with the link to the site they asked for."""
    # hooconnex.com/ sends visitors without a session to the public /welcome
    # page (Cloudflare redirect rule); ?signin=1 skips it and opens the sign-in.
    url = f"https://{site}/?signin=1" if site == "hooconnex.com" else f"https://{site}/"
    subject = f"You're approved for {site}"
    html_body = (f"<p>Your request for access to <strong>{site}</strong> has been approved.</p>"
                 f"<p>Sign in at <a href=\"{url}\">{url}</a> with this email address ({html.escape(email)}). "
                 "You'll get a one-time code by email to finish signing in.</p>")
    text_body = (f"Your request for access to {site} has been approved.\n\n"
                 f"Sign in at {url} with this email address ({email}). "
                 "You'll get a one-time code by email to finish signing in.")
    try:
        return send_email(email, subject, html_body, text_body) or {"success": False, "error": "no result"}
    except Exception as e:
        logger.exception("access approval email to %s failed", email)
        return {"success": False, "error": str(e)}


def _notify_telegram(text: str):
    token, chat = os.environ.get("TELEGRAM_BOT_TOKEN"), os.environ.get("TELEGRAM_CHAT_ID")
    if not token or not chat:
        return
    try:
        import requests
        requests.post(f"https://api.telegram.org/bot{token}/sendMessage",
                      json={"chat_id": chat, "text": text}, timeout=10)
    except Exception:
        logger.exception("Telegram notify failed")


def _turnstile_ok(token: Optional[str], ip: Optional[str]) -> bool:
    secret = os.environ.get("TURNSTILE_SECRET_KEY")
    if not secret:
        return True  # not configured yet (local/dev); rate limit + honeypot still apply
    if not token:
        return False
    try:
        import requests
        r = requests.post("https://challenges.cloudflare.com/turnstile/v0/siteverify",
                          data={"secret": secret, "response": token, "remoteip": ip or ""}, timeout=10)
        return bool(r.json().get("success"))
    except Exception:
        logger.exception("Turnstile verification failed")
        return False


def _access_request_rate_limited(ip: str) -> bool:
    """True if this IP already has the hourly limit of counted submissions.
    Only checks; _record_access_request counts a submission (2026-11-08)."""
    import time
    now = time.time()
    hits = [t for t in _access_request_hits.get(ip, []) if now - t < 3600]
    if hits:
        _access_request_hits[ip] = hits
    else:
        _access_request_hits.pop(ip, None)
    return len(hits) >= _ACCESS_REQUEST_LIMIT_PER_HOUR


def _record_access_request(ip: str):
    """Count a submission against the IP's hourly limit. Called only after
    Turnstile passes, so failed verifications, bad input and already-limited
    retries don't lock a real person out (2026-11-08: a Turnstile hostname
    misconfiguration locked the owner out for an hour)."""
    import time
    if len(_access_request_hits) > 10000:  # bound memory; worst case resets everyone's window
        _access_request_hits.clear()
    _access_request_hits.setdefault(ip, []).append(time.time())


class AccessRequest(BaseModel):
    email: str = Field(..., max_length=254)
    handle: Optional[str] = Field(None, max_length=260)
    note: Optional[str] = Field(None, max_length=1000)
    website: Optional[str] = None  # honeypot -- hidden from humans, bots fill it in
    turnstile_token: Optional[str] = Field(None, max_length=4096)


_REQUEST_ACCESS_HTML = """<!DOCTYPE html>
<html lang="en"><head><meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Request access · sixdegrees.net</title>
__TURNSTILE_SCRIPT__
<style>
  :root { --bg:#0d1117; --panel:#161b22; --text:#e6edf3; --muted:#8b949e; --border:#30363d; --accent:#58a6ff; --ok:#3fb950; --err:#f85149; }
  @media (prefers-color-scheme: light) { :root { --bg:#f6f8fa; --panel:#fff; --text:#1f2328; --muted:#59636e; --border:#d1d9e0; --accent:#0969da; --ok:#1a7f37; --err:#cf222e; } }
  * { box-sizing: border-box; }
  body { margin:0; background:var(--bg); color:var(--text); font:16px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI",Helvetica,Arial,sans-serif; }
  main { max-width:520px; margin:0 auto; padding:48px 16px; }
  h1 { font-size:1.6rem; margin:0 0 .5rem; }
  p.lead { color:var(--muted); margin:0 0 1.75rem; }
  form { background:var(--panel); border:1px solid var(--border); border-radius:10px; padding:20px; }
  label { display:block; font-weight:600; margin:0 0 .3rem; font-size:.95rem; }
  .hint { font-weight:400; color:var(--muted); font-size:.85rem; }
  input, textarea { width:100%; padding:.6rem .7rem; margin:0 0 1.1rem; border:1px solid var(--border); border-radius:6px; background:var(--bg); color:var(--text); font:inherit; }
  input:focus, textarea:focus { outline:2px solid var(--accent); outline-offset:1px; }
  textarea { min-height:90px; resize:vertical; }
  .hp { position:absolute; left:-10000px; width:1px; height:1px; overflow:hidden; }
  button { width:100%; padding:.7rem; border:0; border-radius:6px; background:var(--accent); color:#fff; font:inherit; font-weight:600; cursor:pointer; }
  button:disabled { opacity:.6; cursor:default; }
  .cf-turnstile { margin:0 0 1.1rem; }
  #result { margin-top:1rem; min-height:1.5em; }
  #result.ok { color:var(--ok); } #result.err { color:var(--err); }
  footer { margin-top:1.5rem; color:var(--muted); font-size:.85rem; }
</style></head>
<body><main>
  <h1>Request access</h1>
  <p class="lead">sixdegrees.net maps how public figures are connected, from filings, court records and news. It's in private beta, open to a small group of early users. Tell us who you are and we'll add you while spots last.</p>
  <form id="f" novalidate>
    <label for="email">Email <span class="hint">(you'll log in with a code sent here)</span></label>
    <input id="email" name="email" type="email" autocomplete="email" required maxlength="254">
    <label for="handle">Fediverse handle <span class="hint">(optional, e.g. @you@mastodon.social)</span></label>
    <input id="handle" name="handle" type="text" autocomplete="off" maxlength="260">
    <label for="note">How did you hear about us? <span class="hint">(optional)</span></label>
    <textarea id="note" name="note" maxlength="1000"></textarea>
    <div class="hp" aria-hidden="true"><label for="website">Website</label><input id="website" name="website" type="text" tabindex="-1" autocomplete="off"></div>
    __TURNSTILE_WIDGET__
    <button id="submit" type="submit">Request access</button>
    <div id="result" role="status" aria-live="polite"></div>
  </form>
  <footer>Requests are reviewed by hand. We only use your email to let you log in.</footer>
</main>
<script>
// requests arriving from the public demo (/request-access?from=demo) are tagged
// so the admin queue shows which channel brings people in
const viaParam = (new URLSearchParams(location.search).get('from') || '').replace(/[^a-z0-9_-]/gi, '').slice(0, 30);
const viaTag = viaParam ? `[via ${viaParam}] ` : '';
document.getElementById('f').addEventListener('submit', async (ev) => {
  ev.preventDefault();
  const out = document.getElementById('result'), btn = document.getElementById('submit');
  const email = document.getElementById('email').value.trim();
  if (!email || !email.includes('@')) { out.className = 'err'; out.textContent = 'Please enter a valid email address.'; return; }
  const tsEl = document.querySelector('[name="cf-turnstile-response"]');
  btn.disabled = true; out.className = ''; out.textContent = 'Sending…';
  try {
    const res = await fetch('/request-access/submit', { method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ email, handle: document.getElementById('handle').value.trim() || null,
        note: (viaTag + document.getElementById('note').value.trim()).trim() || null, website: document.getElementById('website').value || null,
        turnstile_token: tsEl ? tsEl.value : null }) });
    const d = await res.json().catch(() => ({}));
    if (res.ok && d.success) { out.className = 'ok'; out.textContent = d.message; document.getElementById('f').reset(); }
    else { out.className = 'err'; out.textContent = d.error || 'Something went wrong. Please try again later.';
           if (window.turnstile) window.turnstile.reset(); btn.disabled = false; }
  } catch (e) { out.className = 'err'; out.textContent = 'Network error. Please try again.'; btn.disabled = false; }
});
</script>
</body></html>"""


# --- Public demo (2026-10-01) -------------------------------------------------
# /demo lets anyone try a path search WITHOUT the Cloudflare Access login, to
# find out whether people outside the beta care. Limits, all server-side:
#   * both endpoints must be verified public figures (verified_people.json.gz,
#     written nightly by build_crawlie_facts.py from the Wikidata-confirmed
#     qid_map) -- search suggests only those;
#   * any person on a path who isn't verified is shown as "A private
#     individual" (name, label and details removed); organizations are shown;
#   * per-IP and global rate limits; no evidence, narratives or fallbacks.
# Cloudflare needs a Bypass application for /demo and /api/demo/ (like
# /request-access) for this to be reachable logged-out.
_DEMO_VERIFIED_PATH = DATA_DIR / "verified_people.json.gz"
_demo_verified = None
_demo_verified_mtime = None
_DEMO_LIMITS = {"search": (240, 3600), "path": (20, 3600),   # per IP: (requests, window seconds)
                # hooconnex guests on the main page (2026-12-30)
                "guest_search": (600, 3600), "guest_path": (30, 3600), "guest_entity": (300, 3600),
                "guest_evidence": (300, 3600), "guest_news": (60, 3600), "guest_human": (30, 3600),
                # a guest path from a private contact (2026-12-31): also counts as guest_path
                "guest_private_path": (20, 3600), "builder_waitlist": (10, 3600),
                # builder sign-up (2026-12-31): texts cost money (Twilio, $100 budget)
                "builder_start": (5, 3600), "builder_verify": (20, 3600), "builder_sms": (3, 86400)}
# all clients together, per kind
_DEMO_GLOBAL_LIMITS = {"path": (600, 3600), "guest_path": (1500, 3600), "guest_news": (600, 3600),
                       "guest_private_path": (400, 3600), "builder_start": (200, 3600),
                       "builder_sms": (80, 86400)}
_demo_hits = {}
_demo_global_hits = collections.defaultdict(collections.deque)
_demo_lock = threading.Lock()


def _load_demo_verified():
    """Lowercased verified public-figure names. Reloaded if the file changes."""
    global _demo_verified, _demo_verified_mtime
    try:
        mtime = _DEMO_VERIFIED_PATH.stat().st_mtime
    except OSError:
        return _demo_verified or set()
    if _demo_verified is None or mtime != _demo_verified_mtime:
        with gzip.open(_DEMO_VERIFIED_PATH, "rt", encoding="utf-8") as f:
            _demo_verified = {n.lower() for n in json.load(f)}
        _demo_verified_mtime = mtime
    return _demo_verified


def _demo_client_ip(request: Request) -> str:
    return (request.headers.get("CF-Connecting-IP")
            or (request.client.host if request.client else "unknown"))


def _demo_rate_limited(request: Request, kind: str) -> bool:
    limit, window = _DEMO_LIMITS[kind]
    now = time.time()
    with _demo_lock:
        q = _demo_hits.setdefault((_demo_client_ip(request), kind), collections.deque())
        while q and q[0] < now - window:
            q.popleft()
        if len(q) >= limit:
            return True
        if kind in _DEMO_GLOBAL_LIMITS:
            g_limit, g_window = _DEMO_GLOBAL_LIMITS[kind]
            gq = _demo_global_hits[kind]
            while gq and gq[0] < now - g_window:
                gq.popleft()
            if len(gq) >= g_limit:
                return True
            gq.append(now)
        q.append(now)
        if len(_demo_hits) > 50_000:          # bound memory: drop idle clients
            for key in [k for k, v in _demo_hits.items() if not v or v[-1] < now - 3600]:
                del _demo_hits[key]
        return False


_NAMESAKE_NODE = re.compile(r"^(.+?) \(([^)]*)\)$")


def _person_namesake(name):
    """A person kept apart from same-named people by employer or role, e.g.
    "Joe Franco (Dreamwear Inc)". The suffix hides the person from
    _looks_like_person, so these must be checked separately (2026-12-15).
    Org period nodes ("Acme (in 2016–2019)") are not namesakes."""
    m = _NAMESAKE_NODE.match(name or "")
    if not m or m.group(2).startswith(("in ", "classes of ")):
        return False
    return _looks_like_person(m.group(1))


def _demo_redact_paths(paths, verified):
    """Public-safe copy of path results: unverified people become anonymous."""
    out = []
    for p in paths:
        steps = []
        for st in p.get("path", []):
            name = st.get("node") or ""
            private = name.lower() not in verified and (_looks_like_person(name) or _person_namesake(name))
            steps.append({"node": None if private else name,
                          "label": "A private individual" if private else (st.get("label") or name),
                          "private": private, "relation": st.get("relation"), "cats": st.get("cats") or []})
        out.append({"length": p.get("length"), "band": p.get("band"), "path": steps})
    return out


# --- hooconnex guests on the main page (2026-12-30) ---------------------------
# Guests see verified public figures and organizations by name; every other
# person is "A private individual" (Builders spec section 4). Stricter than the
# demo's test: an unverified name must look like an organization, not merely
# fail the 2-3-word person test, because guests can search any name.
_GUEST_PRIVATE_LABEL = "A private individual"
# Optional: lowercased names the harvest DB types as ORG/COMPANY/NONPROFIT and
# never as a person, so "Goldman Sachs" (two words, no org word) can be shown
# to guests. Without the file such names stay hidden -- the safe side.
_GUEST_ORGS_PATH = DATA_DIR / "org_names.json.gz"
_guest_orgs = (None, set())          # (mtime, names)


def _load_guest_orgs():
    global _guest_orgs
    try:
        mtime = _GUEST_ORGS_PATH.stat().st_mtime
    except OSError:
        return _guest_orgs[1]
    if mtime != _guest_orgs[0]:
        try:
            with gzip.open(_GUEST_ORGS_PATH, "rt", encoding="utf-8") as f:
                _guest_orgs = (mtime, {n.lower() for n in json.load(f)})
        except (OSError, ValueError):
            logger.exception("org_names.json.gz unreadable")
            _guest_orgs = (mtime, set())
    return _guest_orgs[1]


def _guest_safe_name(name) -> bool:
    """May a guest see this name? Verified public figures, typed organizations,
    and names that read as organizations (an org word, a joiner like "of", or
    one word)."""
    name = (name or "").strip()
    if not name:
        return False
    if name.lower() in _load_demo_verified() or name.lower() in _load_guest_orgs():
        return True
    if _looks_like_person(name) or _person_namesake(name):
        return False
    return bool(_ORG_WORDS.search(name) or _ORG_JOINERS.search(name) or len(name.split()) == 1
                or " (in " in name or " (classes of " in name)


_GUEST_STEP_KEYS = ("node", "label", "relation", "prob", "cats", "deceased", "sci", "org")
_GUEST_RESULT_KEYS = ("paths", "src_found", "tgt_found", "deceased_excluded", "src_public", "tgt_public",
                      "fallback_cached", "error", "detail")


def _guest_redact_result(res: dict) -> dict:
    """A guest's copy of a /api/path result: listed fields only, no cached
    narrative (it names everyone on the path), private people anonymous."""
    out = {k: res[k] for k in _GUEST_RESULT_KEYS if k in res}
    paths = []
    for p in res.get("paths") or []:
        q = {k: v for k, v in p.items() if k != "path" and isinstance(v, (int, float, str, bool, type(None)))}
        steps = []
        for st in p.get("path") or []:
            s = {k: st.get(k) for k in _GUEST_STEP_KEYS}
            if not (_guest_safe_name(st.get("node")) and _guest_safe_name(st.get("label") or st.get("node"))):
                s.update(node="", label=_GUEST_PRIVATE_LABEL, sci=None, deceased=None, org=False, private=True)
            steps.append(s)
        q["path"] = steps
        paths.append(q)
    if "paths" in res:
        out["paths"] = paths
    return out


# Bot check for guests (Turnstile, once per few hours): /api/human swaps a
# Turnstile token for a signed cookie tied to the client IP; guest path
# searches need it. Off when Turnstile isn't configured (local runs).
_HUMAN_COOKIE = "hc_human"
_HUMAN_TTL = 6 * 3600


def _human_key():
    secret = os.environ.get("TURNSTILE_SECRET_KEY")
    return hashlib.sha256(b"hooconnex-human|" + secret.encode()).digest() if secret else None


def _human_sig(key, exp: int, ip: str) -> str:
    import hmac
    return hmac.new(key, f"{exp}|{ip}".encode(), hashlib.sha256).hexdigest()[:32]


def _human_ok(request: Request) -> bool:
    import hmac
    key = _human_key()
    if key is None:
        return True
    try:
        exp_s, sig = (request.cookies.get(_HUMAN_COOKIE) or "").split(".", 1)
        exp = int(exp_s)
    except ValueError:
        return False
    return exp > time.time() and hmac.compare_digest(sig, _human_sig(key, exp, _demo_client_ip(request)))


class HumanCheck(BaseModel):
    token: str = Field(..., max_length=4096)


@app.post("/api/human")
async def human_check(request: Request, req: HumanCheck):
    if _demo_rate_limited(request, "guest_human"):
        return JSONResponse(status_code=429, content={"error": "rate_limited"})
    ip = _demo_client_ip(request)
    loop = asyncio.get_event_loop()
    if not await loop.run_in_executor(None, _turnstile_ok, req.token, ip):
        return JSONResponse(status_code=403, content={"error": "human_check_failed"})
    key = _human_key()
    resp = JSONResponse({"ok": True})
    if key is not None:
        exp = int(time.time()) + _HUMAN_TTL
        resp.set_cookie(_HUMAN_COOKIE, f"{exp}.{_human_sig(key, exp, ip)}", max_age=_HUMAN_TTL,
                        httponly=True, secure=True, samesite="lax")
    return resp


@app.get("/api/human/status")
async def human_status(request: Request):
    """Has this browser passed the bot check? (The page asks before a contact
    check, so the Turnstile widget appears before any work starts.)"""
    return {"ok": _human_ok(request)}


def _guest_limited():
    return JSONResponse(status_code=429, content={
        "error": "Too many requests from your network for now. Try again in an hour, or sign in."})


# --- Builders page (2026-12-31) ------------------------------------------------
# Where "Not finding what you want?" leads: most visitors aren't public figures,
# so the public records rarely hold their own circle. Two ways forward: check
# their contacts anonymously (in the browser, on the main page) and start a path
# from one, or join the builder waitlist (builder accounts with verified email +
# phone are Builders step 1, not built yet).
_BUILDERS_HTML = """<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Become a builder | hooconnex</title>
<style>
  body { font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Inter, sans-serif; background:#0d1117; color:#c9d1d9;
         margin:0; line-height:1.55; }
  main { max-width: 760px; margin: 0 auto; padding: 2.2rem 1.2rem 3rem; }
  a { color:#58a6ff; }
  .brand { font-weight:800; color:#58a6ff; text-decoration:none; font-size:1.1rem; }
  h1 { color:#e6edf3; font-size:2rem; line-height:1.15; margin:1.2rem 0 0.6rem; letter-spacing:-0.02em; }
  .lead { font-size:1.08rem; color:#8b949e; margin:0 0 1.6rem; }
  .card { background:#161b22; border:1px solid #30363d; border-radius:10px; padding:1.3rem 1.4rem; margin:0 0 1.2rem; }
  .card h2 { color:#e6edf3; margin:0 0 0.4rem; font-size:1.25rem; }
  .tag { display:inline-block; font-size:0.75rem; font-weight:700; border-radius:20px; padding:2px 9px; margin-bottom:0.6rem; }
  .tag.free { color:#3fb950; border:1px solid #3fb950; }
  .tag.soon { color:#d29922; border:1px solid #d29922; }
  .btn { display:inline-block; background:#1f6feb; color:#fff; border:none; border-radius:7px; padding:0.7rem 1.3rem;
         font-size:1rem; font-weight:700; text-decoration:none; cursor:pointer; }
  .btn:hover { background:#388bfd; }
  ul { padding-left:1.2rem; margin:0.4rem 0 0.9rem; }
  .pts td { padding:2px 14px 2px 0; }
  .pts b { color:#f0b429; }
  form { display:flex; gap:8px; flex-wrap:wrap; margin-top:0.6rem; }
  input[type=email] { flex:1; min-width:220px; background:#0d1117; color:#e6edf3; border:1px solid #30363d; border-radius:7px;
         padding:0.65rem 0.8rem; font-size:1rem; }
  .hp { position:absolute; left:-9999px; }
  #wl-msg { margin-top:0.6rem; font-size:0.95rem; }
  .small { font-size:0.88rem; color:#8b949e; }
  .step { display:none; }
  .step.on { display:block; }
  form.step.on { display:flex; flex-direction:column; align-items:flex-start; gap:10px; }
  form.step input[type=text], form.step input[type=tel], form.step input[type=email] { width:100%; max-width:420px;
         box-sizing:border-box; background:#0d1117; color:#e6edf3; border:1px solid #30363d; border-radius:7px;
         padding:0.65rem 0.8rem; font-size:1rem; }
  form.step p { margin:0; }
  .agree { display:flex; gap:6px; align-items:center; }
</style>__TS_SCRIPT__</head>
<body><main>
<a class="brand" href="/">hooconnex</a>
<h1>Not finding the path you want?</h1>
<p class="lead">hooconnex starts from public records: __NODES__ people and organizations, from board filings, campaign
donations, schools, court records, film credits and the news. Most people&rsquo;s own circle isn&rsquo;t in public
records yet, so the path from <em>you</em> is often missing. Here are two ways to fix that.</p>

<div class="card">
  <span class="tag free">Free, no account</span>
  <h2>Start from your contacts, anonymously</h2>
  <p>Check your phone contacts or LinkedIn connections against the network. The check runs in your browser: your list
  is never uploaded and nothing is saved. Pick someone you know who&rsquo;s already in the network, and find the path from
  them to the person you want to reach.</p>
  <ul class="small">
    <li>Up to __GUEST_CONTACTS__ contacts a day.</li>
    <li>People who aren&rsquo;t public figures show as &ldquo;A private individual&rdquo; along the path.</li>
  </ul>
  <a class="btn" href="/?contacts=1">Check my contacts</a>
</div>

<div class="card">
  <span class="tag soon" id="b-tag">Opening soon</span>
  <h2>Become a builder</h2>
  <p>Add the people you know and the links between you to the network, so paths through your world work for you and for
  everyone else. Points and a leaderboard are coming soon, and links you add now will count:</p>
  <table class="pts">
    <tr><td><b>1 point</b></td><td>for each link you add</td></tr>
    <tr><td><b>3 points</b></td><td>when your link makes someone&rsquo;s path shorter</td></tr>
    <tr><td><b>10 points</b></td><td>for a link that joins two communities</td></tr>
  </table>
  <p class="small">Builders sign up with an email address and a phone number we check by text. No approval needed.
  Your links are labelled self-reported, with your name, and you can hide any of them; so can the other person.
  Visitors without an account see anyone who isn&rsquo;t a public figure, you included, as &ldquo;A private
  individual&rdquo;.</p>
  <div id="b-done" class="step">
    <p>You&rsquo;re signed in as a builder<span id="b-name"></span>.</p>
    <a class="btn" href="/?builder=1">Start adding people</a>
  </div>
  <form id="b-start" class="step" onsubmit="return bStart(event)">
    <p><strong>Sign up in two minutes.</strong> We&rsquo;ll email you a code, then text you one.</p>
    <input type="text" id="b-fullname" placeholder="Your first and last name" required maxlength="80" aria-label="Your name" autocomplete="name">
    <input type="email" id="b-email" placeholder="you@example.com" required maxlength="254" aria-label="Your email" autocomplete="email">
    <input type="text" id="b-website" class="hp" tabindex="-1" autocomplete="off" aria-hidden="true">
    <label class="small agree"><input type="checkbox" id="b-agree" required> I agree to the <a href="/terms" target="_blank">user agreement</a></label>
    <div id="b-ts"></div>
    <button class="btn" type="submit" id="b-start-btn">Email me a code</button>
  </form>
  <form id="b-ecode" class="step" onsubmit="return bEmailCode(event)">
    <p>We emailed a 6-digit code to <strong id="b-email-shown"></strong>.</p>
    <input type="text" id="b-ecode-in" inputmode="numeric" autocomplete="one-time-code" placeholder="6-digit code" required maxlength="10" aria-label="Code from the email">
    <button class="btn" type="submit">Check code</button>
    <a href="#" class="small" onclick="return bShow('b-start')">Use a different email</a>
  </form>
  <form id="b-phone" class="step" onsubmit="return bPhone(event)">
    <p><strong>Email checked.</strong> Now your mobile number (US or Canada). We text a code once; we don&rsquo;t show your
    number to anyone or send marketing texts.</p>
    <input type="tel" id="b-phone-in" autocomplete="tel" placeholder="(555) 555-0123" required maxlength="30" aria-label="Mobile number">
    <button class="btn" type="submit" id="b-phone-btn">Text me a code</button>
  </form>
  <form id="b-pcode" class="step" onsubmit="return bPhoneCode(event)">
    <p id="b-pcode-msg"></p>
    <input type="text" id="b-pcode-in" inputmode="numeric" autocomplete="one-time-code" placeholder="Code from the text" required maxlength="10" aria-label="Code from the text">
    <button class="btn" type="submit">Check code</button>
    <a href="#" class="small" onclick="return bShow('b-phone')">Use a different number</a>
  </form>
  <div id="b-wait" class="step">
    <p>Builder accounts open soon. Join the list and we&rsquo;ll email you when they&rsquo;re ready.</p>
    <form id="wl-form" onsubmit="return wlSubmit(event)">
      <input type="email" id="wl-email" placeholder="you@example.com" required maxlength="254" aria-label="Your email">
      <input type="text" id="wl-website" class="hp" tabindex="-1" autocomplete="off" aria-hidden="true">
      <button class="btn" type="submit" id="wl-btn">Join the builder list</button>
    </form>
  </div>
  <div id="wl-msg" role="status"></div>
</div>

<p class="small"><a href="/">&larr; Back to search</a> &middot; <a href="/terms">Terms</a></p>
</main>
<script>
const TS_KEY = __TS_KEY__;
let bEmail = '', bPhoneNum = '', tsWidget = null;
const qs = new URLSearchParams(location.search);
const bSrc = (qs.get('ref') || qs.get('from') || 'builders').replace(/[^A-Za-z0-9_.-]/g, '').slice(0, 80);
function bMsg(text, ok) { const m = document.getElementById('wl-msg'); m.style.color = ok ? '#3fb950' : '#f85149'; m.textContent = text || ''; }
function bShow(id) {
  document.querySelectorAll('.step').forEach(el => el.classList.toggle('on', el.id === id));
  bMsg('');
  if (id === 'b-start' && TS_KEY && window.turnstile && tsWidget === null)
    tsWidget = turnstile.render('#b-ts', { sitekey: TS_KEY, theme: 'dark' });
  const f = document.querySelector('#' + id + ' input:not(.hp)');
  if (f && id !== 'b-start') f.focus();
  return false;
}
async function bPost(url, body) {
  const r = await fetch(url, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) });
  const d = await r.json().catch(() => ({}));
  if (!r.ok && !d.error) d.error = 'Something went wrong (error ' + r.status + '). Please try again in a minute.';
  return { ok: r.ok, d };
}
async function bStart(e) {
  e.preventDefault();
  const btn = document.getElementById('b-start-btn'); btn.disabled = true;
  bEmail = document.getElementById('b-email').value.trim();
  const token = (TS_KEY && window.turnstile && tsWidget !== null) ? turnstile.getResponse(tsWidget) : null;
  if (TS_KEY && !token) { bMsg('Please finish the quick check above first.'); btn.disabled = false; return false; }
  try {
    const { ok, d } = await bPost('/builders/start', { name: document.getElementById('b-fullname').value,
      email: bEmail, agree: document.getElementById('b-agree').checked, turnstile_token: token,
      source: bSrc, website: document.getElementById('b-website').value });
    if (ok) { document.getElementById('b-email-shown').textContent = bEmail; bShow('b-ecode'); bMsg(d.message, true); }
    else if (d.waitlist) bShow('b-wait');
    else { bMsg(d.error); if (window.turnstile && tsWidget !== null) turnstile.reset(tsWidget); }
  } catch (err) { bMsg('Could not reach the server. Please try again.'); }
  btn.disabled = false;
  return false;
}
async function bEmailCode(e) {
  e.preventDefault();
  const { ok, d } = await bPost('/builders/verify-email', { email: bEmail, code: document.getElementById('b-ecode-in').value });
  if (!ok) { bMsg(d.error); return false; }
  if (d.phone_verified) { location.href = '/?builder=1'; return false; }
  bShow('b-phone');
  return false;
}
async function bPhone(e) {
  e.preventDefault();
  const btn = document.getElementById('b-phone-btn'); btn.disabled = true;
  bPhoneNum = document.getElementById('b-phone-in').value;
  const { ok, d } = await bPost('/builders/phone/start', { phone: bPhoneNum });
  btn.disabled = false;
  if (!ok) { bMsg(d.error); return false; }
  document.getElementById('b-pcode-msg').textContent = d.message;
  bShow('b-pcode');
  return false;
}
async function bPhoneCode(e) {
  e.preventDefault();
  const { ok, d } = await bPost('/builders/phone/check', { phone: bPhoneNum, code: document.getElementById('b-pcode-in').value });
  if (!ok) { bMsg(d.error); return false; }
  bMsg(d.message, true);
  location.href = '/?builder=1';
  return false;
}
(async function bInit() {
  let me = { enabled: false, stage: 'none' };
  try { me = await (await fetch('/builders/me')).json(); } catch (err) {}
  if (!me.enabled) { bShow('b-wait'); return; }
  const tag = document.getElementById('b-tag');
  tag.textContent = 'Free, no approval'; tag.className = 'tag free';
  if (me.stage === 'done') { document.getElementById('b-name').textContent = me.name ? ' (' + me.name + ')' : ''; bShow('b-done'); }
  else if (me.stage === 'phone') bShow('b-phone');
  else if (TS_KEY && !window.turnstile) window.addEventListener('load', () => bShow('b-start'), { once: true });
  else bShow('b-start');
})();
async function wlSubmit(e) {
  e.preventDefault();
  const btn = document.getElementById('wl-btn'), msg = document.getElementById('wl-msg');
  btn.disabled = true;
  const src = new URLSearchParams(location.search).get('ref') || new URLSearchParams(location.search).get('from') || 'builders';
  try {
    const r = await fetch('/builders/waitlist', { method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ email: document.getElementById('wl-email').value, source: src,
                             website: document.getElementById('wl-website').value }) });
    const d = await r.json().catch(() => ({}));
    msg.style.color = r.ok ? '#3fb950' : '#f85149';
    msg.textContent = d.message || d.error || 'Something went wrong. Please try again.';
    if (r.ok) document.getElementById('wl-form').style.display = 'none';
  } catch (err) {
    msg.style.color = '#f85149'; msg.textContent = 'Could not reach the server. Please try again.';
  }
  btn.disabled = false;
  return false;
}
</script>
</body></html>"""


@app.get("/builders", response_class=HTMLResponse)
async def builders_page(request: Request):
    site_key = os.environ.get("TURNSTILE_SITE_KEY") or ""
    ts_script = ('<script src="https://challenges.cloudflare.com/turnstile/v0/api.js?render=explicit" async defer></script>'
                 if site_key else "")
    page = (_BUILDERS_HTML.replace("__NODES__", _graph_size_words()[1])
            .replace("__GUEST_CONTACTS__", str(GUEST_PSI_DAILY_CONTACTS))
            .replace("__TS_SCRIPT__", ts_script).replace("__TS_KEY__", json.dumps(site_key)))
    return HTMLResponse(_with_web_analytics(page, request), headers={"Cache-Control": "no-cache"})


class BuilderWaitlist(BaseModel):
    email: str = Field(..., max_length=254)
    source: Optional[str] = Field(None, max_length=80)
    website: Optional[str] = None                         # honeypot


_BUILDER_WL_OK = {"success": True, "message": "You're on the builder list. We'll email you when builder accounts open."}


@app.post("/builders/waitlist")
async def builders_waitlist(req: BuilderWaitlist, request: Request):
    """Builder waitlist: service_items rows of item_type 'builder_waitlist'.
    Nothing is emailed to the address now, so the form can't send mail to
    someone else; honeypot + per-IP limit keep junk down."""
    if req.website:
        return _BUILDER_WL_OK
    if _demo_rate_limited(request, "builder_waitlist"):
        return JSONResponse(status_code=429, content={"success": False, "error": "Too many requests. Please try again later."})
    email = req.email.strip().lower()
    if not _EMAIL_RE.match(email):
        return JSONResponse(status_code=400, content={"success": False, "error": "Please enter a valid email address."})
    source = re.sub(r"[^A-Za-z0-9_.-]", "", (req.source or ""))[:80] or "-"
    site = "hooconnex.com" if _is_hooconnex(request) else "sixdegrees.net"
    loop = asyncio.get_running_loop()
    try:
        new = await loop.run_in_executor(None, _store_updates_signup, email, source, site, "builder_waitlist")
    except Exception:
        logger.exception("builder waitlist insert failed")
        return JSONResponse(status_code=500, content={"success": False, "error": "Something went wrong. Please try again later."})
    logger.info("BUILDER waitlist source=%s new=%s", source, new)
    if new:
        total = await loop.run_in_executor(None, _updates_signup_count, "builder_waitlist")
        await loop.run_in_executor(None, _notify_telegram,
                                   f"New builder waitlist signup on {site}: {email} (from {source})"
                                   + (f"\n{total} on the builder list so far." if total is not None else ""))
    return _BUILDER_WL_OK


# --- Builder accounts (2026-12-31, Builders step 1) -----------------------------
# Sign up on /builders with a name and email (6-digit code by email), then a
# phone number (code by text, Twilio Verify), then add links right away. No
# approval. A builder is NOT a member: they browse as a guest (private people
# stay anonymous) and may only use the link-adding endpoints in _BUILDER_PATHS.
# Their session is our own signed cookie, not a Cloudflare Access login, so
# builders don't use Access seats. Off until BUILDER_SESSION_SECRET and the
# three TWILIO_* settings are set; /builders then shows the waitlist instead.
_BUILDER_COOKIE = "hc_builder"
_BUILDER_TTL = 30 * 24 * 3600
_BUILDER_CODE_TTL = 15 * 60
_BUILDER_PATHS = ("/api/builder/links", "/api/agreement/accept", "/api/contacts/add-me")
_builder_db_ready = False
_builder_ok_cache = {}                 # email -> time phone verification was last confirmed
_builder_sms_hits = collections.defaultdict(collections.deque)   # phone hash -> send times
_builder_lock = threading.Lock()


def _twilio_conf():
    sid, tok, svc = (os.environ.get(k) for k in ("TWILIO_ACCOUNT_SID", "TWILIO_AUTH_TOKEN", "TWILIO_VERIFY_SID"))
    return (sid, tok, svc) if sid and tok and svc else None


def _builder_secret() -> str:
    # DO has it as TWILIO_SESSION_SECRET (set 2027-01-01); either name works
    return os.environ.get("BUILDER_SESSION_SECRET") or os.environ.get("TWILIO_SESSION_SECRET") or ""


def _builders_enabled() -> bool:
    return bool(_builder_secret() and _twilio_conf())


def _builder_key(purpose: str) -> bytes:
    secret = _builder_secret()
    return hashlib.sha256(f"hooconnex-builder|{purpose}|".encode() + secret.encode()).digest()


def _builder_mac(purpose: str, msg: str, n: int = 40) -> str:
    import hmac
    return hmac.new(_builder_key(purpose), msg.encode(), hashlib.sha256).hexdigest()[:n]


def _builder_db():
    global _builder_db_ready
    p = _test_department_db_path()
    if not _builder_db_ready:
        conn = db.connect(p)
        try:
            conn.execute("CREATE TABLE IF NOT EXISTS builders (email TEXT PRIMARY KEY, name TEXT NOT NULL, "
                         "phone_hash TEXT UNIQUE, phone_last4 TEXT, email_verified_at TEXT, phone_verified_at TEXT, "
                         "created_at TEXT, ip TEXT)")
            conn.execute("CREATE TABLE IF NOT EXISTS builder_codes (email TEXT NOT NULL, code_hash TEXT NOT NULL, "
                         "expires_at DOUBLE PRECISION NOT NULL, sent_at DOUBLE PRECISION NOT NULL, attempts INTEGER NOT NULL DEFAULT 0)")
            conn.commit()
        finally:
            conn.close()
        _builder_db_ready = True
    return p


def _builder_row(email: str):
    conn = db.connect(_builder_db())
    try:
        r = conn.execute("SELECT * FROM builders WHERE email = ?", (email,)).fetchone()
        return dict(r) if r else None
    finally:
        conn.close()


def _builder_session_email(request: Optional[Request]) -> Optional[str]:
    """The email in a valid builder cookie (email checked; phone maybe not)."""
    import hmac
    if request is None or not _is_hooconnex(request) or not _builder_secret():
        return None
    try:
        e64, exp_s, sig = (request.cookies.get(_BUILDER_COOKIE) or "").split(".")
        email = base64.urlsafe_b64decode(e64 + "=" * (-len(e64) % 4)).decode()
        exp = int(exp_s)
    except (ValueError, UnicodeDecodeError):
        return None
    if exp < time.time() or not hmac.compare_digest(sig, _builder_mac("session", f"{email}|{exp}")):
        return None
    return email


def _builder_email(request: Optional[Request]) -> Optional[str]:
    """A signed-in builder whose phone is checked too (may add links)."""
    email = _builder_session_email(request)
    if not email:
        return None
    if time.time() - _builder_ok_cache.get(email, 0) < 300:
        return email
    try:
        row = _builder_row(email)
    except Exception:
        logger.exception("builder lookup failed")
        return None
    if row and row.get("phone_verified_at"):
        _builder_ok_cache[email] = time.time()
        return email
    return None


def _builder_path(path: str) -> bool:
    return path.startswith(_BUILDER_PATHS)


def _set_builder_cookie(resp, email: str):
    exp = int(time.time()) + _BUILDER_TTL
    e64 = base64.urlsafe_b64encode(email.encode()).decode().rstrip("=")
    resp.set_cookie(_BUILDER_COOKIE, f"{e64}.{exp}.{_builder_mac('session', f'{email}|{exp}')}",
                    max_age=_BUILDER_TTL, httponly=True, secure=True, samesite="lax")


def _normalize_us_phone(raw: str) -> Optional[str]:
    """+1XXXXXXXXXX for a valid US/Canada number, else None (SMS is US/Canada only)."""
    digits = re.sub(r"\D", "", raw or "")
    if len(digits) == 11 and digits.startswith("1"):
        digits = digits[1:]
    if not re.fullmatch(r"[2-9]\d{2}[2-9]\d{6}", digits):
        return None
    return "+1" + digits


def _twilio_verify(action: str, phone: str, code: Optional[str] = None) -> tuple:
    """(ok, detail). action 'send' texts a code; 'check' tests one."""
    import requests
    sid, tok, svc = _twilio_conf()
    base = f"https://verify.twilio.com/v2/Services/{svc}"
    try:
        if action == "send":
            r = requests.post(base + "/Verifications", data={"To": phone, "Channel": "sms"}, auth=(sid, tok), timeout=15)
            if r.status_code in (200, 201):
                return True, str(r.status_code)
            try:   # Twilio's error code + message (no secrets in them), for the log
                j = r.json() or {}
                return False, f"{r.status_code} code={j.get('code')} {str(j.get('message'))[:200]}"
            except Exception:
                return False, str(r.status_code)
        r = requests.post(base + "/VerificationCheck", data={"To": phone, "Code": code}, auth=(sid, tok), timeout=15)
        return r.status_code == 200 and (r.json() or {}).get("status") == "approved", str(r.status_code)
    except Exception as e:
        logger.exception("Twilio Verify %s failed", action)
        return False, type(e).__name__


class BuilderStart(BaseModel):
    name: str = Field(..., max_length=80)
    email: str = Field(..., max_length=254)
    agree: bool = False                                # the user agreement (/terms)
    source: Optional[str] = Field(None, max_length=80)
    turnstile_token: Optional[str] = Field(None, max_length=4096)
    website: Optional[str] = None                      # honeypot


class BuilderCode(BaseModel):
    email: str = Field(..., max_length=254)
    code: str = Field(..., max_length=10)


class BuilderPhone(BaseModel):
    phone: str = Field(..., max_length=30)
    code: Optional[str] = Field(None, max_length=10)


def _builder_off():
    return JSONResponse(status_code=503, content={"success": False, "waitlist": True,
                                                  "error": "Builder sign-up isn't open yet. Join the list instead."})


@app.get("/builders/me")
async def builders_me(request: Request):
    email = _builder_session_email(request)
    row = _builder_row(email) if email else None
    stage = "done" if row and row.get("phone_verified_at") else ("phone" if row else "none")
    return {"enabled": _builders_enabled(), "stage": stage, "name": (row or {}).get("name"),
            "phone_last4": (row or {}).get("phone_last4")}


@app.post("/builders/start")
async def builders_start(req: BuilderStart, request: Request):
    """Step 1: name + email. Emails a 6-digit code."""
    if not _builders_enabled():
        return _builder_off()
    sent = {"success": True, "message": "We emailed you a 6-digit code. It works for 15 minutes."}
    if req.website:
        return sent
    if _demo_rate_limited(request, "builder_start"):
        return JSONResponse(status_code=429, content={"success": False, "error": "Too many sign-ups from your network. Try again later."})
    email = req.email.strip().lower()
    name = re.sub(r"\s+", " ", req.name).strip()
    if not _EMAIL_RE.match(email):
        return JSONResponse(status_code=400, content={"success": False, "error": "Please enter a valid email address."})
    if len(name) < 3 or len(name.split()) < 2 or not re.fullmatch(r"[^\W\d_][^\d<>@]*", name):
        return JSONResponse(status_code=400, content={"success": False, "error": "Please enter your first and last name."})
    if not req.agree:
        return JSONResponse(status_code=400, content={"success": False, "error": "Please agree to the user agreement."})
    ip = _demo_client_ip(request)
    loop = asyncio.get_running_loop()
    if not await loop.run_in_executor(None, _turnstile_ok, req.turnstile_token, ip):
        return JSONResponse(status_code=400, content={"success": False, "error": "The bot check failed. Please try again."})
    now = time.time()
    conn = db.connect(_builder_db())
    try:
        recent = [r["sent_at"] for r in conn.execute("SELECT sent_at FROM builder_codes WHERE email = ? AND sent_at > ?",
                                                     (email, now - 86400)).fetchall()]
        if recent and max(recent) > now - 60:
            return JSONResponse(status_code=429, content={"success": False, "error": "We just sent a code. Wait a minute before asking for another."})
        if len(recent) >= 5:
            return JSONResponse(status_code=429, content={"success": False, "error": "Too many codes for this email today. Try again tomorrow."})
        code = f"{secrets.randbelow(10 ** 6):06d}"
        conn.execute("DELETE FROM builder_codes WHERE email = ? AND sent_at <= ?", (email, now - 86400))
        conn.execute("INSERT INTO builder_codes (email, code_hash, expires_at, sent_at) VALUES (?, ?, ?, ?)",
                     (email, _builder_mac("code", f"{email}|{code}"), now + _BUILDER_CODE_TTL, now))
        row = conn.execute("SELECT phone_verified_at FROM builders WHERE email = ?", (email,)).fetchone()
        if not row:
            conn.execute("INSERT INTO builders (email, name, created_at, ip) VALUES (?, ?, ?, ?)",
                         (email, name, datetime.now(timezone.utc).isoformat(), ip))
        elif not row["phone_verified_at"]:
            conn.execute("UPDATE builders SET name = ? WHERE email = ?", (name, email))
        conn.commit()
    finally:
        conn.close()
    subject = f"Your hooconnex builder code: {code}"
    text = (f"Your hooconnex builder code is {code}. It works for 15 minutes.\n\n"
            "If you didn't ask for this, you can ignore this email.")
    html_body = (f"<p>Your hooconnex builder code is <strong style=\"font-size:1.3em\">{code}</strong>. "
                 "It works for 15 minutes.</p><p>If you didn't ask for this, you can ignore this email.</p>")
    try:
        result = await loop.run_in_executor(None, send_email, email, subject, html_body, text)
    except Exception:
        logger.exception("builder code email failed")
        result = None
    if not (result or {}).get("success"):
        return JSONResponse(status_code=502, content={"success": False, "error": "We couldn't send the email. Please try again."})
    logger.info("BUILDER code sent")
    return sent


@app.post("/builders/verify-email")
async def builders_verify_email(req: BuilderCode, request: Request):
    """Step 2: the emailed code. Sets the builder cookie."""
    if not _builders_enabled():
        return _builder_off()
    if _demo_rate_limited(request, "builder_verify"):
        return JSONResponse(status_code=429, content={"success": False, "error": "Too many tries. Try again later."})
    import hmac
    email, code = req.email.strip().lower(), re.sub(r"\D", "", req.code)
    now = time.time()
    conn = db.connect(_builder_db())
    try:
        row = conn.execute("SELECT sent_at, code_hash, attempts FROM builder_codes WHERE email = ? AND expires_at > ? "
                           "ORDER BY sent_at DESC LIMIT 1", (email, now)).fetchone()
        if not row or row["attempts"] >= 5:
            return JSONResponse(status_code=400, content={"success": False, "error": "That code has expired. Ask for a new one."})
        if not hmac.compare_digest(row["code_hash"], _builder_mac("code", f"{email}|{code}")):
            conn.execute("UPDATE builder_codes SET attempts = attempts + 1 WHERE email = ? AND sent_at = ?",
                         (email, row["sent_at"]))
            conn.commit()
            return JSONResponse(status_code=400, content={"success": False, "error": "That code isn't right. Check the email and try again."})
        conn.execute("DELETE FROM builder_codes WHERE email = ?", (email,))
        conn.execute("UPDATE builders SET email_verified_at = COALESCE(email_verified_at, ?) WHERE email = ?",
                     (datetime.now(timezone.utc).isoformat(), email))
        b = conn.execute("SELECT phone_verified_at FROM builders WHERE email = ?", (email,)).fetchone()
        conn.commit()
    finally:
        conn.close()
    resp = JSONResponse({"success": True, "phone_verified": bool(b and b["phone_verified_at"])})
    _set_builder_cookie(resp, email)
    return resp


def _builder_sms_allowed(phone_hash: str) -> bool:
    now = time.time()
    with _builder_lock:
        q = _builder_sms_hits[phone_hash]
        while q and q[0] < now - 86400:
            q.popleft()
        if (q and q[-1] > now - 60) or len(q) >= 5:
            return False
        q.append(now)
        return True


@app.post("/builders/phone/start")
async def builders_phone_start(req: BuilderPhone, request: Request):
    """Step 3: text a code to a US/Canada number."""
    if not _builders_enabled():
        return _builder_off()
    email = _builder_session_email(request)
    if not email:
        return JSONResponse(status_code=401, content={"success": False, "error": "Start again with your email."})
    phone = _normalize_us_phone(req.phone)
    if not phone:
        return JSONResponse(status_code=400, content={"success": False, "error": "Enter a US or Canada mobile number."})
    ph = _builder_mac("phone", phone, 64)
    conn = db.connect(_builder_db())
    try:
        other = conn.execute("SELECT email FROM builders WHERE phone_hash = ? AND email != ?", (ph, email)).fetchone()
    finally:
        conn.close()
    if other:
        return JSONResponse(status_code=409, content={"success": False, "error": "That number is already used by another builder."})
    if _demo_rate_limited(request, "builder_sms") or not _builder_sms_allowed(ph):
        return JSONResponse(status_code=429, content={"success": False, "error": "Too many texts for now. Wait a minute, or try again tomorrow."})
    ok, detail = await asyncio.get_running_loop().run_in_executor(None, _twilio_verify, "send", phone)
    if not ok:
        logger.warning("BUILDER sms send failed: %s", detail)
        with _builder_lock:   # a failed send doesn't use up the builder's texts
            q = _builder_sms_hits[ph]
            if q:
                q.pop()
        # 400, not 502: the proxy replaces 5xx bodies, and the page then showed nothing (2027-01-01)
        return JSONResponse(status_code=400, content={"success": False, "error": "We couldn't send a text to that number. "
                            "Check the number and try again; if it still fails, our texting is having trouble, so please try later."})
    return {"success": True, "message": f"We texted a code to the number ending {phone[-4:]}."}


@app.post("/builders/phone/check")
async def builders_phone_check(req: BuilderPhone, request: Request):
    """Step 4: the texted code. After this the builder can add links."""
    if not _builders_enabled():
        return _builder_off()
    email = _builder_session_email(request)
    if not email:
        return JSONResponse(status_code=401, content={"success": False, "error": "Start again with your email."})
    if _demo_rate_limited(request, "builder_verify"):
        return JSONResponse(status_code=429, content={"success": False, "error": "Too many tries. Try again later."})
    phone = _normalize_us_phone(req.phone)
    code = re.sub(r"\D", "", req.code or "")
    if not phone or not 4 <= len(code) <= 10:
        return JSONResponse(status_code=400, content={"success": False, "error": "Enter the code from the text."})
    loop = asyncio.get_running_loop()
    ok, detail = await loop.run_in_executor(None, _twilio_verify, "check", phone, code)
    if not ok:
        return JSONResponse(status_code=400, content={"success": False, "error": "That code isn't right, or it has expired."})
    conn = db.connect(_builder_db())
    try:
        try:
            conn.execute("UPDATE builders SET phone_hash = ?, phone_last4 = ?, phone_verified_at = ? WHERE email = ?",
                         (_builder_mac("phone", phone, 64), phone[-4:], datetime.now(timezone.utc).isoformat(), email))
            conn.commit()
        except Exception:
            logger.exception("builder phone save failed")
            return JSONResponse(status_code=409, content={"success": False, "error": "That number is already used by another builder."})
        row = conn.execute("SELECT name FROM builders WHERE email = ?", (email,)).fetchone()
    finally:
        conn.close()
    _builder_ok_cache[email] = time.time()
    try:
        _ml.accept_agreement(_ml_db(), email)   # ticked on the sign-up form
    except Exception:
        logger.exception("builder agreement record failed")
    await loop.run_in_executor(None, _notify_telegram, f"New hooconnex builder: {row['name'] if row else '?'} ({email})")
    return {"success": True, "message": "You're a builder. Start adding the people you know."}


@app.post("/builders/signout")
async def builders_signout():
    resp = JSONResponse({"success": True})
    resp.delete_cookie(_BUILDER_COOKIE)
    return resp


@app.get("/signin")
async def signin(request: Request, next: str = Query(default="/", max_length=500)):
    """Sign-in entry for hooconnex. Cloudflare Access covers this path, so a
    request that reaches here has signed in; send it on. Only local paths."""
    dest = next if re.fullmatch(r"/(?![/\\])[^\s\\]*", next or "") else "/"
    if _request_user_email(request):
        return RedirectResponse(dest, status_code=302)
    return HTMLResponse(
        "<!DOCTYPE html><html><head><meta charset='utf-8'><title>Sign in</title></head>"
        "<body style='font-family:sans-serif;max-width:560px;margin:3rem auto;line-height:1.5'>"
        "<h1>Sign in</h1><p>Signing in is for members. You can search public figures and organizations "
        "without an account on the <a href='/'>main page</a>, or <a href='/request-access'>ask to join</a>.</p>"
        "</body></html>", status_code=200)


def _graph_size_words():
    """("7.5 million", "3.5 million"): connections and nodes in the loaded
    graph, for public pages. Falls back to the 2026-11 figures before load."""
    def words(n):
        return f"{n / 1e6:.1f} million" if n >= 1e6 else f"{n:,}"
    g = _igraph_graph
    if g is not None and g.vcount() > 0:
        return words(g.ecount()), words(g.vcount())
    return "7.5 million", "3.5 million"


# Cloudflare Web Analytics (2026-12-04). Automatic injection was on for
# hooconnex.com but never reached the pages (0 views recorded), so the
# snippet is added here instead, on the public pages only (/welcome, /demo,
# /request-access). The token is public by design; it ends up in the page.
_CF_WEB_ANALYTICS_TOKEN = os.environ.get("CF_WEB_ANALYTICS_TOKEN", "011ed3625a2d464cb9cebcdc6ad334c0")


def _with_web_analytics(page: str, request: Request) -> str:
    if not _CF_WEB_ANALYTICS_TOKEN or not _is_hooconnex(request) or "</body>" not in page:
        return page
    snippet = ("<script defer src=\"https://static.cloudflareinsights.com/beacon.min.js\" "
               f"data-cf-beacon='{{\"token\": \"{html.escape(_CF_WEB_ANALYTICS_TOKEN)}\"}}'></script>")
    return page.replace("</body>", snippet + "</body>", 1)


# Images for social posts (2026-12-04). Under /demo/ so Cloudflare Access's
# existing /demo bypass lets Facebook and Buffer fetch them logged out.
_PUBLIC_IMG_DIR = Path(__file__).with_name("public_img")


@app.get("/demo/img/{name}")
async def demo_public_image(name: str):
    if not re.fullmatch(r"[a-z0-9-]+\.png", name) or not (_PUBLIC_IMG_DIR / name).is_file():
        return PlainTextResponse("Not found", status_code=404)
    return FileResponse(_PUBLIC_IMG_DIR / name, media_type="image/png",
                        headers={"Cache-Control": "public, max-age=86400"})


@app.get("/demo", response_class=HTMLResponse)
async def demo_page(request: Request):
    try:
        page = Path(__file__).with_name("demo.html").read_text(encoding="utf-8")
        page = page.replace("3.4 million", _graph_size_words()[1])
        if _is_hooconnex(request):
            for old, new in (("<title>sixdegrees.net demo</title>", "<title>hooconnex demo</title>"),
                             ("sixdegrees traces", "hooconnex traces"),
                             ("full sixdegrees graph", "full hooconnex graph"),
                             ('<div class="topbar"><span></span>', '<div class="topbar"><a href="/welcome" '
                                              'style="color:var(--accent);text-decoration:none">&larr; hooconnex</a>')):
                page = page.replace(old, new)
        page = _with_turnstile(page)
        page = _with_web_analytics(page, request)
        return HTMLResponse(page, headers={"Cache-Control": "no-cache"})
    except Exception:
        logger.exception("demo page failed to load")
        return HTMLResponse("<h1>Demo unavailable</h1>", status_code=500)


def _with_turnstile(page: str) -> str:
    """Fill the __TURNSTILE_SCRIPT__ / __TURNSTILE_WIDGET__ placeholders (empty without a site key)."""
    site_key = os.environ.get("TURNSTILE_SITE_KEY")
    if not site_key:
        return page.replace("__TURNSTILE_SCRIPT__", "").replace("__TURNSTILE_WIDGET__", "")
    return (page.replace("__TURNSTILE_SCRIPT__",
                         '<script src="https://challenges.cloudflare.com/turnstile/v0/api.js" async defer></script>')
                .replace("__TURNSTILE_WIDGET__",
                         f'<div class="cf-turnstile" data-sitekey="{html.escape(site_key)}"></div>'))


# Public hooconnex landing page (2026-11-11). Cloudflare: a Bypass app covers
# hooconnex.com/welcome, and a redirect rule sends logged-out visitors (no
# CF_Authorization cookie) from hooconnex.com/ to /welcome; "Sign in" links
# use /?signin=1, which the rule skips.
@app.get("/welcome", response_class=HTMLResponse)
async def welcome_page(request: Request):
    if not _is_hooconnex(request) and not os.environ.get("LANDING_ON_ALL_HOSTS"):
        return RedirectResponse("/", status_code=302)
    try:
        page = Path(__file__).with_name("landing.html").read_text(encoding="utf-8")
    except Exception:
        logger.exception("landing page failed to load")
        return RedirectResponse("/request-access", status_code=302)
    edges, nodes = _graph_size_words()
    page = page.replace("__EDGES__", edges).replace("__NODES__", nodes)
    page = _with_web_analytics(page, request)
    return HTMLResponse(page, headers={"Cache-Control": "no-cache"})


@app.get("/api/demo/search")
async def demo_search(request: Request, q: str = Query(default="", max_length=100)):
    if not q or len(q.strip()) < 2:
        return []
    if _demo_rate_limited(request, "search"):
        return JSONResponse(status_code=429, content={"error": "rate_limited"})
    verified = _load_demo_verified()
    out = []
    for e in _find_entry(q.strip()):
        if e["canonical"].lower() in verified:
            out.append({"name": e["canonical"], "degree": e.get("degree")})
            if len(out) >= 8:
                break
    return out


@app.get("/api/demo/path")
async def demo_path(request: Request, src_name: str = Query(default="", max_length=200),
                    tgt_name: str = Query(default="", max_length=200)):
    src, tgt = src_name.strip(), tgt_name.strip()
    verified = _load_demo_verified()
    if not src or not tgt:
        return JSONResponse(status_code=400, content={"error": "missing_names"})
    if src.lower() not in verified or tgt.lower() not in verified:
        return JSONResponse(status_code=400, content={"error": "not_public_figure",
                            "detail": "The demo covers verified public figures only. Pick names from the suggestions."})
    if _demo_rate_limited(request, "path"):
        return JSONResponse(status_code=429, content={"error": "rate_limited"})
    if not _graph_backend_ready():
        return JSONResponse(status_code=503, content={"error": "warming_up"})
    if _path_process_pool is not None:
        loop = asyncio.get_event_loop()
        try:
            res = await loop.run_in_executor(_path_process_pool, _find_path_dispatch, src, tgt, 6, 3, False)
        except concurrent.futures.process.BrokenProcessPool:
            logger.exception("path process pool broken -- demo falling back to inline call")
            res = _find_path_dispatch(src, tgt)
    else:
        res = _find_path_dispatch(src, tgt)
    res = _drop_removed_link_paths(res)
    paths = _demo_redact_paths(res.get("paths") or [], verified)
    _log_anonymous_event(getattr(request.state, "session_id", ""), "demo_path",
                         {"src": src, "tgt": tgt, "found": bool(paths),
                          "ref": (request.query_params.get("ref") or "")[:40],
                          "auto": request.query_params.get("auto") == "1"})
    if res.get("error"):
        return JSONResponse(status_code=502, content={"error": "path_failed"})
    return {"paths": paths}


# --- Daily "Connect A to B" puzzle (gamification Phase 1a; puzzle.py) --------
# Public like /demo: the page lives under /demo/ so Cloudflare Access's /demo
# bypass covers it, and the API under /api/demo/. Built on the first request
# of the day and kept in memory (the app restarts nightly anyway).
try:
    import puzzle as _puzzle
except ImportError:
    from webapp import puzzle as _puzzle

_puzzle_cache = {}            # date -> full puzzle (answers included) or None
_puzzle_lock = threading.Lock()


_POLITICAL_NAME = re.compile(r"\b(democratic|republican|pac|victory fund|party|campaign|caucus|white house|"
                             r"house of representatives|senate|congress|president|governor|committee|dnc|rnc|"
                             r"trump|biden|obama|clinton|pelosi)\b|\b20\d\d$", re.I)   # "Cory 2020"
_political_bits = None
_congress_names = None


def _puzzle_political(node):
    """Politicians and political bodies, kept out of the puzzle: members of
    Congress (congress_ties.json), anyone or anything holding a public office
    link, or named like a party/committee."""
    global _political_bits, _congress_names
    if not node:
        return False
    if _POLITICAL_NAME.search(node) or node.lower() in _puzzle.AVOID:
        return True
    if _congress_names is None:
        _congress_names = {n for k in _load_congress_ties() for n in k.split("|")}
    if node.lower() in _congress_names or (_get_label(node) or "").lower() in _congress_names:
        return True
    i = _igraph_name_to_idx.get(node)
    if i is None or _igraph_cats_vocab is None:
        return False
    if _political_bits is None:
        _political_bits = sum(1 << b for b, c in enumerate(_igraph_cats_vocab)
                              if c in ("PUBLIC_OFFICE", "FELLOW_OFFICEHOLDER"))
    return any(int(_igraph_cats_mask[e]) & _political_bits for e in _igraph_graph.incident(i))


def _puzzle_path(a, b, exclude=None, k=3):
    if _path_process_pool is not None:
        try:
            return _path_process_pool.submit(_find_path_dispatch, a, b, 6, k, False, None, None,
                                             exclude).result(timeout=90)
        except Exception:
            logger.exception("puzzle: path pool failed -- computing inline")
    return _find_path_dispatch(a, b, 6, k, False, exclude=exclude)


def _puzzle_paths(a, b, exclude=None, k=3):
    """Collapsed public-safe paths a -> b (org periods folded, private people
    redacted), never through the names in exclude."""
    res = _drop_removed_link_paths(_puzzle_path(a, b, exclude, k))
    return [_puzzle.collapse(p["path"]) for p in _demo_redact_paths(res.get("paths") or [], _load_demo_verified())]


_PUZZLE_NO_REPEAT_DAYS = 60


def _puzzle_days_used(day):
    """(this day's recorded pair or None, pairs recorded for nearby days):
    a pair isn't used again within _PUZZLE_NO_REPEAT_DAYS either side."""
    try:
        conn = db.connect(_ml_db())
        try:
            rows = conn.execute("SELECT day, a, b FROM puzzle_days WHERE day >= ? AND day <= ?",
                                ((day - timedelta(days=_PUZZLE_NO_REPEAT_DAYS)).isoformat(),
                                 (day + timedelta(days=_PUZZLE_NO_REPEAT_DAYS)).isoformat())).fetchall()
        finally:
            conn.close()
    except Exception:
        logger.exception("puzzle: reading used pairs failed")
        return None, set()
    mine = next(((r["a"], r["b"]) for r in rows if r["day"] == day.isoformat()), None)
    return mine, {(r["a"], r["b"]) for r in rows if r["day"] != day.isoformat()}


def _puzzle_day_record(day, a, b):
    try:
        conn = db.connect(_ml_db())
        try:
            conn.execute("INSERT INTO puzzle_days (day, a, b) VALUES (?, ?, ?) ON CONFLICT (day) DO UPDATE "
                         "SET a = excluded.a, b = excluded.b", (day.isoformat(), a, b))
            conn.commit()
        finally:
            conn.close()
    except Exception:
        logger.exception("puzzle: recording the day's pair failed")


def _puzzle_for(day):
    """The day's puzzle: the first pair (in pair_order) with a playable chain
    whose par is in the weekday's range; failing that, the playable chain
    closest to the range."""
    with _puzzle_lock:
        if day in _puzzle_cache:
            return _puzzle_cache[day]
        verified = _load_demo_verified()
        lo, hi = _puzzle.target_par(day)
        theme_name, _ = _puzzle.theme(day)
        best = None                    # (distance from the par range, puzzle)
        tried = 0
        mine, recent = _puzzle_days_used(day)
        order = [p for p in _puzzle.pair_order(day) if p != mine]
        # recently used pairs go last: tried only if too few fresh ones (a short Sunday theme list)
        order = ([mine] if mine else []) + [p for p in order if p not in recent] + [p for p in order if p in recent]
        for a, b in order:
            if a.lower() not in verified or b.lower() not in verified:
                continue
            if tried >= _puzzle.CONFIG["pairs_to_try"]:
                break
            tried += 1
            for path in sorted(_puzzle_paths(a, b), key=len):
                if not _puzzle.playable(path, _puzzle_political):
                    continue
                par = len(path) - 1
                dist = 0 if lo <= par <= hi else min(abs(par - lo), abs(par - hi))
                if best is None or dist < best[0]:
                    best = (dist, _puzzle.build(day, a, b, path, theme_name))
                if dist == 0:
                    break
            if best and best[0] == 0:
                break
        puz = best[1] if best else None
        if puz is None:
            logger.warning("puzzle: no playable pair for %s", day)
        else:
            _puzzle_day_record(day, puz["a"], puz["b"])
        _puzzle_cache[day] = puz
        for old in [d for d in _puzzle_cache if d < _puzzle.today() - timedelta(days=2)]:
            del _puzzle_cache[old]
        return puz


# Org period nodes ("Acme (in 2016–2019)") hang off their org: picking "Acme"
# means any of them. (graph, {base name: [vertex ids]}), rebuilt when the graph reloads.
_puzzle_period_index = (None, {})


def _puzzle_family(node):
    """Vertex ids standing for node: itself plus its org periods."""
    global _puzzle_period_index
    g = _igraph_graph
    if g is None or not node:
        return []
    if _puzzle_period_index[0] is not g:
        idx = {}
        for i, nm in enumerate(_igraph_nodes):
            if " (in " in nm or " (classes of " in nm:
                idx.setdefault(_puzzle.base_node(nm), []).append(i)
        _puzzle_period_index = (g, idx)
    out = list(_puzzle_period_index[1].get(node, []))
    i = _igraph_name_to_idx.get(node)
    if i is not None:
        out.insert(0, i)
    return out


def _puzzle_node(name):
    """Graph node for a picked name, or None."""
    if not name:
        return None
    if name in _igraph_name_to_idx:
        return name
    r = _resolve_name(name)
    if r and (r in _igraph_name_to_idx or _puzzle_family(r)):
        return r
    return name if _puzzle_family(name) else None


def _puzzle_pickable(node):
    """Players may pick verified public figures and organizations only."""
    if not node or " (in " in node or node.lower() in _puzzle.AVOID or _person_namesake(node):
        return False
    return node.lower() in _load_demo_verified() or not _looks_like_person(node)


# Links players proved today with a source (link_check approved them): they
# count in the puzzle at once, before the nightly rebuild puts them in the
# graph. Rebuilt from user_links when the graph reloads (2026-12-16).
_USER_REL_CATEGORY = {"FAMILY": "FAMILY", "FRIEND": "FRIEND", "CO_DIRECTOR": "CO_DIRECTOR",
                      "BOARD_MEMBER_OF": "CO_DIRECTOR", "CO_EXECUTIVE": "CO_EXECUTIVE", "EMPLOYED_BY": "EMPLOYMENT",
                      "COLLEAGUE": "WEAK_SOCIAL", "EDUCATED_AT": "EDUCATION", "CLASSMATE": "WEAK_SOCIAL",
                      "INVESTOR": "FINANCIAL", "MEMBER_OF": "MEMBERSHIP", "ADVISOR": "ADVISORY",
                      "MET_WITH": "TRAVEL_MET", "ASSOCIATED_WITH": "MEMBERSHIP"}
_puzzle_proved = (None, {})          # (graph, {frozenset({a, b}): link})
_puzzle_proved_lock = threading.Lock()


def _puzzle_proved_link(subject, obj, relation, evidence):
    cat = _USER_REL_CATEGORY.get(relation, "OTHER")
    return {"relation": cat, "cats": [cat], "years": "", "u": subject, "v": obj, "evidence": evidence}


def _puzzle_proved_links():
    """{frozenset({a, b}): link} of recently proved links not yet in the loaded graph."""
    global _puzzle_proved
    with _puzzle_proved_lock:
        if _puzzle_proved[0] is _igraph_graph:
            return _puzzle_proved[1]
        links = {}
        try:
            since = (datetime.now(timezone.utc) - timedelta(days=3)).isoformat()
            conn = db.connect(_ml_db())
            try:
                rows = conn.execute("SELECT subject, object, predicate, evidence FROM user_links WHERE approved_at >= ? "
                                    "AND service_item_id IS NOT NULL", (since,)).fetchall()
            finally:
                conn.close()
            for r in rows:
                try:
                    ev = (json.loads(r["evidence"] or "[]") or [{}])[0]
                except ValueError:
                    ev = {}
                links[frozenset((r["subject"], r["object"]))] = _puzzle_proved_link(
                    r["subject"], r["object"], r["predicate"], ev)
        except Exception:
            logger.exception("puzzle: loading proved links failed")
        _puzzle_proved = (_igraph_graph, links)
        return links


def _puzzle_add_proved(subject, obj, relation, evidence):
    links = _puzzle_proved_links()
    with _puzzle_proved_lock:
        links[frozenset((subject, obj))] = _puzzle_proved_link(subject, obj, relation, evidence)


def _puzzle_link(a, b):
    """The strongest graph link between a and b (org periods count as the org),
    else a link a player proved today: {relation, cats, years, u, v} or None."""
    link = _puzzle_graph_link(a, b)
    if link is None and a and b:
        link = _puzzle_proved_links().get(frozenset((a, b)))
    return link


def _puzzle_graph_link(a, b):
    fa, fb = _puzzle_family(a), _puzzle_family(b)
    if not fa or not fb:
        return None
    small, other = (fa, set(fb)) if len(fa) <= len(fb) else (fb, set(fa))
    best = None
    for i in small:
        for j in _igraph_graph.neighbors(i):
            if j in other:
                eid = _igraph_graph.get_eid(i, j)
                p = float(_igraph_prob[eid])
                if best is None or p > best[0]:
                    best = (p, eid, i, j)
    if best is None:
        return None
    _p, eid, i, j = best
    mask = int(_igraph_cats_mask[eid])
    cats = [_igraph_cats_vocab[k] for k in range(len(_igraph_cats_vocab)) if mask & (1 << k)]
    rel = max(cats, key=lambda c: _CATEGORY_PROB.get(c, 0.0)) if cats else None
    u, v = _igraph_nodes[i], _igraph_nodes[j]
    return {"relation": rel, "cats": cats, "years": _puzzle.years_of(u) or _puzzle.years_of(v), "u": u, "v": v}


# What each link type means, for links with no stored record (2026-12-15):
# says what kind of record joins them instead of naming a source we can't back.
_PUZZLE_REL_WHY = {
    "FAMILY": "Recorded as family members.", "FRIEND": "Recorded as friends or partners.",
    "CO_DIRECTOR": "Served on the same board.", "CO_OFFICER": "Officers of the same organization.",
    "CO_EXECUTIVE": "Executives at the same organization.", "EMPLOYMENT": "Worked for, or at, the same organization.",
    "ADVISORY": "An advisory role.", "MEMBERSHIP": "Members of the same organization.",
    "EDUCATION": "Attended the same school.", "SAME_SCHOOL_OVERLAP": "At the same school at the same time.",
    "SAME_ORG_OVERLAP": "At the same organization at the same time.", "DONATION": "A recorded donation.",
    "FINANCIAL": "A recorded financial tie.", "LOBBYING": "A lobbying relationship.",
    "SEC_INSIDER": "Company insiders in SEC filings.", "CREATIVE_COLLAB": "Worked on the same film, show or record.",
    "AWARD": "Linked through an award.", "TRAVEL_MET": "Recorded as having met or travelled together.",
    "NEWS_COMENTION": "Named together in news coverage.", "CO_OCCURS_DOC": "Named together in documents.",
    "CO_INVENTOR": "Named on the same patent.", "PATENT_ASSIGNED_TO": "A patent assigned to the organization.",
}


def _puzzle_backstory(link):
    """Where a link comes from: the first evidence record with a snippet or
    source, else what the link type means."""
    if link.get("evidence"):                     # proved by a player today
        e = link["evidence"]
        return {"source": e.get("source") or "", "snippet": (e.get("snippet") or "")[:400], "url": e.get("url") or "",
                "added_by_player": True}
    ev = _load_evidence()
    lu, lv = _get_label(link["u"]).lower(), _get_label(link["v"]).lower()
    for rel in [link["relation"]] + [c for c in link["cats"] if c != link["relation"]]:
        for key in (f"{lu}|{lv}|{rel}", f"{lv}|{lu}|{rel}"):
            for item in ev.get(key, []):
                if item.get("snippet") or item.get("source"):
                    return {"source": item.get("source") or "", "snippet": (item.get("snippet") or "")[:400],
                            "url": item.get("url") or ""}
    return {"source": "", "url": "", "snippet": "",
            "why": " ".join(_PUZZLE_REL_WHY[c] for c in _puzzle_rel_order(link)[:2] if c in _PUZZLE_REL_WHY)}


def _puzzle_rel_order(link):
    """The link's types, strongest first."""
    return sorted(link["cats"], key=lambda c: -_CATEGORY_PROB.get(c, 0.0))


def _puzzle_next_step(puz, node, avoid=()):
    """The next step toward the end from node: along the known chain if node
    is on it, else the first nameable step of a fresh path search. Steps in
    avoid (names already in the player's chain) don't count: going back isn't
    progress. None when there's no public route from here."""
    names = [a for a in avoid if a and a != node]
    avoid = {_puzzle.same_key(_puzzle.base_node(a)) for a in [node, *names]}
    fresh = lambda nm: _puzzle.same_key(_puzzle.base_node(nm or "")) not in avoid
    pos = _puzzle.answer_position(puz, node)
    if pos is not None and pos + 1 < len(puz["answer"]) and fresh(puz["answer"][pos + 1]["node"]):
        s = puz["answer"][pos + 1]
        return {"node": s["node"], "label": s["label"], "relation": puz["answer"][pos].get("relation")}
    # a fresh search that doesn't go back through the chain (the most recent picks if it's long); more
    # routes than usual, since a route whose first step is a private person can't be offered
    for path in _puzzle_paths(node, puz["b_node"], exclude=names[-MAX_EXCLUDE:] or None, k=6):
        if len(path) >= 2 and not path[1]["private"] and path[1]["node"] and fresh(path[1]["node"]) \
                and not _puzzle_political(path[1]["node"]):
            return {"node": path[1]["node"], "label": path[1]["label"], "relation": path[0].get("relation")}
    return None


# --- Pick-from-a-list level (2026-12-16) ---------------------------------------
# New players pick each link from ~10 names instead of searching: the next step
# toward the end, a couple of other real links, and well-known names that don't
# link (neighbours of the right answer, so they look plausible).
_puzzle_famous_cache = (None, [])


def _puzzle_famous():
    """Verified public figures in the graph, best connected first: filler choices."""
    global _puzzle_famous_cache
    g = _igraph_graph
    if g is None:
        return []
    if _puzzle_famous_cache[0] is not g:
        verified = _load_demo_verified()
        ranked = sorted(((g.degree(i), nm) for nm, i in _igraph_name_to_idx.items() if nm.lower() in verified),
                        reverse=True)
        _puzzle_famous_cache = (g, [nm for _d, nm in ranked[:1000]])
    return _puzzle_famous_cache[1]


def _puzzle_neighbors(node):
    """Names linked to node (org periods folded into their org)."""
    out = set()
    for i in _puzzle_family(node):
        for j in _igraph_graph.neighbors(i):
            out.add(_puzzle.base_node(_igraph_nodes[j]))
    return out


def _puzzle_household():
    """Household names: everyone in the hand-picked puzzle pairs and themes."""
    out = set()
    for a, b in list(_puzzle.PAIRS) + [p for _t, ps in _puzzle.THEMES for p in ps]:
        out |= {a, b}
    return out


_puzzle_household_cache = (None, [])


def _puzzle_household_nodes():
    """Graph nodes of the household names, sorted (resolved once per graph)."""
    global _puzzle_household_cache
    if _puzzle_household_cache[0] is not _igraph_graph:
        nodes = {_puzzle_node(h) for h in _puzzle_household()}
        _puzzle_household_cache = (_igraph_graph, sorted(n for n in nodes if n))
    return _puzzle_household_cache[1]


def _puzzle_rank(names, rng, verified, limit=40):
    """Up to limit names, best known first: household names, then
    organizations, then other verified people, each by number of links (a
    well-connected person is often a prolific filer nobody has heard of). A
    seeded sample keeps hubs with huge neighbourhoods cheap."""
    names = sorted(names)
    if len(names) > 600:
        names = rng.sample(names, 600)
    household = {n.lower() for n in _puzzle_household()}

    def known(nm):
        i = _igraph_name_to_idx.get(nm)
        low = nm.lower()
        return (low in household, low not in verified, _igraph_graph.degree(i) if i is not None else 0)
    return sorted(names, key=known, reverse=True)[:limit]


def _puzzle_choices(puz, node, chain=()):
    """The names offered for the link after node: {"choices": [...], "stuck": bool}.
    chain is the player's chain so far: never offered, and the right answer
    must move on from it. Same list for the same day, node and chain (cached, seeded)."""
    import random as _random
    if node == puz["b_node"]:
        return {"choices": [], "stuck": False, "done": True}      # the end: nothing left to pick
    cache = puz.setdefault("_choices", {})
    key = (node, tuple(sorted(chain)))
    if key in cache:
        return cache[key]
    verified = _load_demo_verified()
    rng = _random.Random(f"{puz['day']}|{node}")
    near = _puzzle_neighbors(node)
    skip = {node, puz["a_node"]} | set(chain) | {_puzzle.base_node(c) for c in chain}

    def option(nm, right=False):
        if not nm or nm in skip:
            return None
        if nm != puz["b_node"] and (not _puzzle_pickable(nm) or _puzzle_political(nm)):
            return None
        raw = _get_label(nm) or nm
        if raw.isupper() and not right and nm != puz["b_node"]:
            return None             # raw filing names only when they're the right answer
        return {"name": nm, "label": _puzzle.clean(raw), "person": nm.lower() in verified}

    def options(names, want, right=False):
        out = []
        for nm in names:
            o = option(nm, right)
            if o:
                out.append(o)
                if len(out) >= want:
                    break
        return out

    correct = []
    if puz["b_node"] in near:
        correct = options([puz["b_node"]], 1, right=True)
    else:
        nxt = _puzzle_next_step(puz, node, avoid=[puz["a_node"], *chain])
        if nxt:
            correct = options([_puzzle.base_node(nxt["node"])], 1, right=True)
    taken = {o["name"] for o in correct}
    want_linked = _puzzle.CONFIG["choices_linked"] - len(correct)
    linked = options(_puzzle_rank(near - taken - skip, rng, verified), want_linked) if want_linked > 0 else []
    # Plausible wrong answers: well-known names next to the right answer that don't link here. Never the
    # end or anything linked to it: those look like the obvious answer ("Apple" on the way to Tim Cook).
    around = set()
    for o in correct:
        around |= _puzzle_neighbors(o["name"])
    not_wrong = near | taken | {puz["b_node"]} | _puzzle_neighbors(puz["b_node"])
    # Wrong answers: a few names from around the right one, the rest household names.
    pool = _puzzle_rank(around - not_wrong, rng, verified, limit=12)
    rng.shuffle(pool)
    unlinked = options(pool, 4)
    household = [nm for nm in _puzzle_household_nodes() if nm not in not_wrong]
    rng.shuffle(household)
    unlinked += options(household, _puzzle.CONFIG["choices"])
    if len(unlinked) < _puzzle.CONFIG["choices"]:
        famous = [nm for nm in _puzzle_famous()[:300] if nm not in not_wrong]
        unlinked += options(rng.sample(famous, min(len(famous), 40)), _puzzle.CONFIG["choices"])
    out = {"choices": _puzzle.pick_choices(rng, correct, linked, unlinked), "stuck": not correct}
    if len(cache) > 5000:
        cache.clear()
    cache[key] = out
    return out


async def _puzzle_get(day):
    """(puzzle, None) for today's or yesterday's puzzle (rebuilt if the app
    restarted mid-game), or (None, error response)."""
    try:
        d = datetime.strptime(day, "%Y-%m-%d").date()
    except ValueError:
        return None, JSONResponse(status_code=400, content={"error": "bad_day"})
    puz = _puzzle_cache.get(d)
    if puz is None and d not in _puzzle_cache and timedelta(0) <= _puzzle.today() - d <= timedelta(days=1) \
            and _graph_backend_ready():
        puz = await asyncio.get_event_loop().run_in_executor(None, _puzzle_for, d)
    if not puz:
        return None, JSONResponse(status_code=410, content={"error": "puzzle_gone"})
    return puz, None


@app.get("/demo/puzzle", response_class=HTMLResponse)
async def puzzle_page(request: Request):
    try:
        page = Path(__file__).with_name("puzzle.html").read_text(encoding="utf-8")
    except Exception:
        logger.exception("puzzle page failed to load")
        return HTMLResponse("<h1>Puzzle unavailable</h1>", status_code=500)
    if not _is_hooconnex(request):
        page = page.replace("hooconnex", "sixdegrees")
    page = _with_turnstile(page)
    page = _with_web_analytics(page, request)
    return HTMLResponse(page, headers={"Cache-Control": "no-cache"})


@app.get("/api/demo/puzzle")
async def puzzle_today(request: Request):
    if _demo_rate_limited(request, "search"):
        return JSONResponse(status_code=429, content={"error": "rate_limited"})
    if not _graph_backend_ready():
        return JSONResponse(status_code=503, content={"error": "warming_up"})
    day = _puzzle.today()
    puz = await asyncio.get_event_loop().run_in_executor(None, _puzzle_for, day)
    if not puz:
        return JSONResponse(status_code=503, content={"error": "no_puzzle"})
    _log_anonymous_event(getattr(request.state, "session_id", ""), "puzzle_view",
                         {"day": puz["day"], "ref": (request.query_params.get("ref") or "")[:40]})
    return _puzzle.public_view(puz)


@app.get("/api/demo/puzzle/search")
async def puzzle_search(request: Request, q: str = Query(default="", max_length=100)):
    """Names a player can pick: verified public figures and organizations."""
    if not q or len(q.strip()) < 2:
        return []
    if _demo_rate_limited(request, "search"):
        return JSONResponse(status_code=429, content={"error": "rate_limited"})
    verified = _load_demo_verified()
    cands, seen = [], set()
    for e in _find_entry(q.strip()):
        node = e["canonical"]
        if not _puzzle_pickable(node):
            continue
        raw = _get_label(node)
        label = _puzzle.clean(raw)
        key = _puzzle.same_key(label)
        if key in seen:
            continue
        seen.add(key)
        cands.append({"name": node, "label": label, "person": node.lower() in verified,
                      "_caps": raw.isupper() and any(c.isalpha() for c in raw)})
        if len(cands) >= 30:
            break
    # Raw ALL-CAPS filing names ("DREAMWORKS ANIMATION LLC") only when nothing better matches.
    if any(not c["_caps"] for c in cands):
        cands = [c for c in cands if not c["_caps"]]
    return [{k: c[k] for k in ("name", "label", "person")} for c in cands[:8]]


@app.get("/api/demo/puzzle/step")
async def puzzle_step(request: Request, day: str = Query(..., max_length=10),
                      frm: str = Query(..., alias="from", max_length=300), pick: str = Query(..., max_length=300)):
    """Is pick linked to the end of the player's chain? With the backstory if so."""
    if _demo_rate_limited(request, "search"):
        return JSONResponse(status_code=429, content={"error": "rate_limited"})
    puz, err = await _puzzle_get(day)
    if err:
        return err
    a, b = _puzzle_node(frm), _puzzle_node(pick)
    if not a or not (a == puz["a_node"] or _puzzle_pickable(a)):
        return JSONResponse(status_code=400, content={"error": "bad_from"})
    if not b or not (b == puz["b_node"] or _puzzle_pickable(b)):
        return {"ok": False, "reason": "not_pickable"}
    if b == a:
        return {"ok": False, "reason": "same"}
    link = await asyncio.get_event_loop().run_in_executor(None, _puzzle_link, a, b)
    if not link:
        return {"ok": False, "reason": "no_link"}
    return {"ok": True, "node": b, "label": _puzzle.clean(_get_label(b)), "relation": link["relation"],
            "relations": _puzzle_rel_order(link)[:3], "years": link["years"],
            "backstory": _puzzle_backstory(link), "done": b == puz["b_node"]}


@app.get("/api/demo/puzzle/hint")
async def puzzle_hint(request: Request, day: str = Query(..., max_length=10),
                      frm: str = Query(..., alias="from", max_length=300), level: int = Query(..., ge=1, le=3),
                      chain: str = Query("", max_length=4000)):
    """Hint for the next link from the end of the player's chain: 1 the kind
    of link, 2 the kind of person or organization, 3 the name."""
    if _demo_rate_limited(request, "path"):
        return JSONResponse(status_code=429, content={"error": "rate_limited"})
    puz, err = await _puzzle_get(day)
    if err:
        return err
    a = _puzzle_node(frm)
    if not a or not (a == puz["a_node"] or _puzzle_pickable(a)):
        return JSONResponse(status_code=400, content={"error": "bad_from"})
    picks = [puz["a_node"]] + [c for c in chain.split("|") if c][:_puzzle.CONFIG["max_chain"]]
    nxt = await asyncio.get_event_loop().run_in_executor(None, _puzzle_next_step, puz, a, picks)
    if not nxt:
        return {"level": level, "kind": "stuck", "text": "There's no public route from here. Try undoing a link or two."}
    if level == 1:
        return {"level": 1, "kind": "relation", "relation": nxt["relation"]}
    if level == 2:
        person = (nxt["node"] or "").lower() in _load_demo_verified()
        return {"level": 2, "kind": "sector", "text": _puzzle.sector(nxt["label"], person)}
    return {"level": 3, "kind": "name", "text": nxt["label"]}


@app.get("/api/demo/puzzle/choices")
async def puzzle_choices(request: Request, day: str = Query(..., max_length=10),
                         frm: str = Query(..., alias="from", max_length=300),
                         chain: str = Query("", max_length=4000)):
    """The names to pick the next link from (the starting level). chain: the
    player's picks so far, "|"-separated."""
    if _demo_rate_limited(request, "path"):
        return JSONResponse(status_code=429, content={"error": "rate_limited"})
    puz, err = await _puzzle_get(day)
    if err:
        return err
    a = _puzzle_node(frm)
    if not a or not (a == puz["a_node"] or _puzzle_pickable(a)):
        return JSONResponse(status_code=400, content={"error": "bad_from"})
    picks = [c for c in chain.split("|") if c][:_puzzle.CONFIG["max_chain"]]
    return await asyncio.get_event_loop().run_in_executor(None, _puzzle_choices, puz, a, tuple(picks))


@app.get("/api/demo/puzzle/answer")
async def puzzle_answer(request: Request, day: str = Query(..., max_length=10)):
    """The known chain, for the end screen."""
    if _demo_rate_limited(request, "search"):
        return JSONResponse(status_code=429, content={"error": "rate_limited"})
    puz, err = await _puzzle_get(day)
    return err or _puzzle.answer_view(puz)


@app.get("/api/demo/puzzle/done")
async def puzzle_done(request: Request, day: str = Query(..., max_length=10), solved: int = Query(0, ge=0, le=1),
                      links: int = Query(0, ge=0, le=50), par: int = Query(0, ge=0, le=20),
                      hints: int = Query(0, ge=0, le=10), wrong: int = Query(0, ge=0, le=20),
                      points: int = Query(0, ge=0, le=1000)):
    if _demo_rate_limited(request, "search"):
        return JSONResponse(status_code=429, content={"error": "rate_limited"})
    _log_anonymous_event(getattr(request.state, "session_id", ""), "puzzle_done",
                         {"day": day, "solved": solved, "links": links, "par": par, "hints": hints,
                          "wrong": wrong, "points": points, "ref": (request.query_params.get("ref") or "")[:40],
                          "mode": (request.query_params.get("mode") or "")[:10]})
    return {"ok": True}


# --- Leaderboard (2026-12-16) ----------------------------------------------------
# The board is public (under /api/demo/); posting a score needs a signed-in
# player, so /api/puzzle/* sits behind Cloudflare Access. The public page asks
# /api/puzzle/me whether the visitor is signed in (a logged-out fetch is
# redirected to the Access login, which the page reads as "not signed in").
class PuzzleScoreReq(BaseModel):
    day: str = Field(..., max_length=10)
    chain: list[str] = Field(default_factory=list, max_length=20)
    hints: int = Field(0, ge=0, le=10)
    wrong: int = Field(0, ge=0, le=20)
    mode: str = Field("classic", max_length=10)


@app.get("/api/puzzle/me")
async def puzzle_me(request: Request):
    email = _request_user_email(request)
    if not email:
        return JSONResponse(status_code=401, content={"signed_in": False})
    return {"signed_in": True, "name": _puzzle.board_name(_display_name_for_email(email))}


def _puzzle_check_chain(puz, chain):
    """(solved, links) if every link of the player's chain is in the graph, else None."""
    prev = puz["a_node"]
    for nm in chain:
        node = _puzzle_node(nm)
        if not node or not (node == puz["b_node"] or _puzzle_pickable(node)) or not _puzzle_link(prev, node):
            return None
        prev = node
    return prev == puz["b_node"], len(chain)


@app.post("/api/puzzle/score")
async def puzzle_score(request: Request, req: PuzzleScoreReq):
    """A signed-in player's finished game. Only the first one each day counts;
    the server checks the chain and works out the points itself."""
    email = _request_user_email(request)
    if not email:
        return JSONResponse(status_code=401, content={"error": "sign_in_required"})
    puz, err = await _puzzle_get(req.day)
    if err:
        return err
    C = _puzzle.CONFIG
    if len(req.chain) > C["max_chain"] or req.hints > C["max_hints"] or req.wrong > C["max_wrong"]:
        return JSONResponse(status_code=400, content={"error": "bad_game"})
    checked = await asyncio.get_event_loop().run_in_executor(None, _puzzle_check_chain, puz, req.chain)
    if checked is None:
        return JSONResponse(status_code=400, content={"error": "bad_chain"})
    solved, links = checked
    mode = "expert" if req.mode == "expert" else "classic"
    points = _puzzle.score(solved, links, puz["par"], req.hints, req.wrong, expert=mode == "expert")
    conn = db.connect(_ml_db())
    try:
        cur = conn.execute("INSERT INTO puzzle_scores (email, day, points, solved, links, par, hints, wrong, mode, at) "
                           "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT (email, day) DO NOTHING",
                           (email, puz["day"], points, int(solved), links, puz["par"], req.hints, req.wrong, mode,
                            datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")))
        conn.commit()
        recorded = (cur.rowcount or 0) > 0
    finally:
        conn.close()
    return {"ok": True, "points": points, "recorded": recorded}


# --- "Know better?" suggestions, checked on the spot (2026-12-16) ---------------
# A signed-in player who misses a link can give a source. link_check reads it:
# a clear yes becomes a user link (in the map after the nightly rebuild), a
# clear no is explained, and only unsure cases reach the admin queue.
try:
    import link_check as _link_check
except ImportError:
    from webapp import link_check as _link_check
from urllib.parse import urlparse as _urlparse

_PUZZLE_SUGGEST_PER_DAY = 20


class PuzzleSuggestReq(BaseModel):
    a: str = Field(..., min_length=2, max_length=300)
    b: str = Field(..., min_length=2, max_length=300)
    kind: str = Field("other", max_length=60)
    source_name: str = Field("", max_length=100)
    source_url: str = Field(..., min_length=8, max_length=2000)
    snippet: str = Field(..., min_length=5, max_length=1000)
    day: str = Field("", max_length=10)       # the player's puzzle, so a proved pick can join their chain


def _link_check_client():
    import anthropic
    return anthropic.Anthropic(api_key=mentioned_with_fallback._get_anthropic_key(), timeout=60, max_retries=2)


@app.post("/api/puzzle/suggest")
async def puzzle_suggest(request: Request, req: PuzzleSuggestReq):
    email = _request_user_email(request)
    if not email:
        return JSONResponse(status_code=401, content={"error": "sign_in_required"})
    a, b = _puzzle_node(req.a), _puzzle_node(req.b)
    if not a or not b or a == b or not all(_puzzle_pickable(n) or n.lower() in _load_demo_verified() for n in (a, b)):
        return JSONResponse(status_code=400, content={"error": "bad_names"})
    verified = _load_demo_verified()
    a_person, b_person = a.lower() in verified, b.lower() in verified
    since = (datetime.now(timezone.utc) - timedelta(days=1)).strftime("%Y-%m-%d %H:%M:%S")
    conn = db.connect(_ml_db())
    try:
        n = conn.execute("SELECT COUNT(*) AS n FROM service_items WHERE item_type = 'suggestion' AND submitter_email = ? "
                         "AND created_at >= ?", (email, since)).fetchone()["n"]
    finally:
        conn.close()
    if n >= _PUZZLE_SUGGEST_PER_DAY:
        return JSONResponse(status_code=429, content={"error": "too_many_today"})
    a_label, b_label = _puzzle.clean(_get_label(a)), _puzzle.clean(_get_label(b))

    def run_check():
        return _link_check.check(req.source_url.strip(), a_label, b_label, req.kind, req.snippet,
                                 a_person, b_person, client=_link_check_client())
    res = await asyncio.get_event_loop().run_in_executor(None, run_check)
    status = {"approved": "approved", "rejected": "rejected"}.get(res["status"], "new")
    now_str = datetime.now(timezone.utc).isoformat()
    org = not (a_person and b_person)
    claimed = {"worked together": "EMPLOYED_BY" if org else "COLLEAGUE", "served on the same board":
               "BOARD_MEMBER_OF" if org else "CO_DIRECTOR", "family": "FAMILY", "friends or partners": "FRIEND",
               "studied together": "EDUCATED_AT" if org else "CLASSMATE"}.get(req.kind, "ASSOCIATED_WITH")
    meta = {"subject": a_label, "predicate": res["relation"] or claimed, "object": b_label,
            "source_name": req.source_name.strip() or _urlparse(req.source_url).hostname or "",
            "source_url": req.source_url.strip(), "snippet": req.snippet.strip(), "origin": "puzzle",
            "auto_check": {"status": res["status"], "reason": res["reason"], "quote": res["quote"],
                           "detail": res["detail"]}}
    title = ("Suggestion (puzzle, needs a look): " if status == "new" else "Suggestion (puzzle, auto-checked): ") + \
        f"{a_label} – {b_label}"
    conn = db.connect(_ml_db())
    try:
        cur = conn.cursor()
        cur.execute("INSERT INTO service_items (item_type, status, priority, subject, body, submitter_email, metadata, "
                    "reviewed_by, reviewed_at, resolution_note) VALUES ('suggestion', ?, 'normal', ?, ?, ?, ?, ?, ?, ?)",
                    (status, title, req.snippet.strip(), email, json.dumps(meta),
                     None if status == "new" else "auto-check", None if status == "new" else now_str,
                     f"auto-check: {res['status']} -- {res['reason']}"))
        conn.commit()
        row = conn.execute("SELECT id FROM service_items WHERE submitter_email = ? AND subject = ? ORDER BY id DESC LIMIT 1",
                           (email, title)).fetchone()      # works on SQLite and Postgres alike
        item_id = row["id"] if row else None
        if status == "approved":
            # Person first when there is one (user_links' subject is the person side).
            s, o, s_person, o_person = (a, b, a_person, b_person) if a_person or not b_person else (b, a, b_person, a_person)
            evidence = {"source": meta["source_name"], "url": meta["source_url"],
                        "snippet": res["quote"] or req.snippet.strip()}
            conn.execute("INSERT INTO user_links (service_item_id, subject, subject_type, object, object_type, predicate, "
                         "submitter_email, evidence, approved_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                         (item_id, s, "PERSON" if s_person else "ORG", o, "PERSON" if o_person else "ORG",
                          res["relation"], email, json.dumps([evidence]), now_str))
            conn.commit()
            _puzzle_add_proved(s, o, res["relation"], evidence)     # counts in the puzzle now, for everyone
    finally:
        conn.close()
    step = None
    if status == "approved":
        # The proved pick joins the player's chain like any linked pick.
        link = _puzzle_link(a, b)
        puz = (await _puzzle_get(req.day))[0] if req.day else None
        if link:
            step = {"ok": True, "node": b, "label": b_label, "relation": link["relation"],
                    "relations": _puzzle_rel_order(link)[:3], "years": link["years"],
                    "backstory": _puzzle_backstory(link), "done": bool(puz) and b == puz["b_node"]}
    if status == "new":
        try:
            _notify_operator_of_new_submission("suggestion", f"{a_label} – {b_label} (puzzle; auto-check unsure)",
                                               f"{res['reason']}\n{req.source_url.strip()}", email)
        except Exception:
            logger.exception("puzzle suggest: operator alert failed")
    _log_anonymous_event("", "puzzle_suggest", {"status": res["status"], "detail": (res["detail"] or "")[:80]})
    return {"status": res["status"], "reason": res["reason"], "relation": res["relation"],
            "relation_text": _link_check.RELATIONS.get(res["relation"] or "", ""), "step": step}


@app.get("/api/demo/puzzle/leaderboard")
async def puzzle_leaderboard(request: Request, day: str = Query("", max_length=10)):
    """Today's best scores and the all-time totals: first name and last initial only."""
    if _demo_rate_limited(request, "search"):
        return JSONResponse(status_code=429, content={"error": "rate_limited"})
    day = day or _puzzle.today().isoformat()
    n = _puzzle.CONFIG["leaderboard_size"]
    conn = db.connect(_ml_db())
    try:
        today = conn.execute("SELECT email, points, links, par, mode FROM puzzle_scores WHERE day = ? AND solved = 1 "
                             "ORDER BY points DESC, links ASC, at ASC LIMIT ?", (day, n)).fetchall()
        alltime = conn.execute("SELECT email, SUM(points) AS points, COUNT(*) AS games FROM puzzle_scores "
                               "GROUP BY email ORDER BY SUM(points) DESC, COUNT(*) DESC LIMIT ?", (n,)).fetchall()
    finally:
        conn.close()
    names = {}

    def who(email):
        if email not in names:
            names[email] = _puzzle.board_name(_display_name_for_email(email))
        return names[email]
    return {"day": day,
            "today": [{"name": who(r["email"]), "points": r["points"], "links": r["links"], "par": r["par"],
                       "mode": r["mode"]} for r in today],
            "all_time": [{"name": who(r["email"]), "points": int(r["points"] or 0), "games": r["games"]}
                         for r in alltime]}


# --- "Find your map" (/demo/map, 2026-12-19) ---------------------------------
# A free look before any sign-up: the visitor names up to two places they
# worked or studied (any organization or school) and sees how many steps they
# are from three well-known people, with the path. The first link is "people
# at <place>", not a person: being at Google doesn't mean knowing its board.
# Public like /demo and the puzzle: page under /demo/, API under /api/demo/.
# Paths skip the puzzle's AVOID names and the biggest political hubs, prefer
# go-betweens who aren't political, then fewer private people, then shorter.
# Chosen 2026-12-19 from 13 names over 15 common employers and colleges: the
# shortest paths with the fewest private go-betweens, across fields (Taylor
# Swift's ran 5-6 links through a "James Taylor" namesake).
_MAP_TARGETS = ["Oprah Winfrey", "Tom Hanks", "Bill Gates"]
# Newly elected officials a link may target instead (/demo/map?to=<name>, 2026-12-20): ads
# about routes to people building new teams after the 2026 elections. Only names listed
# here are accepted, each with its title and an example place for the first, finished map.
_MAP_OFFICIALS = {
    "Amy Acton": ("Governor-elect of Ohio", "Ohio State University"),
    "Jocelyn Benson": ("Governor-elect of Michigan", "University of Michigan"),
    "Tommy Tuberville": ("Governor-elect of Alabama", "Auburn University"),
    "Marsha Blackburn": ("Governor-elect of Tennessee", "Vanderbilt University"),
    "Deb Haaland": ("Governor-elect of New Mexico", "University of New Mexico"),
    "Phil Weiser": ("Governor-elect of Colorado", "University of Colorado Boulder"),
    "Alan Wilson": ("Governor-elect of South Carolina", "University of South Carolina"),
    "David Crowley": ("Governor-elect of Wisconsin", "University of Wisconsin-Madison"),
    "Helena Foulkes": ("Governor-elect of Rhode Island", "Brown University"),
}


def _map_official(name):
    """(node, display name, title, example place node) for an allowed ?to= name, else None."""
    for key, (title, example) in _MAP_OFFICIALS.items():
        if (name or "").strip().lower() == key.lower():
            node = _puzzle_node(key)
            if not node:
                return None
            ex = example if example in (_igraph_name_to_idx or {}) else _resolve_name(example)
            return node, key, title, (ex if _map_place_ok(ex) else None)
    return None
_MAP_SKIP_HUBS = ["Barack Obama", "Donald Trump", "Joe Biden", "Kamala Harris", "Hillary Clinton",
                  "Mitt Romney", "Michelle Obama", "Bill Clinton"]
_MAP_ORG_JUNK = re.compile(r"\b(pac|netpac|political|committee|for congress|for senate|for president|"
                           r"victory|campaign|for governor|for mayor|licensing|intellectual property|"
                           r"apollo|ip holdings?)\b", re.I)
_MAP_MIN_DEGREE = 5
_map_cache = {}               # (place node, target node) -> collapsed path or None
_MAP_CACHE_MAX = 20_000
_map_exclude_nodes = None
_map_threads = concurrent.futures.ThreadPoolExecutor(max_workers=6, thread_name_prefix="demo-map")


def _map_place_ok(node, verified=None):
    """An organization or school a visitor may pick: in the graph, not a
    person (public or private), not an org period node, not a campaign or
    political committee."""
    if not node or node not in (_igraph_name_to_idx or {}):
        return False
    if " (in " in node or " (classes of " in node:
        return False
    verified = verified if verified is not None else _load_demo_verified()
    if node.lower() in verified or _person_namesake(node):
        return False
    if _looks_like_person(node) and not _ORG_JOINERS.search(node):
        return False
    return not (_MAP_ORG_JUNK.search(node) or _POLITICAL_NAME.search(node))


def _map_exclude():
    global _map_exclude_nodes
    if _map_exclude_nodes is None:
        names = list(_puzzle.AVOID) + _MAP_SKIP_HUBS
        _map_exclude_nodes = sorted({n for n in (_puzzle_node(x) for x in names) if n})
    return _map_exclude_nodes


def _map_targets():
    return [n for n in (_puzzle_node(t) for t in _MAP_TARGETS) if n]


def _map_route(place, target):
    """Best public-safe path place -> target (collapsed, private people
    redacted), or None. Cached: the same big employers and schools repeat."""
    key = (place, target)
    if key in _map_cache:
        return _map_cache[key]
    try:
        paths = _puzzle_paths(place, target, exclude=_map_exclude(), k=3)
    except Exception:
        logger.exception("demo map: path %s -> %s failed", place, target)
        return None                                   # not cached: may work next time

    def rank(p):
        middle = p[1:-1]
        political = any(s.get("node") and _puzzle_political(s["node"]) for s in middle)
        return (political, len(p), sum(1 for s in middle if s.get("private")))
    best = min(paths, key=rank) if paths else None
    if len(_map_cache) >= _MAP_CACHE_MAX:
        _map_cache.clear()
    _map_cache[key] = best
    return best


def _map_compute(places, targets=None):
    """[{target, steps, via, path}] for each map target, best place first."""
    targets = targets or _map_targets()
    jobs = {(p, t): _map_threads.submit(_map_route, p, t) for p in places for t in targets}
    out = []
    for t in targets:
        found = []
        for p in places:
            try:
                path = jobs[(p, t)].result(timeout=120)
            except Exception:
                logger.exception("demo map: route failed")
                path = None
            if path:
                found.append((len(path), p, path))
        if not found:
            out.append({"target": _get_label(t) or t, "steps": None, "via": None, "path": []})
            continue
        _, place, path = min(found, key=lambda x: x[0])
        out.append({"target": _get_label(t) or t, "via": _puzzle.clean(_get_label(place) or place),
                    "steps": len(path),            # "you -> people at the place" is the first step
                    "path": [{"label": s["label"], "private": s["private"], "relation": s.get("relation")}
                             for s in path]})
    return out


@app.get("/demo/map", response_class=HTMLResponse)
async def map_page(request: Request):
    try:
        page = Path(__file__).with_name("map.html").read_text(encoding="utf-8")
    except Exception:
        logger.exception("map page failed to load")
        return HTMLResponse("<h1>Map unavailable</h1>", status_code=500)
    if not _is_hooconnex(request):
        page = page.replace("hooconnex.com", "sixdegrees.net").replace("hooconnex", "sixdegrees")
    site_key = os.environ.get("TURNSTILE_SITE_KEY")
    if site_key:
        page = page.replace("__TURNSTILE_SCRIPT__",
                            '<script src="https://challenges.cloudflare.com/turnstile/v0/api.js" async defer></script>')
        page = page.replace("__TURNSTILE_WIDGET__", f'<div class="cf-turnstile" data-sitekey="{html.escape(site_key)}"></div>')
    else:
        page = page.replace("__TURNSTILE_SCRIPT__", "").replace("__TURNSTILE_WIDGET__", "")
    official = _map_official(request.query_params.get("to")) if _graph_backend_ready() else None
    if official:
        _, who, title, example = official
        page = page.replace("__TARGETS__", html.escape(f"{title.split(' of ')[0]} {who}"))
        cfg = {"to": who, "title": title, "example": example,
               "example_label": _puzzle.clean(_get_label(example) or example) if example else None}
    else:
        page = page.replace("__TARGETS__", html.escape(", ".join(_MAP_TARGETS[:-1]) + " and " + _MAP_TARGETS[-1]))
        cfg = None
    page = page.replace("__MAP_TO__", json.dumps(cfg).replace("<", "\\u003c"))
    page = page.replace("__NODES__", _graph_size_words()[1])
    _log_anonymous_event(getattr(request.state, "session_id", ""), "demo_map_view",
                         {"ref": (request.query_params.get("ref") or "")[:40]})
    return HTMLResponse(_with_web_analytics(page, request), headers={"Cache-Control": "no-cache"})


def _map_place_candidates(q, limit=300):
    """Names to consider for the place box: the shared search's matches, plus
    every name that starts with the query. The shared search fills its page
    with people and small namesakes, so "target" alone never reached Target
    Corporation (local check 2026-12-19)."""
    out = [e["canonical"] for e in _find_entry(q.strip())[:40]]
    ql = re.sub(r"\s+", " ", q.lower()).strip()
    if _search_canon_keys:
        lo = bisect.bisect_left(_search_canon_keys, ql)
        hi = bisect.bisect_left(_search_canon_keys, ql + "￿")
        out += [_search_index[i]["canonical"] for i in _search_canon_refs[lo:min(hi, lo + limit)]]
    return out


@app.get("/api/demo/map/places")
async def map_places(request: Request, q: str = Query(default="", max_length=100)):
    """Autocomplete: organizations and schools only, best connected first."""
    if not q or len(q.strip()) < 2:
        return []
    if _demo_rate_limited(request, "search"):
        return JSONResponse(status_code=429, content={"error": "rate_limited"})
    if not _graph_backend_ready():
        return JSONResponse(status_code=503, content={"error": "warming_up"})
    verified = _load_demo_verified()
    seen, out = set(), []
    for name in _map_place_candidates(q):
        node = name if name in _igraph_name_to_idx else _resolve_name(name)
        if node in seen or not _map_place_ok(node, verified):
            continue
        seen.add(node)
        deg = _igraph_graph.degree(_igraph_name_to_idx[node])
        if deg >= _MAP_MIN_DEGREE:
            out.append({"name": node, "label": _puzzle.clean(_get_label(node) or node), "degree": deg})
    out.sort(key=lambda x: -x["degree"])
    return [{"name": x["name"], "label": x["label"]} for x in out[:8]]


@app.get("/api/demo/map")
async def map_result(request: Request, place: List[str] = Query(default=[]),
                     to: str = Query(default="", max_length=100)):
    places = []
    for p in place[:2]:
        p = (p or "").strip()[:300]
        node = p if p in (_igraph_name_to_idx or {}) else (_resolve_name(p) if p else None)
        if node and node not in places:
            places.append(node)
    if not _graph_backend_ready():
        return JSONResponse(status_code=503, content={"error": "warming_up"})
    verified = _load_demo_verified()
    if not places or not all(_map_place_ok(p, verified) for p in places):
        return JSONResponse(status_code=400, content={"error": "pick_from_list",
                            "detail": "Pick each place from the suggestions."})
    targets = None
    if to:
        official = _map_official(to)
        if not official:
            return JSONResponse(status_code=400, content={"error": "unknown_target",
                                "detail": "That person isn't available on this map."})
        targets = [official[0]]
    if _demo_rate_limited(request, "path"):
        return JSONResponse(status_code=429, content={"error": "rate_limited"})
    loop = asyncio.get_running_loop()
    maps = await loop.run_in_executor(None, _map_compute, places, targets)
    _log_anonymous_event(getattr(request.state, "session_id", ""), "demo_map",
                         {"places": places, "steps": [m["steps"] for m in maps], "to": to[:100],
                          "example": request.query_params.get("example") == "1",
                          "ref": (request.query_params.get("ref") or "")[:40]})
    return {"places": [_puzzle.clean(_get_label(p) or p) for p in places], "maps": maps}


_MAP_EVENTS = {"map_shown", "signup_open", "signup_sent", "updates_sent", "share", "example_shown",
               # inline sign-up on /demo and /demo/puzzle (2026-12-20); logged under their own names
               "demo_signup_open", "demo_signup_sent", "puzzle_signup_open", "puzzle_signup_sent",
               # /demo/hill funnel (2026-12-22)
               "hill_state", "hill_member", "hill_try", "hill_found", "hill_nopath", "hill_history",
               "hill_fallback", "hill_intro_copy", "hill_apply_click", "hill_signup_open", "hill_signup_sent",
               "hill_updates_sent"}


@app.get("/api/demo/map/event")
async def map_event(request: Request, e: str = Query(default="", max_length=20),
                    ref: str = Query(default="", max_length=40)):
    """Funnel steps the page reports (no personal data)."""
    if e not in _MAP_EVENTS:
        return JSONResponse(status_code=400, content={"error": "unknown_event"})
    if _demo_rate_limited(request, "search"):
        return JSONResponse(status_code=429, content={"error": "rate_limited"})
    name = e if e.startswith(("demo_", "puzzle_", "hill_")) else "demo_map_" + e
    _log_anonymous_event(getattr(request.state, "session_id", ""), name, {"ref": ref[:40]})
    return {"ok": True}


# --- Paths to members of Congress for internships and jobs (/demo/hill, 2026-12-22) ----
# Pick a state, then a member (new ones first), then where you start: places you
# worked or studied, or a person already in the network (public figures only, as
# in /demo; your own contacts need an account). Up to 3 tries in the page, then
# it asks for more work and school history and tries everything at once.
# Members come from hill_members.json.gz (build_hill_members.py, congress-
# legislators "current", shipped nightly). A member is offered only if the graph
# knows them as a verified public figure, so the path's end is never redacted.
# Paths prefer real working ties: donations, news co-mentions and the like
# can't carry an introduction, so they rank last.
_HILL_PATH = DATA_DIR / "hill_members.json.gz"
_hill_state = {"mtime": None, "data": None, "nodes": {}}
_HILL_WEAK = {"DONATION", "NEWS_COMENTION", "CO_OCCURS_DOC", "WEAK_SOCIAL", "LOBBYING", "OTHER"}
_HILL_MAX_SOURCES = 6


def _hill_data():
    """hill_members.json.gz, reloaded when the file changes; None if missing."""
    try:
        mtime = _HILL_PATH.stat().st_mtime
    except OSError:
        return None
    if _hill_state["mtime"] != mtime:
        try:
            with gzip.open(_HILL_PATH, "rt", encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError):
            logger.exception("hill: members file unreadable")
            return _hill_state["data"]
        _hill_state.update(mtime=mtime, data=data, nodes={})
    return _hill_state["data"]


def _hill_member_node(m):
    """The member's graph node if it is a verified public figure, else None (cached per graph)."""
    g = _igraph_graph
    key = (id(g), m.get("bioguide") or m["name"])
    if key in _hill_state["nodes"]:
        return _hill_state["nodes"][key]
    verified = _load_demo_verified()
    node = None
    for n in m.get("names") or [m["name"]]:
        cand = _puzzle_node(n)
        if cand and cand.lower() in verified and not _person_namesake(cand):
            node = cand
            break
    _hill_state["nodes"][key] = node
    return node


def _hill_member(bioguide):
    data = _hill_data() or {}
    return next((m for m in data.get("members", []) if m.get("bioguide") == bioguide), None)


def _hill_title(m):
    if m["chamber"] == "Senate":
        return "Senator"
    return "Delegate" if m["state"] in ("DC", "PR", "GU", "VI", "AS", "MP") else "Representative"


def _hill_route(src, target):
    """Best public-safe path src -> target, strong ties first; None if none. Cached."""
    key = ("hill", src, target)
    if key in _map_cache:
        return _map_cache[key]
    try:
        paths = _puzzle_paths(src, target, exclude=[n for n in _map_exclude() if n not in (src, target)], k=3)
    except Exception:
        logger.exception("hill: path %s -> %s failed", src, target)
        return None

    def rank(p):
        weak = sum(1 for s in p[:-1] if (s.get("relation") or "OTHER") in _HILL_WEAK)
        return (weak, len(p), sum(1 for s in p[1:-1] if s.get("private")))
    best = min(paths, key=rank) if paths else None
    if len(_map_cache) >= _MAP_CACHE_MAX:
        _map_cache.clear()
    _map_cache[key] = best
    return best


def _hill_compute(sources, target):
    """[{from, kind, steps, path}] per source (kind 'place' or 'person'), best first."""
    jobs = [(node, kind, _map_threads.submit(_hill_route, node, target)) for node, kind in sources]
    out = []
    for node, kind, job in jobs:
        try:
            path = job.result(timeout=120)
        except Exception:
            logger.exception("hill: route failed")
            path = None
        label = _puzzle.clean(_get_label(node) or node)
        if not path:
            out.append({"from": label, "kind": kind, "steps": None, "path": []})
            continue
        steps = [{"label": s["label"], "private": s["private"], "relation": s.get("relation"),
                  "weak": (s.get("relation") or "OTHER") in _HILL_WEAK} for s in path]
        # "you -> people at the place" or "you -> the person you know" is the first step
        out.append({"from": label, "kind": kind, "steps": len(path), "path": steps})
    out.sort(key=lambda r: (r["steps"] is None, r["steps"] or 0))
    return out


@app.get("/demo/hill", response_class=HTMLResponse)
async def hill_page(request: Request):
    try:
        page = Path(__file__).with_name("hill.html").read_text(encoding="utf-8")
    except Exception:
        logger.exception("hill page failed to load")
        return HTMLResponse("<h1>Page unavailable</h1>", status_code=500)
    if not _is_hooconnex(request):
        page = page.replace("hooconnex.com", "sixdegrees.net").replace("hooconnex", "sixdegrees")
    site_key = os.environ.get("TURNSTILE_SITE_KEY")
    if site_key:
        page = page.replace("__TURNSTILE_SCRIPT__",
                            '<script src="https://challenges.cloudflare.com/turnstile/v0/api.js" async defer></script>')
        page = page.replace("__TURNSTILE_WIDGET__", f'<div class="cf-turnstile" data-sitekey="{html.escape(site_key)}"></div>')
    else:
        page = page.replace("__TURNSTILE_SCRIPT__", "").replace("__TURNSTILE_WIDGET__", "")
    data = _hill_data() or {}
    states = data.get("states") or {}
    present = sorted({m["state"] for m in data.get("members", [])}, key=lambda s: states.get(s, s))
    page = page.replace("__STATES__", json.dumps([[s, states.get(s, s)] for s in present]).replace("<", "\\u003c"))
    page = page.replace("__NODES__", _graph_size_words()[1])
    _log_anonymous_event(getattr(request.state, "session_id", ""), "demo_hill_view",
                         {"ref": (request.query_params.get("ref") or "")[:40],
                          "state": (request.query_params.get("state") or "")[:2]})
    return HTMLResponse(_with_web_analytics(page, request), headers={"Cache-Control": "no-cache"})


@app.get("/api/demo/hill/members")
async def hill_members(request: Request, state: str = Query(default="", max_length=2)):
    """Sitting members for a state: new in their chamber first, then senators, then House by district."""
    if _demo_rate_limited(request, "search"):
        return JSONResponse(status_code=429, content={"error": "rate_limited"})
    data = _hill_data()
    if not data:
        return JSONResponse(status_code=503, content={"error": "not_ready"})
    st = state.upper()
    if st not in (data.get("states") or {}):
        return JSONResponse(status_code=400, content={"error": "unknown_state"})
    ready = _graph_backend_ready()
    members = [m for m in data["members"] if m["state"] == st]
    out = [{"id": m["bioguide"], "name": m["name"], "title": _hill_title(m), "chamber": m["chamber"],
            "district": m["district"], "party": m["party"], "new": m["new"], "since": m["since"],
            "url": m["url"], "available": bool(ready and _hill_member_node(m))} for m in members]
    return {"state": data["states"][st], "congress_start": data.get("congress_start"), "members": out}


@app.get("/api/demo/hill/route")
async def hill_route(request: Request, to: str = Query(default="", max_length=10),
                     place: List[str] = Query(default=[]), person: str = Query(default="", max_length=200)):
    m = _hill_member(to.strip())
    if not m:
        return JSONResponse(status_code=400, content={"error": "unknown_member",
                            "detail": "Pick a member of Congress from the list."})
    if not _graph_backend_ready():
        return JSONResponse(status_code=503, content={"error": "warming_up"})
    target = _hill_member_node(m)
    if not target:
        return JSONResponse(status_code=400, content={"error": "member_not_in_graph",
                            "detail": "We can't trace paths to this member yet. Try another member."})
    verified = _load_demo_verified()
    sources = []
    for p in place[:_HILL_MAX_SOURCES]:
        p = (p or "").strip()[:300]
        if not p:
            continue
        node = p if p in _igraph_name_to_idx else _resolve_name(p)
        if not _map_place_ok(node, verified):
            return JSONResponse(status_code=400, content={"error": "pick_from_list",
                                "detail": "Pick each place from the suggestions."})
        if (node, "place") not in sources:
            sources.append((node, "place"))
    who = person.strip()
    if who:
        node = _puzzle_node(who)
        if not node or node.lower() not in verified or not _puzzle_pickable(node) or node == target:
            return JSONResponse(status_code=400, content={"error": "person_not_in_network",
                                "detail": "That person isn't in our public network. Pick a name from the "
                                          "suggestions, or sign up and add your own contacts."})
        sources.append((node, "person"))
    if not sources:
        return JSONResponse(status_code=400, content={"error": "no_start",
                            "detail": "Add a place you've worked or studied, or a person you know."})
    if _demo_rate_limited(request, "path"):
        return JSONResponse(status_code=429, content={"error": "rate_limited"})
    loop = asyncio.get_running_loop()
    routes = await loop.run_in_executor(None, _hill_compute, sources[:_HILL_MAX_SOURCES], target)
    _log_anonymous_event(getattr(request.state, "session_id", ""), "demo_hill",
                         {"to": m["bioguide"], "sources": len(sources), "person": bool(who),
                          "steps": [r["steps"] for r in routes],
                          "try": (request.query_params.get("try") or "")[:2],
                          "ref": (request.query_params.get("ref") or "")[:40]})
    return {"to": {"id": m["bioguide"], "name": m["name"], "title": _hill_title(m), "chamber": m["chamber"],
                   "state": m["state"], "district": m["district"], "url": m["url"], "new": m["new"]},
            "routes": routes}


@app.get("/api/admin/puzzle/preview")
async def puzzle_preview(request: Request, days: int = Query(7, ge=1, le=14)):
    """The coming days' puzzles with their answers, to check by hand (spec)."""
    denied = _require_admin(request)
    if denied:
        return denied
    if not _graph_backend_ready():
        return JSONResponse(status_code=503, content={"error": "warming_up"})
    start = _puzzle.today()
    out = []
    for k in range(days):
        d = start + timedelta(days=k)
        puz = await asyncio.get_event_loop().run_in_executor(None, _puzzle_for, d)
        out.append({"day": d.isoformat(), "weekday": d.strftime("%A"), "target_par": _puzzle.target_par(d),
                    "puzzle": puz and {**_puzzle.public_view(puz), **_puzzle.answer_view(puz)}})
    return out


# --- My links: each user's private/public links (private-service spec, 2026-10-06) ---
# Logic in my_links.py; decisions in ~/.claude/plans/resilient-doodling-graham.md.
# Beta flag PRIVATE_LINKS_BETA: unset/"all" -> every logged-in (Cloudflare
# Access approved) user, "admins" -> admins only. Default "all" since
# 2026-10-20 (the user opened My links, Ask and Explore records to all
# approved users). Everything here needs a logged-in user and, except reading
# the agreement, the accepted agreement.
try:
    import my_links as _ml
except ImportError:
    from webapp import my_links as _ml
try:
    import contrib as _contrib
except ImportError:
    from webapp import contrib as _contrib
try:
    import measure as _measure
except ImportError:
    from webapp import measure as _measure
try:
    import worlds as _worlds
except ImportError:
    from webapp import worlds as _worlds

# A user's own links are strong ties in THEIR searches (they know these people,
# decision 15); everyone else sees public self-reported links at the weak
# SELF_ATTESTED / LINKEDIN weight.
_OWNER_LINK_PROB = 0.90
_ml_migrated = False


def _private_links_enabled(email):
    if not email:
        return False
    mode = (os.environ.get("PRIVATE_LINKS_BETA") or "all").strip().lower()
    return mode == "all" or email in _ADMIN_EMAILS


def _ml_db():
    global _ml_migrated
    p = _test_department_db_path()
    if not _ml_migrated:
        try:
            try:
                from test_department import init_test_department_db as _init_td
            except ImportError:
                from webapp.test_department import init_test_department_db as _init_td
            _init_td(p)   # CREATE TABLE IF NOT EXISTS -- adds my_links / user_agreements to older DBs
            n = _ml.migrate_legacy_user_links(p)
            if n:
                logger.info("my_links: migrated %d legacy self-reported links as private", n)
        except Exception:
            logger.exception("my_links legacy migration failed")
        _ml_migrated = True
    return p


def _is_verified_public(name):
    return bool(name) and name.lower() in _load_demo_verified()


def _ml_guard(request, need_agreement=True):
    """(email, None) if allowed, else (None, error response)."""
    email = _request_user_email(request)
    if not email and _builder_path(request.url.path):
        email = _builder_email(request)      # builders may add and manage their own links
    if not email:
        return None, JSONResponse(status_code=401, content={"success": False, "error": "authentication required"})
    if not _private_links_enabled(email):
        return None, JSONResponse(status_code=404, content={"detail": "Not Found"})
    if need_agreement and not _ml.agreement_accepted(_ml_db(), email):
        return None, JSONResponse(status_code=428, content={"success": False, "error": "agreement_required",
                                                           "agreement_url": "/terms"})
    return email, None


class MyLinkRequest(BaseModel):
    contact: str = Field(..., max_length=300)
    visibility: str = Field("public", max_length=10)   # visible by default since 2026-11-27
    source: Optional[str] = Field(None, max_length=30)


class VisibilityRequest(BaseModel):
    visibility: str = Field(..., max_length=10)


@app.get("/terms", response_class=HTMLResponse)
async def terms_page():
    try:
        return HTMLResponse(Path(__file__).with_name("terms.html").read_text(encoding="utf-8"),
                            headers={"Cache-Control": "no-cache"})
    except Exception:
        logger.exception("terms page failed to load")
        return HTMLResponse("<h1>User agreement unavailable</h1>", status_code=500)


@app.get("/api/my/links")
async def my_links_list(request: Request):
    email, err = _ml_guard(request, need_agreement=False)
    if err:
        return err
    p = _ml_db()
    links = _ml.list_links(p, email)
    # Any matched link can be visible (2026-11-27) unless the other person opted out.
    for l in links:
        l["can_be_public"] = (l.get("contact_type") != "UNMATCHED"
                              and not _ml.opted_out(p, email, l.get("contact") or ""))
    # one-time question for links added while links were private by default
    legacy = 0
    if _ml.flag(p, email, "existing_links_answer") is None:
        legacy = _ml.legacy_private_count(p, email)
    return {"success": True, "links": links, "public_count": _ml.public_count(p, email),
            "max_public": _ml.MAX_PUBLIC_LINKS, "agreement_accepted": _ml.agreement_accepted(p, email),
            "agreement_version": _ml.AGREEMENT_VERSION, "existing_private_to_ask": legacy}


class ExistingLinksAnswer(BaseModel):
    make_visible: bool


@app.post("/api/my/links/existing")
async def my_links_existing(req: ExistingLinksAnswer, request: Request):
    """Answer to "make the links you added earlier visible?" -- asked once."""
    email, err = _ml_guard(request)
    if err:
        return err
    p = _ml_db()
    n = _ml.publish_existing(p, email) if req.make_visible else 0
    _ml.set_flag(p, email, "existing_links_answer", "yes" if req.make_visible else "no")
    if n:
        _invalidate_removed_links()
    return {"success": True, "made_visible": n}


class HideAboutMeRequest(BaseModel):
    a: str = Field(..., max_length=300)
    b: str = Field(..., max_length=300)
    everything: bool = False


@app.post("/api/links/hide-about-me")
async def link_hide_about_me(req: HideAboutMeRequest, request: Request):
    """The other person on a self-reported link opts out: this link, or every
    user-added link about them. Not identity-checked yet -- hiding can only
    protect someone -- so it's honoured at once; who asked is logged."""
    email = _request_user_email(request)
    if not email:
        return JSONResponse(status_code=401, content={"success": False, "error": "authentication required"})
    p = _ml_db()
    n = _ml.hide_about_me(p, _display_name_for_email, req.a, req.b, email, everything=req.everything)
    _invalidate_removed_links()
    conn = db.connect(_test_department_db_path())
    conn.execute("INSERT INTO service_items (item_type, status, priority, subject, body, submitter_email, metadata) "
                 "VALUES ('link_optout', 'resolved', 'low', ?, ?, ?, ?)",
                 (f"Hidden by the other person: {req.a} ↔ {req.b}", "everything" if req.everything else "one link",
                  email, json.dumps({"a": req.a, "b": req.b, "everything": req.everything, "hidden": n})))
    conn.commit()
    conn.close()
    return {"success": True, "hidden": n,
            "message": ("Hidden. It leaves other people's searches now and the shared map overnight."
                        if n else "Nothing to hide: that link isn't a user-added visible link (it may come from public records).")}


@app.post("/api/my/links")
async def my_links_add(req: MyLinkRequest, request: Request):
    email, err = _ml_guard(request)
    if err:
        return err
    contact = _resolve_name(req.contact)
    if not contact:
        return JSONResponse(status_code=400, content={"success": False, "error": "person not found in graph"})
    relation = "LINKEDIN_CONNECTION" if req.source == "linkedin" else "SELF_ATTESTED_CONTACT"
    link, e = _ml.add_link(_ml_db(), email, contact, relation=relation, source=req.source,
                           visibility=req.visibility)
    if e:
        return JSONResponse(status_code=400, content={"success": False, "error": e})
    return {"success": True, "link": link}


@app.patch("/api/my/links/{link_id}")
async def my_links_visibility(link_id: int, req: VisibilityRequest, request: Request):
    email, err = _ml_guard(request)
    if err:
        return err
    link, e = _ml.set_visibility(_ml_db(), email, link_id, req.visibility)
    if e:
        return JSONResponse(status_code=400, content={"success": False, "error": e})
    _invalidate_removed_links()
    return {"success": True, "link": link}


@app.delete("/api/my/links/{link_id}")
async def my_links_delete(link_id: int, request: Request):
    email, err = _ml_guard(request, need_agreement=False)
    if err:
        return err
    if not _ml.delete_link(_ml_db(), email, link_id):
        return JSONResponse(status_code=404, content={"success": False, "error": "link not found"})
    _invalidate_removed_links()
    return {"success": True}


class UnmatchedRequest(BaseModel):
    contact: str = Field(..., min_length=2, max_length=300)
    source: Optional[str] = Field(None, max_length=30)


@app.post("/api/my/links/unmatched")
async def my_links_unmatched(req: UnmatchedRequest, request: Request):
    """'None of these': the contact isn't any of the graph's candidates."""
    email, err = _ml_guard(request)
    if err:
        return err
    link, e = _ml.add_unmatched(_ml_db(), email, req.contact,
                                source="linkedin" if req.source == "linkedin" else "contacts")
    if e:
        return JSONResponse(status_code=400, content={"success": False, "error": e})
    return {"success": True, "link": link}


@app.post("/api/my/links/{link_id}/wrong-person")
async def my_links_wrong_person(link_id: int, request: Request):
    email, err = _ml_guard(request, need_agreement=False)
    if err:
        return err
    link, e = _ml.mark_wrong_person(_ml_db(), email, link_id)
    if e:
        return JSONResponse(status_code=404, content={"success": False, "error": e})
    _invalidate_removed_links()
    return {"success": True, "link": link}


@app.get("/api/my/links/export")
async def my_links_export(request: Request):
    email, err = _ml_guard(request, need_agreement=False)
    if err:
        return err
    from fastapi.responses import Response
    return Response(_ml.export_csv(_ml_db(), email), media_type="text/csv",
                    headers={"Content-Disposition": 'attachment; filename="my_sixdegrees_links.csv"'})


@app.post("/api/agreement/accept")
async def agreement_accept(request: Request):
    email, err = _ml_guard(request, need_agreement=False)
    if err:
        return err
    _ml.accept_agreement(_ml_db(), email)
    return {"success": True, "version": _ml.AGREEMENT_VERSION}


class LinkReportRequest(BaseModel):
    subject: str = Field(..., max_length=300)
    contact: str = Field(..., max_length=300)
    reason: Optional[str] = Field(None, max_length=1000)


@app.post("/api/links/report")
async def link_report(req: LinkReportRequest, request: Request):
    """Anyone logged in can report a public self-reported link they see in a
    path; reports go to the /admin queue (decision 3: review only what's flagged)."""
    email = _request_user_email(request)
    if not email:
        return JSONResponse(status_code=401, content={"success": False, "error": "authentication required"})
    hit = _ml.report_link(_ml_db(), _display_name_for_email, req.subject, req.contact)
    conn = db.connect(_test_department_db_path())
    conn.execute("INSERT INTO service_items (item_type, status, priority, subject, body, submitter_email, metadata) "
                 "VALUES ('link_report', 'new', 'normal', ?, ?, ?, ?)",
                 (f"Reported link: {req.subject} ↔ {req.contact}", req.reason or "", email,
                  json.dumps({"subject": req.subject, "contact": req.contact, "my_link_id": hit})))
    conn.commit()
    conn.close()
    return {"success": True, "message": "Thanks -- the link has been reported for review."}


# Deleted public links stay in the shared graph until the nightly rebuild;
# live path results drop any path using one (decision 10: deletion is
# honoured at once). Cached briefly so each search doesn't hit the database.
_removed_links_cache = {"at": 0.0, "pairs": frozenset()}


def _invalidate_removed_links():
    _removed_links_cache["at"] = 0.0


def _removed_link_pairs():
    if time.time() - _removed_links_cache["at"] > 60:
        pairs = set()
        try:
            for l in _ml.removed_public_links(_test_department_db_path()):
                owner = _display_name_for_email(l["owner_email"])
                if owner:
                    pairs.add(frozenset((owner.lower(), l["contact"].lower())))
        except Exception:
            logger.exception("loading removed public links failed")
        _removed_links_cache.update(at=time.time(), pairs=frozenset(pairs))
    return _removed_links_cache["pairs"]


def _drop_removed_link_paths(res):
    pairs = _removed_link_pairs()
    if not pairs or not isinstance(res, dict) or not res.get("paths"):
        return res
    def uses_removed(p):
        steps = p.get("path", [])
        return any(frozenset(((steps[i].get("node") or "").lower(), (steps[i + 1].get("node") or "").lower())) in pairs
                   for i in range(len(steps) - 1))
    res["paths"] = [p for p in res["paths"] if not uses_removed(p)]
    return res


def _reach_entries(contacts, affiliations=None):
    """{vertex id: entry} for where the user touches the graph: each matched
    contact at owner strength (decision 15), and each "Where have you been?"
    place at its period strength (contrib.entry_points). The strongest entry
    wins when several land on the same node."""
    entries = {}
    for c in contacts:
        if c.get("contact_type") == _ml.UNMATCHED:
            continue   # no graph node -- resolving the bare name would pick a namesake
        node = _resolve_name(c["contact"])
        if node in _igraph_name_to_idx:
            i = _igraph_name_to_idx[node]
            entries[i] = {"node": node, "prob": _OWNER_LINK_PROB, "link": c, "aff": None}
    for e in _contrib.entry_points(affiliations or [], lambda n: n in _igraph_name_to_idx):
        i = _igraph_name_to_idx[e["node"]]
        if i not in entries or entries[i]["prob"] < e["prob"]:
            entries[i] = {"node": e["node"], "prob": e["prob"], "link": None, "aff": e["aff"],
                          "kind": e["kind"]}
    return entries


def _reach_via_contacts(owner_name, contacts, target_name, k=3, affiliations=None):
    """'How do I reach X': the best routes from the user, through one of their
    own links or places, to X. The user isn't a node in the shared graph
    (their private links never enter it), so: one Dijkstra from X to every
    node the user touches, then the k best, each prefixed by the user's own
    step at its strength."""
    _load_igraph()
    if _igraph_graph is None or _igraph_graph.vcount() == 0:
        return {"error": "Graph not loaded"}
    tgt = _resolve_name(target_name)
    if not tgt or tgt not in _igraph_name_to_idx:
        return {"error": f"'{target_name}' not found"}
    by_idx = _reach_entries(contacts, affiliations)
    if not by_idx:
        return {"paths": [], "note": "none of your links or places are in the graph"}
    tgt_idx = _igraph_name_to_idx[tgt]
    weights = _igraph_living_weight if _igraph_living_weight is not None else _igraph_weight
    if tgt_idx in (_igraph_deceased_idx or set()):
        weights = _igraph_weight
    idxs = list(by_idx)
    # One Dijkstra from X gives the best route to every entry point at once
    # (2026-12-10: was a distances() call plus a fresh path search per route,
    # 5-19 s for "You are N steps from ..." with five famous targets).
    epaths = _igraph_graph.get_shortest_paths(tgt_idx, to=idxs, weights=weights, output="epath")
    routes = {}
    for i, ep in zip(idxs, epaths):
        if not ep and i != tgt_idx:
            continue                       # unreachable
        d = sum(float(weights[e]) for e in ep)
        if math.isinf(d):
            continue
        routes[i] = (d, ep)
    # rank by the whole route, the user's own first step included
    ranked = sorted((d - math.log(by_idx[i]["prob"]), i) for i, (d, _ep) in routes.items())
    deceased = _load_deceased()
    paths = []
    seen_aff = set()
    for _score, i in ranked:
        if len(paths) >= k:
            break
        ent = by_idx[i]
        node = ent["node"]
        aff = ent["aff"]
        if aff is not None:
            if aff["id"] in seen_aff:
                continue   # one route per place, not one per period of it
            seen_aff.add(aff["id"])
        if i == tgt_idx:
            sub = {"paths": [{"path": [{"node": node, "label": _get_label(node), "relation": None, "prob": None,
                                        "cats": None, "deceased": None, "sci": _get_node_sci(node)}]}]}
        else:
            ep = routes[i][1]
            vpath = [tgt_idx]                  # walk X -> entry, then turn it round
            for e in ep:
                s, t = _igraph_graph.es[e].tuple
                vpath.append(t if s == vpath[-1] else s)
            sub = {"paths": [_igraph_path_obj(vpath[::-1], ep[::-1], deceased)]}
        first = {"node": owner_name, "label": owner_name, "relation": "MY_LINK", "prob": ent["prob"],
                 "cats": ["MY_LINK"], "deceased": None, "sci": None, "you": True, "private": True}
        if aff is not None:
            first["relation"] = "MY_AFFILIATION"
            first["affiliation"] = {"org": aff["org"], "years": _contrib.years_text(aff),
                                    "same_years": ent.get("kind") == "period" or ent["prob"] >= _contrib.AFF_STRONG}
        else:
            first["private"] = ent["link"].get("visibility") != "public"
        steps = [first] + sub["paths"][0]["path"]
        probs = [s["prob"] for s in steps[:-1] if s.get("prob") is not None]
        pp, lc, fc = _path_probability(probs)
        paths.append({"length": len(steps) - 1, "probability": round(pp, 6), "prob_label": _one_in(pp),
                      "band": _viability_band(pp), "via_contact": node,
                      "via_affiliation": aff["org"] if aff is not None else None, "path": steps})
    return {"paths": paths, "contacts_considered": len(by_idx)}


@app.get("/api/my/reach")
async def my_reach(request: Request, target: str = Query(..., max_length=300)):
    email, err = _ml_guard(request)
    if err:
        return err
    contacts = _ml.list_links(_ml_db(), email)
    affs = _contrib.list_affiliations(_ml_db(), email) if _contrib_enabled(email) else []
    owner = _display_name_for_email(email) or email
    loop = asyncio.get_event_loop()
    res = await loop.run_in_executor(None, _reach_via_contacts, owner, contacts, target, 3, affs)
    res = _drop_removed_link_paths(res)
    if not res.get("error"):
        n_links = sum(1 for c in contacts if c.get("contact_type") != _ml.UNMATCHED)
        _measure_log("my_reach", _measure.reach_event(email, res, n_links))
    return res


# --- "Which worlds do your links reach?" (2026-11-30): see worlds.py and
# build_worlds_data.py. Descriptive only -- no ranking against public figures
# (that flattered every user; see build_worlds_data.py). Loaded on first use in
# the web process only, never in the path workers (forked before this runs),
# and held as one numpy array -- no per-node Python objects (project_demo_oom_fix).
_WORLDS_PATH = DATA_DIR / "worlds_data.json.gz"
_worlds_data = None
_worlds_mtime = None
_worlds_lock = threading.Lock()


def _load_worlds_data():
    """The worlds data, or None if missing or built from a different graph."""
    global _worlds_data, _worlds_mtime
    try:
        mtime = _WORLDS_PATH.stat().st_mtime
    except OSError:
        return None
    with _worlds_lock:
        if _worlds_data is None or mtime != _worlds_mtime:
            try:
                d = _worlds.WorldsData.load(_WORLDS_PATH)
            except Exception:
                logger.exception("worlds data failed to load")
                return None
            _worlds_data, _worlds_mtime = d, mtime
    _load_igraph()
    if not _igraph_nodes or not _worlds_data.matches(_igraph_nodes):
        logger.warning("worlds data is from a different graph build; 'Which worlds' unavailable")
        return None
    return _worlds_data


def _worlds_for(contacts, affs):
    data = _load_worlds_data()
    if data is None:
        return {"error": "Not available right now; please try again after tonight's update."}
    entries = {}
    for i, e in _reach_entries(contacts, affs).items():
        aff = e.get("aff")
        entries[i] = ("your time at " + aff["org"]) if aff else _get_label(e["node"])
    return _worlds.summarize(data, entries)


@app.get("/api/my/worlds")
async def my_worlds(request: Request):
    email, err = _ml_guard(request)
    if err:
        return err
    contacts = _ml.list_links(_ml_db(), email)
    affs = _contrib.list_affiliations(_ml_db(), email) if _contrib_enabled(email) else []
    loop = asyncio.get_event_loop()
    return await loop.run_in_executor(None, _worlds_for, contacts, affs)


# --- Getting users to help build the graph, Phase 1 (contrib.py, 2026-11-27) ---
# "Where have you been?", "You are N steps from ...", "Who from your world is
# in here". Beta flag CONTRIB_BETA: unset/"beta" -> admins + beta testers,
# "all" -> everyone with My links.
def _contrib_enabled(email):
    if not email or not _private_links_enabled(email):
        return False
    mode = (os.environ.get("CONTRIB_BETA") or "beta").strip().lower()
    return mode == "all" or email in _ADMIN_EMAILS or email in _BETA_EMAILS


def _contrib_guard(request, need_agreement=True):
    email, err = _ml_guard(request, need_agreement=need_agreement)
    if err:
        return None, err
    if not _contrib_enabled(email):
        return None, JSONResponse(status_code=404, content={"detail": "Not Found"})
    return email, None


class AffiliationRequest(BaseModel):
    org: str = Field(..., max_length=300)
    start_year: Optional[int] = None
    end_year: Optional[int] = None


def _aff_out(a):
    return {"id": a["id"], "org": a["org"], "label": _get_label(a["org"]),
            "start_year": a["start_year"], "end_year": a["end_year"], "years": _contrib.years_text(a)}


@app.get("/api/my/affiliations")
async def my_affiliations(request: Request):
    email, err = _contrib_guard(request, need_agreement=False)
    if err:
        return err
    return {"affiliations": [_aff_out(a) for a in _contrib.list_affiliations(_ml_db(), email)]}


@app.post("/api/my/affiliations")
async def my_affiliation_add(req: AffiliationRequest, request: Request):
    email, err = _contrib_guard(request)
    if err:
        return err
    _load_igraph()
    node = req.org.strip()
    if node not in (_igraph_name_to_idx or {}):
        node = _resolve_name(node)
    if not node or node not in (_igraph_name_to_idx or {}):
        return JSONResponse(status_code=400, content={"success": False,
                                                      "error": "Pick the organization or school from the list."})
    # Only refuse known people: the word heuristic (_looks_like_person) calls
    # "General Motors" a person, so it can't gate this (live check 2026-11-27).
    if _is_verified_public(node):
        return JSONResponse(status_code=400, content={"success": False,
                                                      "error": "That's a person -- add people under Your links."})
    row, e = _contrib.add_affiliation(_ml_db(), email, node, req.start_year, req.end_year)
    if e:
        return JSONResponse(status_code=400, content={"success": False, "error": e})
    _contrib_cache.pop(email, None)
    _contrib_prewarm(email)
    return {"success": True, "affiliation": _aff_out(row)}


@app.delete("/api/my/affiliations/{aff_id}")
async def my_affiliation_delete(aff_id: int, request: Request):
    email, err = _contrib_guard(request, need_agreement=False)
    if err:
        return err
    ok = _contrib.delete_affiliation(_ml_db(), email, aff_id)
    _contrib_cache.pop(email, None)
    _contrib_prewarm(email)
    return {"success": ok}


def _contrib_prewarm(email):
    """Start the 'N steps from' summary now (5-10 s of graph searches), so it
    is usually cached by the time the page asks for it."""
    def run():
        try:
            _contrib_summary(email)
        except Exception:
            logger.exception("contrib prewarm failed")
    threading.Thread(target=run, daemon=True).start()


_contrib_cache = {}          # email -> (key, time, summary)
# The key holds the user's links and places, and the graph only changes with a
# deploy (new process, empty cache), so a day is safe.
_CONTRIB_CACHE_SECS = 24 * 3600
_contrib_locks = {}
_famous_nodes = None


def _famous():
    global _famous_nodes
    if _famous_nodes is None:
        out = []
        for name in _contrib.FAMOUS:
            node = name if name in _igraph_name_to_idx else _resolve_name(name)
            if node and node in _igraph_name_to_idx:
                out.append(node)
        _famous_nodes = out
    return _famous_nodes


def _degrees_raw(owner, contacts, affs, targets):
    """Path-worker half of _degrees_compute: one route per target (picklable in
    and out, so it runs in the process pool, off the web process's GIL)."""
    return [_reach_via_contacts(owner, contacts, t, 1, affs) for t in targets]


def _degrees_compute(owner, contacts, affs, n=5):
    """[(famous node, raw route result)] -- the slow part, cached by the caller."""
    _load_igraph()
    targets = _famous()[:n]
    raw = None
    if _path_process_pool is not None:
        try:
            raw = _path_process_pool.submit(_degrees_raw, owner, contacts, affs, targets).result(timeout=90)
        except Exception:
            logger.exception("degrees: path pool failed -- computing inline")
    if raw is None:
        raw = _degrees_raw(owner, contacts, affs, targets)
    return list(zip(targets, raw))


def _degrees_view(computed):
    """'You are N steps from ...': the best route to each famous person, weak
    ones included -- the distance is the point; band says if it's usable.
    Removed links are dropped here, on every read, not once before caching."""
    out = []
    for fam, r in computed:
        r = _drop_removed_link_paths(dict(r))
        if r.get("paths"):
            p = r["paths"][0]
            out.append({"target": fam, "label": _get_label(fam), "steps": p["length"], "band": p["band"],
                        "prob_label": p["prob_label"], "path": p["path"]})
        else:
            out.append({"target": fam, "label": _get_label(fam), "steps": None})
    return out


def _world_for(affs, per=12):
    """'Who from your world is in here': for each place, the graph people
    there in the user's years (its period nodes), else everyone listed there."""
    _load_igraph()
    has = lambda name: name in _igraph_name_to_idx
    out = []
    for a in affs:
        org = a["org"]
        row = {"id": a["id"], "org": org, "label": _get_label(org) if has(org) else org,
               "years": _contrib.years_text(a), "same_years": False, "count": 0, "people": []}
        if not has(org):
            out.append(row)
            continue
        periods = _contrib.period_nodes(org, has)
        span = _contrib.user_span(a)
        hubs = []
        if periods and span:
            hubs = [periods[s] for s in _contrib.era_buckets(*span) if s in periods]
        row["same_years"] = bool(hubs)
        if not hubs:
            hubs = [org]
        people = set()
        for h in hubs:
            for j in _igraph_graph.neighbors(_igraph_name_to_idx[h]):
                nm = _igraph_nodes[j]
                if _looks_like_person(nm) and not _label_is_org(nm):
                    people.add(nm)
        ranked = sorted(people, key=lambda nm: -(_get_node_sci(nm) or 0))
        row["count"] = len(people)
        row["people"] = [{"name": nm, "label": _get_label(nm), "sci": _get_node_sci(nm)} for nm in ranked[:per]]
        out.append(row)
    return out


def _contrib_summary(email):
    contacts = _ml.list_links(_ml_db(), email)
    affs = _contrib.list_affiliations(_ml_db(), email)
    key = (tuple(sorted((c["id"], c.get("visibility") or "") for c in contacts)), tuple(a["id"] for a in affs))
    fresh = False
    with _contrib_locks.setdefault(email, threading.Lock()):   # prewarm and page: compute once
        hit = _contrib_cache.get(email)
        if hit and hit[0] == key and time.time() - hit[1] < _CONTRIB_CACHE_SECS:
            computed, world = hit[2]
        else:
            owner = _display_name_for_email(email) or email
            computed, world = _degrees_compute(owner, contacts, affs), _world_for(affs)
            _contrib_cache[email] = (key, time.time(), (computed, world))
            fresh = True
    res = {"degrees": _degrees_view(computed), "world": world,
           "n_links": sum(1 for c in contacts if c.get("contact_type") != _ml.UNMATCHED), "n_places": len(affs)}
    if fresh:     # once per change of links/places, not per page view
        _measure_log("contrib_start", _measure.start_event(email, res, affs))
    return res


@app.get("/api/admin/timings")
async def admin_timings(request: Request, days: int = Query(1, ge=1, le=30)):
    """How long requests take, per route, over the last `days` days
    (request_logs, written for every request by log_requests)."""
    err = _require_admin(request)
    if err:
        return err

    def load():
        since = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
        conn = db.connect(str(DATA_DIR / "ops_metrics.db"))
        try:
            c = conn.cursor()
            c.execute("SELECT route, latency_ms, status_code FROM request_logs WHERE timestamp >= ?", (since,))
            return [dict(r) for r in c.fetchall()]
        finally:
            conn.close()
    rows = await asyncio.get_event_loop().run_in_executor(None, load)
    return {"days": days, "requests": len(rows), "routes": _timings_summary(rows)}


def _timings_summary(rows, min_count=3):
    """Per-route p50 / p90 / max latency (ms), slow and 503 counts; slowest p90 first."""
    by = collections.defaultdict(list)
    errs = collections.Counter()
    for r in rows:
        route = _timing_route(r.get("route") or "")
        if route.startswith(("/static", "/demo/img", "/.well-known")):
            continue
        by[route].append(float(r.get("latency_ms") or 0))
        if r.get("status_code") == 503:
            errs[route] += 1
    out = []
    for route, xs in by.items():
        if len(xs) < min_count:
            continue
        xs.sort()
        pick = lambda q: round(xs[min(len(xs) - 1, int(q * len(xs)))])
        out.append({"route": route, "n": len(xs), "p50_ms": pick(0.5), "p90_ms": pick(0.9), "max_ms": round(xs[-1]),
                    "over_3s": sum(1 for x in xs if x > 3000), "status_503": errs[route]})
    out.sort(key=lambda d: -d["p90_ms"])
    return out


@app.get("/api/admin/measure")
async def admin_measure(request: Request, days: int = Query(7, ge=1, le=90)):
    """Do users get a payoff? Share with no / weak / strong paths, plus demo
    and puzzle use, over the last `days` days (measure.py)."""
    err = _require_admin(request)
    if err:
        return err

    def load():
        since = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
        conn = db.connect(str(DATA_DIR / "ops_metrics.db"))
        try:
            c = conn.cursor()
            c.execute("SELECT event_type, metadata, timestamp FROM anonymous_events "
                      "WHERE event_type IN ('contrib_start', 'my_reach', 'demo_path', 'puzzle_view', 'puzzle_done') "
                      "AND timestamp >= ? ORDER BY id", (since,))
            return [dict(r) for r in c.fetchall()]
        finally:
            conn.close()
    rows = await asyncio.get_event_loop().run_in_executor(None, load)
    return {"days": days, "events": len(rows), **_measure.summarize(rows)}


def _measure_log(event_type, meta):
    """Outcome event (measure.py: hashed user tag, no names) to
    anonymous_events, plus one log line the run logs keep."""
    _log_anonymous_event("", event_type, meta)
    logger.warning("MEASURE %s %s", event_type, json.dumps(meta, sort_keys=True))


@app.get("/api/my/start")
async def my_start(request: Request):
    """Phase 1 payoff: N steps from famous people + who from your world is here."""
    email, err = _contrib_guard(request)
    if err:
        return err
    loop = asyncio.get_event_loop()
    return await loop.run_in_executor(None, _contrib_summary, email)


# --- Team workspaces (hooconnex Teams Phase 1, 2026-11-13) ----------------------
# A private overlay per organization: members upload contact files, which are
# matched to graph people and used only in that workspace's "How do I reach".
# Logic and the isolation rule are in workspaces.py; plan in
# ~/.claude/plans/peppy-imagining-lynx.md. Beta flag WORKSPACES_BETA:
# unset/"admins" -> site admins only (default), "all" -> any logged-in user
# who is a member of a workspace. Workspaces are created by site admins.
try:
    import workspaces as _ws
except ImportError:
    from webapp import workspaces as _ws


def _workspaces_enabled(email):
    if not email:
        return False
    mode = (os.environ.get("WORKSPACES_BETA") or "admins").strip().lower()
    return mode == "all" or email in _ADMIN_EMAILS or email in _BETA_EMAILS


def _ws_guard(request, need_agreement=True):
    """(email, None) if the feature is open to this user, else (None, error)."""
    email = _request_user_email(request)
    if not email:
        return None, JSONResponse(status_code=401, content={"success": False, "error": "authentication required"})
    if not _workspaces_enabled(email):
        return None, JSONResponse(status_code=404, content={"detail": "Not Found"})
    if need_agreement and not _ml.agreement_accepted(_ml_db(), email):
        return None, JSONResponse(status_code=428, content={"success": False, "error": "agreement_required",
                                                           "agreement_url": "/terms"})
    return email.lower(), None


def _ws_error(e):
    return JSONResponse(status_code=e.status, content={"success": False, "error": str(e)}
                        if e.status != 404 else {"detail": "Not Found"})


class WorkspaceCreate(BaseModel):
    name: str = Field(..., max_length=120)
    admin_email: str = Field(..., max_length=200)
    seat_limit: int = Field(_ws.DEFAULT_SEAT_LIMIT, ge=1, le=500)


class WorkspaceMemberAdd(BaseModel):
    email: str = Field(..., max_length=200)
    role: str = Field("member", max_length=10)


class WorkspaceResolve(BaseModel):
    node: Optional[str] = Field(None, max_length=300)


class WorkspaceContact(BaseModel):
    name: str = Field(..., max_length=200)
    company: Optional[str] = Field(None, max_length=200)
    title: Optional[str] = Field(None, max_length=200)
    node: str = Field(..., max_length=300)


class WorkspaceContactsUpload(BaseModel):
    filename: str = Field(..., max_length=200)
    contacts: List[WorkspaceContact] = Field(..., max_length=_ws.MAX_CONTACT_ROWS)


def _ws_allow_through_access(email):
    """Best effort: let a new member through Cloudflare Access on hooconnex.com."""
    if not _CF_ACCESS_POLICY_ID_HOOCONNEX:
        return False, "CF_ACCESS_POLICY_ID_HOOCONNEX not configured"
    try:
        return _cf_access_allow_email(email, _CF_ACCESS_POLICY_ID_HOOCONNEX)
    except Exception as e:
        logger.exception("workspace: Cloudflare Access allow failed")
        return False, str(e)


@app.get("/workspace", response_class=HTMLResponse)
async def workspace_page(request: Request):
    email, err = _ws_guard(request, need_agreement=False)
    if err:
        return err
    return HTMLResponse(Path(__file__).with_name("workspace.html").read_text(encoding="utf-8"),
                        headers={"Cache-Control": "no-cache"})


@app.get("/api/ws")
async def ws_list(request: Request):
    email, err = _ws_guard(request, need_agreement=False)
    if err:
        return err
    return {"workspaces": _ws.my_workspaces(_ml_db(), email), "site_admin": email in _ADMIN_EMAILS,
            "agreement_accepted": _ml.agreement_accepted(_ml_db(), email)}


@app.post("/api/ws")
async def ws_create(req: WorkspaceCreate, request: Request):
    email, err = _ws_guard(request)
    if err:
        return err
    if email not in _ADMIN_EMAILS:
        return JSONResponse(status_code=403, content={"success": False, "error": "only site admins create workspaces"})
    try:
        ws_id = _ws.create_workspace(_ml_db(), req.name, req.admin_email, email, req.seat_limit)
    except _ws.WorkspaceError as e:
        return _ws_error(e)
    ok, msg = await asyncio.get_event_loop().run_in_executor(None, _ws_allow_through_access, req.admin_email.lower())
    return {"success": True, "id": ws_id, "access": {"ok": ok, "message": msg}}


@app.get("/api/ws/{ws_id}")
async def ws_get(ws_id: int, request: Request):
    email, err = _ws_guard(request)
    if err:
        return err
    try:
        return _ws.get_workspace(_ml_db(), ws_id, email)
    except _ws.WorkspaceError as e:
        return _ws_error(e)


@app.delete("/api/ws/{ws_id}")
async def ws_delete(ws_id: int, request: Request):
    email, err = _ws_guard(request)
    if err:
        return err
    try:
        _ws.delete_workspace(_ml_db(), ws_id, email)
    except _ws.WorkspaceError as e:
        return _ws_error(e)
    return {"success": True}


@app.get("/api/ws/{ws_id}/members")
async def ws_members(ws_id: int, request: Request):
    email, err = _ws_guard(request)
    if err:
        return err
    try:
        return {"members": _ws.list_members(_ml_db(), ws_id, email)}
    except _ws.WorkspaceError as e:
        return _ws_error(e)


@app.post("/api/ws/{ws_id}/members")
async def ws_add_member(ws_id: int, req: WorkspaceMemberAdd, request: Request):
    email, err = _ws_guard(request)
    if err:
        return err
    try:
        new = _ws.add_member(_ml_db(), ws_id, email, req.email, req.role)
    except _ws.WorkspaceError as e:
        return _ws_error(e)
    ok, msg = await asyncio.get_event_loop().run_in_executor(None, _ws_allow_through_access, new)
    return {"success": True, "email": new, "access": {"ok": ok, "message": msg}}


@app.delete("/api/ws/{ws_id}/members/{member_email}")
async def ws_remove_member(ws_id: int, member_email: str, request: Request):
    email, err = _ws_guard(request)
    if err:
        return err
    try:
        _ws.remove_member(_ml_db(), ws_id, email, member_email)
    except _ws.WorkspaceError as e:
        return _ws_error(e)
    return {"success": True}


@app.post("/api/ws/{ws_id}/contacts")
async def ws_upload_contacts(ws_id: int, req: WorkspaceContactsUpload, request: Request):
    """The member's browser reads the file and matches it privately
    (contact_psi.js); only the people the member confirmed arrive here, each
    with the network node they chose. The file itself never reaches us."""
    email, err = _ws_guard(request)
    if err:
        return err
    nodes = _load_node_lookup()
    contacts, rejected = [], 0
    for c in req.contacts:
        if nodes.get(c.node.lower()) != c.node:
            rejected += 1
            continue
        contacts.append({"name": c.name.strip(), "company": (c.company or "").strip(),
                         "title": (c.title or "").strip(), "node": c.node})
    try:
        _ws.get_workspace(_ml_db(), ws_id, email)          # membership first
        if not contacts:
            return JSONResponse(status_code=400, content={"success": False, "error": "no confirmed contacts to save"})
        res = await asyncio.get_event_loop().run_in_executor(
            None, _ws.import_contacts, _ml_db(), ws_id, email, req.filename.strip() or "contacts",
            contacts, lambda c: (_ws.MATCHED, c["node"], []))
    except _ws.WorkspaceError as e:
        return _ws_error(e)
    return {"success": True, **res, "rejected": rejected}


@app.get("/api/ws/{ws_id}/contacts")
async def ws_contacts(ws_id: int, request: Request, status: Optional[str] = Query(None, max_length=12),
                      q: Optional[str] = Query(None, max_length=100), offset: int = Query(0, ge=0)):
    email, err = _ws_guard(request)
    if err:
        return err
    try:
        return {"contacts": _ws.list_contacts(_ml_db(), ws_id, email, status, q, 500, offset)}
    except _ws.WorkspaceError as e:
        return _ws_error(e)


@app.post("/api/ws/{ws_id}/contacts/{entity_id}/resolve")
async def ws_resolve_contact(ws_id: int, entity_id: int, req: WorkspaceResolve, request: Request):
    email, err = _ws_guard(request)
    if err:
        return err
    try:
        _ws.resolve_contact(_ml_db(), ws_id, email, entity_id, req.node,
                            lambda n: _load_node_lookup().get(n.lower()) == n)
    except _ws.WorkspaceError as e:
        return _ws_error(e)
    return {"success": True}


@app.delete("/api/ws/{ws_id}/contacts/{entity_id}")
async def ws_delete_contact(ws_id: int, entity_id: int, request: Request):
    email, err = _ws_guard(request)
    if err:
        return err
    try:
        _ws.delete_contact(_ml_db(), ws_id, email, entity_id)
    except _ws.WorkspaceError as e:
        return _ws_error(e)
    return {"success": True}


@app.get("/api/ws/{ws_id}/sources")
async def ws_sources(ws_id: int, request: Request):
    email, err = _ws_guard(request)
    if err:
        return err
    try:
        return {"sources": _ws.list_sources(_ml_db(), ws_id, email)}
    except _ws.WorkspaceError as e:
        return _ws_error(e)


@app.delete("/api/ws/{ws_id}/sources/{source_id}")
async def ws_delete_source(ws_id: int, source_id: int, request: Request):
    email, err = _ws_guard(request)
    if err:
        return err
    try:
        n = _ws.delete_source(_ml_db(), ws_id, email, source_id)
    except _ws.WorkspaceError as e:
        return _ws_error(e)
    return {"success": True, "contacts_removed": n}


@app.get("/api/ws/{ws_id}/export")
async def ws_export(ws_id: int, request: Request):
    email, err = _ws_guard(request)
    if err:
        return err
    try:
        text = _ws.export_csv(_ml_db(), ws_id, email)
    except _ws.WorkspaceError as e:
        return _ws_error(e)
    return PlainTextResponse(text, media_type="text/csv",
                             headers={"Content-Disposition": f'attachment; filename="workspace-{ws_id}-contacts.csv"'})


@app.get("/api/ws/{ws_id}/audit")
async def ws_audit(ws_id: int, request: Request):
    email, err = _ws_guard(request)
    if err:
        return err
    try:
        return {"events": _ws.audit_log(_ml_db(), ws_id, email)}
    except _ws.WorkspaceError as e:
        return _ws_error(e)


@app.get("/api/ws/{ws_id}/reach")
async def ws_reach(ws_id: int, request: Request, target: str = Query(..., max_length=300)):
    """'How do I reach X' through the whole team's matched contacts; the first
    step names the colleague who knows that contact."""
    email, err = _ws_guard(request)
    if err:
        return err
    try:
        info = _ws.get_workspace(_ml_db(), ws_id, email)
        pairs = _ws.matched_contacts(_ml_db(), ws_id, email)
    except _ws.WorkspaceError as e:
        return _ws_error(e)
    known_by = {}
    for node, who in pairs:
        known_by.setdefault(node, set()).add(who)
    contacts = [{"contact": n, "contact_type": "PERSON", "visibility": "private"} for n in known_by]
    loop = asyncio.get_event_loop()
    res = await loop.run_in_executor(None, _reach_via_contacts, info["name"], contacts, target, 5)
    for p in res.get("paths", []):
        who = sorted(known_by.get(p.get("via_contact"), []))
        names = [(_display_name_for_email(w) or w) for w in who]
        if names and p.get("path"):
            first = p["path"][0]
            first["node"] = first["label"] = names[0] + (f" (+{len(names) - 1} more)" if len(names) > 1 else "")
            first["team_members"] = names
            first["relation"] = "TEAM_CONTACT"
            first["cats"] = ["TEAM_CONTACT"]
    res["contacts_considered"] = len(known_by)
    return _drop_removed_link_paths(res)


# --- Contact lookup through the subscriber's own provider key (2026-11-15) -------
# Logic, rules and the never-store guarantee are in contact_lookup.py. Beta flag
# CONTACT_LOOKUP_BETA: unset/"admins" -> site admins only (default), "all" ->
# every logged-in user. Personal-detail lookups are refused for protected
# roles (_lookup_protected) and for people who blocked them.
try:
    import contact_lookup as _cl
except ImportError:
    from webapp import contact_lookup as _cl

# Organizations whose people many laws shield from home-address disclosure:
# courts (judges, and conservatively court staff), law enforcement,
# prosecutors and election administrators. Deliberately broad -- a false
# "protected" only hides the personal-lookup button.
_PROTECTED_ORG_RE = re.compile(
    r"\b(courts?|judiciary|judicial|tribunal|police|sheriff'?s?|marshals?|constabulary|state patrol|highway patrol|"
    r"state troopers?|nypd|lapd|fbi|federal bureau of investigation|drug enforcement|bureau of alcohol|"
    r"secret service|homeland security|immigration and customs|border patrol|corrections|correctional|"
    r"district attorney|prosecutors?|prosecuting attorney|attorney'?s office|state'?s attorney|"
    r"board of elections?|elections? (?:board|commission|office|division|department)|registrar of voters|"
    r"supervisor of elections|county clerk)\b", re.I)
# Only a job-type link to such a body counts: a LittleSis "professional" or
# "other" tie to the FBI (Peter Thiel, as an informant) is not a role there.
_PROTECTED_ROLE_CATS = {"PUBLIC_OFFICE", "EMPLOYMENT", "CO_EXECUTIVE", "STAFF_AIDE", "FELLOW_OFFICEHOLDER"}
# Side seats rather than someone's job: schools, charities, clubs, and
# government or advisory bodies. ("Fund" is not here: Founders Fund is a firm.)
_NOT_EMPLOYER_RE = re.compile(r"\b(universit|college|school|institut|academy|foundation|chamber of commerce|"
                              r"council|association|society|club|museum|trust\b|fellowship|"
                              r"department|bureau|agency|commission|committee|board\b|caucus|transition|"
                              r"administration|government|ted\b|partnership for|roundtable|forum\b|fund for|"
                              r"philanthrop|campaign\b)", re.I)
_EMPLOYER_CAT_RANK = {"CO_EXECUTIVE": 0, "SEC_INSIDER": 1, "EMPLOYMENT": 2, "CO_DIRECTOR": 3, "FOUNDER": 4}
# LittleSis files memberships (Bilderberg), informant ties (the FBI) and
# donor seats as "positions"; one that also carries these is a weak job signal
_SOFT_EMPLOYER_CATS = {"MEMBERSHIP", "OTHER", "DONATION", "SCHOOL_AFFILIATION", "ORG_AFFILIATION", "ADVISORY", "FINANCIAL"}
_ORG_NOISE_RE = re.compile(r"\b(the|inc|llc|l\s?l\s?c|corp|corporation|co|company|ltd|lp|l\s?p|plc|holdings?|"
                           r"management|[ivx]+|\d+)\b")
# first words too common to identify an employer on their own
_GENERIC_ORG_WORDS = {"american", "national", "united", "first", "global", "international", "general",
                      "federal", "state", "world", "pacific", "atlantic", "northern", "southern", "eastern",
                      "western", "central", "capital", "partners", "group", "friends", "royal", "china", "japan",
                      "british", "canadian", "texas", "california", "florida", "washington", "virginia", "union",
                      "metropolitan", "citizens", "peoples", "community", "founders", "advanced", "applied",
                      "digital", "standard", "allied", "continental", "liberty", "pioneer", "summit", "alliance",
                      "president", "presidents", "center", "institute", "foundation", "council", "health"}


def _org_family(label):
    """'Founders Fund VII, LP' and 'Founders Fund' -> 'founders fund';
    'BlackRock Advisors, LLC' and 'BlackRock, Inc.' -> 'blackrock'."""
    words = _ORG_NOISE_RE.sub(" ", re.sub(r"[^a-z0-9 ]+", " ", (label or "").lower())).split()
    if words and len(words[0]) >= 5 and words[0] not in _GENERIC_ORG_WORDS:
        return words[0]
    return " ".join(words[:2])


def _rank_employers(label, neighbors):
    """Suggested employers for a person, best first: the employer in their
    label, then companies they run or work for (a firm with many linked fund
    vehicles in Form D filings counts for more), then side seats."""
    employers = []
    m = re.search(r"\(([^)]*)\)\s*$", label or "")
    if m:
        employers.append(m.group(1))
    families = {}
    for olabel, cats, *rest in neighbors:
        r = min((_EMPLOYER_CAT_RANK[c] for c in cats if c in _EMPLOYER_CAT_RANK), default=None)
        if r is None or _looks_like_person(olabel) or ("EDUCATION" in cats and r > 1):
            continue   # schools someone attended aren't employers
        side = bool(_NOT_EMPLOYER_RE.search(olabel))
        soft = bool(set(cats) & _SOFT_EMPLOYER_CATS)
        # colleagues: how many of this person's links also link to the org
        shared = rest[1] if len(rest) > 1 else 0
        key = (soft, side, -shared, r, -(rest[0] if rest else 0), len(olabel))
        fam = families.setdefault(_org_family(olabel) or olabel.lower(),
                                  {"n": 0, "shared": 0, "best": None, "labels": []})
        fam["n"] += 1
        fam["shared"] += shared
        fam["labels"].append((side, soft, len(olabel), olabel))
        if fam["best"] is None or key < fam["best"][0]:
            fam["best"] = (key, olabel)
    ranked = sorted(families.items(), key=lambda kv: (kv[1]["best"][0][:2], -int(math.log2(kv[1]["shared"] + 1)),
                                                      kv[1]["best"][0][3], -min(kv[1]["n"], 5), kv[1]["best"][0][4:]))
    seen = {_org_family(e) for e in employers}
    for fam_key, f in ranked:
        if fam_key not in seen:
            seen.add(fam_key)
            employers.append(min(f["labels"])[3])   # the plainest name: 'BlackRock, Inc.'
    return employers


_PROTECTED_LABEL_RE = re.compile(r"\b(judge|justice|magistrate|sheriff|police|prosecutor|district attorney)\b", re.I)


def _lookup_enabled(email):
    if not email:
        return False
    mode = (os.environ.get("CONTACT_LOOKUP_BETA") or "admins").strip().lower()
    return mode == "all" or email in _ADMIN_EMAILS or email in _BETA_EMAILS


def _cl_guard(request, need_agreement=True):
    email = _request_user_email(request)
    if not email:
        return None, JSONResponse(status_code=401, content={"success": False, "error": "authentication required"})
    if not _lookup_enabled(email):
        return None, JSONResponse(status_code=404, content={"detail": "Not Found"})
    if need_agreement and not _ml.agreement_accepted(_ml_db(), email):
        return None, JSONResponse(status_code=428, content={"success": False, "error": "agreement_required",
                                                           "agreement_url": "/terms"})
    return email.lower(), None


def _cl_error(e):
    if e.status == 404:
        return JSONResponse(status_code=404, content={"detail": "Not Found"})
    return JSONResponse(status_code=e.status, content={"success": False, "error": str(e), "code": e.code})


def _lookup_neighbors(node):
    """[(neighbour label, [categories])] for one node (igraph backend)."""
    if _PATHFINDER_BACKEND != "igraph":
        return []
    _load_igraph()
    if _igraph_graph is None:
        return []
    idx = _igraph_name_to_idx.get(node)
    if idx is None:
        return []
    out = []
    mine = set(_igraph_graph.neighbors(idx))
    for eid in _igraph_graph.incident(idx):
        e = _igraph_graph.es[eid]
        other = e.target if e.source == idx else e.source
        if other == idx:
            continue
        mask = int(_igraph_cats_mask[eid])
        cats = [_igraph_cats_vocab[b] for b in range(len(_igraph_cats_vocab)) if mask & (1 << b)]
        # for possible employers: how many of this person's links also link there (colleagues)
        shared = (len(mine.intersection(_igraph_graph.neighbors(other)))
                  if any(c in _EMPLOYER_CAT_RANK for c in cats) else 0)
        out.append((_get_label(_igraph_nodes[other]), cats, float(_igraph_prob[eid]), shared))
    return out


def _lookup_protected(node, neighbors=None):
    """Why `node` is a protected person (judge, law enforcement, prosecutor,
    election official), or None."""
    m = re.search(r"\(([^)]*)\)\s*$", node or "")
    if m and (_PROTECTED_ORG_RE.search(m.group(1)) or _PROTECTED_LABEL_RE.search(m.group(1))):
        return f"listed with {m.group(1)}"
    for label, cats, *_ in (neighbors if neighbors is not None else _lookup_neighbors(node)):
        if "FELLOW_OFFICEHOLDER" in cats:
            return "serves or served as a judge or in a similar office"
        if set(cats) & _PROTECTED_ROLE_CATS and _PROTECTED_ORG_RE.search(label or ""):
            return f"connected to {label} (courts, law enforcement, prosecutors and election offices are protected)"
    return None


def _lookup_person(name):
    """(node, label) for a graph person, or (None, None)."""
    node = _resolve_name((name or "").strip()) if name else None
    if not node:
        return None, None
    label = _get_label(node)
    if _ORG_WORDS.search(_cl.base_name(label)) or not _cl.split_name(label)[1]:
        return None, None
    return node, label


class LookupKeyRequest(BaseModel):
    provider: str = Field(..., max_length=30)
    key: str = Field(..., max_length=400)
    ws_id: Optional[int] = None


class LookupCertifyRequest(BaseModel):
    purpose: str = Field(..., max_length=100)
    accept: bool = False


class LookupRunRequest(BaseModel):
    name: str = Field(..., max_length=300)
    provider: str = Field(..., max_length=30)
    mode: str = Field("work", max_length=10)
    company: Optional[str] = Field(None, max_length=200)
    domain: Optional[str] = Field(None, max_length=200)
    linkedin: Optional[str] = Field(None, max_length=300)
    location: Optional[str] = Field(None, max_length=120)
    ws_id: Optional[int] = None


class LookupBlockRequest(BaseModel):
    name: str = Field(..., max_length=300)
    scope: str = Field("personal", max_length=10)
    note: Optional[str] = Field(None, max_length=1000)


class LookupDecideRequest(BaseModel):
    approve: bool


@app.get("/contact-psi.js")
async def contact_psi_js():
    """The in-browser contact matching (file parser + private matching), shared
    by the main page and the Team workspace page."""
    return Response(Path(__file__).with_name("contact_psi.js").read_bytes(), media_type="text/javascript",
                    headers={"Cache-Control": "no-cache"})


@app.get("/contact-lookup", response_class=HTMLResponse)
async def contact_lookup_page(request: Request):
    email, err = _cl_guard(request, need_agreement=False)
    if err:
        return err
    return HTMLResponse(Path(__file__).with_name("contact_lookup.html").read_text(encoding="utf-8"),
                        headers={"Cache-Control": "no-cache"})


@app.get("/api/lookup/status")
async def lookup_status(request: Request):
    email, err = _cl_guard(request, need_agreement=False)
    if err:
        return err
    wss = _ws.my_workspaces(_ml_db(), email) if _workspaces_enabled(email) else []
    try:
        s = _cl.status(_ml_db(), email, [{"id": w["id"], "name": w["name"], "role": w["role"]} for w in wss])
    except _cl.LookupError_ as e:
        return _cl_error(e)
    s["agreement_accepted"] = _ml.agreement_accepted(_ml_db(), email)
    s["site_admin"] = email in _ADMIN_EMAILS
    s["account_name"] = _display_name_for_email(email)
    s["my_blocks"] = _cl.my_blocks(_ml_db(), email)
    if email in _ADMIN_EMAILS:
        s["pending_blocks"] = _cl.pending_blocks(_ml_db())
    return s


@app.post("/api/lookup/certify")
async def lookup_certify(req: LookupCertifyRequest, request: Request):
    email, err = _cl_guard(request)
    if err:
        return err
    try:
        _cl.certify(_ml_db(), email, req.purpose, req.accept)
    except _cl.LookupError_ as e:
        return _cl_error(e)
    return {"success": True}


@app.put("/api/lookup/keys")
async def lookup_key_save(req: LookupKeyRequest, request: Request):
    email, err = _cl_guard(request)
    if err:
        return err
    try:
        _cl.save_key(_ml_db(), email, req.provider, req.key, req.ws_id)
    except _cl.LookupError_ as e:
        return _cl_error(e)
    return {"success": True}


@app.delete("/api/lookup/keys/{provider}")
async def lookup_key_delete(provider: str, request: Request, ws_id: Optional[int] = Query(default=None)):
    email, err = _cl_guard(request)
    if err:
        return err
    try:
        _cl.delete_key(_ml_db(), email, provider, ws_id)
    except _cl.LookupError_ as e:
        return _cl_error(e)
    return {"success": True}


@app.get("/api/lookup/person")
async def lookup_person(request: Request, name: str = Query(..., max_length=300)):
    """What the lookup form needs for one person: whether personal lookups are
    allowed (protected role / blocked), suggested employers, and links."""
    email, err = _cl_guard(request)
    if err:
        return err
    node, label = _lookup_person(name)
    if not node:
        return JSONResponse(status_code=404, content={"success": False, "error": "not a person in the network"})
    neighbors = await asyncio.get_event_loop().run_in_executor(None, _lookup_neighbors, node)
    protected = _lookup_protected(node, neighbors)
    block = _cl.blocked(_ml_db(), node)
    employers = _rank_employers(label, neighbors)
    return {"node": node, "name": _cl.base_name(label), "label": label,
            "protected": protected, "block": block,
            "work_blocked": _cl.block_reason(block, _cl.WORK),
            "personal_blocked": protected or _cl.block_reason(block, _cl.PERSONAL),
            "employers": employers[:12],
            "links": _cl.links(node, employers[0] if employers else "", "", protected, block),
            "is_you": _cl._norm_name(_cl.base_name(label)) == _cl._norm_name(_display_name_for_email(email) or "")}


@app.post("/api/lookup/run")
async def lookup_run(req: LookupRunRequest, request: Request):
    email, err = _cl_guard(request)
    if err:
        return err
    node, label = _lookup_person(req.name)
    if not node:
        return JSONResponse(status_code=404, content={"success": False, "error": "not a person in the network"})
    loop = asyncio.get_event_loop()
    protected = await loop.run_in_executor(None, _lookup_protected, node)
    try:
        res = await loop.run_in_executor(None, lambda: _cl.run_lookup(
            _ml_db(), email, node, req.provider, req.mode,
            {"company": req.company, "domain": req.domain, "linkedin": req.linkedin, "location": req.location},
            protected, req.ws_id))
    except _cl.LookupError_ as e:
        return _cl_error(e)
    return {"success": True, "person": _cl.base_name(label), **res}


@app.get("/api/lookup/history")
async def lookup_history(request: Request):
    email, err = _cl_guard(request)
    if err:
        return err
    return {"lookups": _cl.history(_ml_db(), email)}


@app.post("/api/lookup/block")
async def lookup_block(req: LookupBlockRequest, request: Request):
    """A person switches lookups about themselves off (see contact_lookup.py)."""
    email, err = _cl_guard(request)
    if err:
        return err
    node, label = _lookup_person(req.name)
    if not node:
        return JSONResponse(status_code=404, content={"success": False, "error": "not a person in the network"})
    try:
        st = _cl.request_block(_ml_db(), email, node, "personal" if req.scope == "personal" else req.scope,
                               _display_name_for_email(email), req.note or "")
    except _cl.LookupError_ as e:
        return _cl_error(e)
    return {"success": True, "status": st}


@app.delete("/api/lookup/block/{block_id}")
async def lookup_unblock(block_id: int, request: Request):
    email, err = _cl_guard(request)
    if err:
        return err
    try:
        _cl.remove_block(_ml_db(), email, block_id, email in _ADMIN_EMAILS)
    except _cl.LookupError_ as e:
        return _cl_error(e)
    return {"success": True}


@app.post("/api/lookup/block/{block_id}/decide")
async def lookup_block_decide(block_id: int, req: LookupDecideRequest, request: Request):
    email, err = _cl_guard(request)
    if err:
        return err
    if email not in _ADMIN_EMAILS:
        return JSONResponse(status_code=403, content={"success": False, "error": "site admins only"})
    try:
        _cl.decide_block(_ml_db(), email, block_id, req.approve)
    except _cl.LookupError_ as e:
        return _cl_error(e)
    return {"success": True}


# --- Detail tables (private-service spec Phase 2, 2026-10-19) -------------------
# Amounts, cycles, titles and lobbying issues for the question menu, exported
# nightly by build_detail_tables.py and loaded here into a local SQLite file
# after the graph warm-up (webapp/detail_tables.py). Behind the same beta gate
# as My links until the query engine (Phase 3) uses them.
try:
    import detail_tables as _dt
except ImportError:
    from webapp import detail_tables as _dt
import tempfile

_detail_store = _dt.DetailStore(
    DATA_DIR / "detail",
    os.environ.get("DETAIL_DB") or os.path.join(tempfile.gettempdir(), "sixdegrees_detail.sqlite"))


def _load_detail_tables():
    try:
        _detail_store.src_dir = str(DATA_DIR / "detail")   # at call time: tests point DATA_DIR elsewhere
        _detail_store.load(log=logger.info)
    except Exception:
        logger.exception("detail tables load failed")


def _detail_keys(name):
    """canon_keys for a typed name: the name itself, the graph node it resolves
    to, and that node's aliases (e.g. Form 4's 'LEVINSON ARTHUR D')."""
    names = [name]
    node = _resolve_name(name)
    if node:
        label = _get_label(node)
        names += [node, label]
        entry = _get_search_entry(label) or _get_search_entry(node) or {}
        names += list(entry.get("aliases", []))[:50]
    keys = []
    for n in names:
        k = _dt.canon_key(n)
        if len(k) >= 2 and k not in keys:
            keys.append(k)
    return keys, (_get_label(node) if node else None)


def _is_private_person(*names):
    """A person who isn't a verified or public-by-role figure (decision 7:
    connection questions only, never a profile of their money or roles)."""
    verified = _load_demo_verified()
    names = [n for n in names if n]
    if not any(_looks_like_person(n) for n in names):
        return False
    return not any(n.lower() in verified for n in names)


_DETAIL_KINDS = {
    "donors": "Biggest donors to a committee or candidate (FEC, top 100 per committee)",
    "donations": "Where a public figure's political donations went (FEC)",
    "pac": "Money a committee gave to and got from other committees and candidates (FEC)",
    "vendors": "Who a campaign or PAC paid, or which committees paid a vendor (FEC)",
    "leadership": "Board, officers and executives of an organization, or a public figure's roles",
    "lobbying": "Lobbying by or for an organization, or by a registered lobbyist (Senate LDA)",
    "trades": "Stock trades by a company's directors and officers, or a public figure's own (SEC Forms 3/4/5)",
}


_PROFILE_REFUSAL = ("{} are shown only for verified public figures. "
                    "For anyone else, use a path search to see how they're connected.")


def _detail_query(kind, name):
    keys, resolved = _detail_keys(name)
    s = _detail_store
    private = _is_private_person(name, resolved)
    person = _looks_like_person(resolved or name)
    if person:
        keys = keys + s.person_variants(keys)   # Ken / Kenneth / Kenneth C Griffin
    else:
        keys = keys + s.org_variants(keys)      # General Motors / Co / Company
    out = {"kind": kind, "name": name, "resolved": resolved}
    if person and kind in ("donors", "pac", "vendors") and not s.committees_for(keys):
        # FEC files candidates under a fuller name ('Warren Kenneth Paxton Jr'
        # for Ken Paxton): one match is used and named; several are offered
        cands = s.candidate_matches(keys)
        if len(cands) == 1:
            out["matched_as"] = cands[0]
            keys = keys + [_dt.canon_key(cands[0])]
            if kind != "donors":   # PAC money and vendors are filed under the committee names
                keys = keys + [_dt.canon_key(c["committee"]) for c in s.committees_for(keys)]
        elif cands:
            out["candidates"] = cands
    if kind == "donors":
        out["result"] = s.top_donors(keys)
    elif kind == "donations":
        rows = s.donations_by(keys)
        if rows and private:
            # a name can look like a person's and be an organization ("Goldman
            # Sachs"): FEC's own entity type decides, only person rows are withheld
            rows = [r for r in rows if r.get("donor_type") == "O"]
            if not rows:
                out["refused"] = _PROFILE_REFUSAL.format("Donations")
        out["result"] = rows
    elif kind == "pac":
        out["result"] = s.pac_flows(keys)
    elif kind == "vendors":
        out["result"] = s.vendors(keys)
    elif kind == "leadership":
        res = {"people": s.leadership_of(keys)}
        if private:
            # an organization's people are listed by name (menu question 6);
            # a private person's own roles are not
            res["roles"] = []
            if res["people"] is not None and not res["people"] and s.roles_of(keys):
                out["refused"] = _PROFILE_REFUSAL.format("Roles")
        else:
            res["roles"] = s.roles_of(keys)
        out["result"] = res
    elif kind == "lobbying":
        res = s.lobbying(keys)
        if res is not None and private:
            res["as_lobbyist"] = []
        out["result"] = res
    elif kind == "trades":
        res = s.insider_trades(keys)
        if res is not None and private:
            # a company's insiders are listed by name, like its board; a
            # private person's own trades are not (decision 7)
            if not res["at_company"] and res["by_person"]:
                out["refused"] = _PROFILE_REFUSAL.format("Stock trades")
            res["by_person"] = []
        out["result"] = res
    if "refused" not in out and out.get("result") is None:
        out["loading"] = True   # the table isn't loaded (yet)
    elif "refused" not in out and _detail_empty(out["result"]):
        out["suggestions"] = out.pop("candidates", []) + s.suggest(_dt.canon_key(name))
    out.pop("candidates", None)
    return out


def _detail_empty(r):
    if not r:
        return True
    if isinstance(r, dict):
        return all(not v for k, v in r.items() if isinstance(v, list))
    return False


@app.get("/api/my/detail")
def my_detail(request: Request, kind: str = Query(...), name: str = Query(..., min_length=2, max_length=300)):
    email, err = _ml_guard(request)
    if err:
        return err
    if _paid_feature_blocked(request, email):
        return JSONResponse(status_code=402, content={"success": False, "error": "Explore records is part of the subscription."})
    if kind not in _DETAIL_KINDS:
        return JSONResponse(status_code=400, content={"success": False, "error": "unknown kind",
                                                      "kinds": _DETAIL_KINDS})
    return _detail_query(kind, name.strip())


@app.get("/api/my/detail/status")
def my_detail_status(request: Request):
    email, err = _ml_guard(request, need_agreement=False)
    if err:
        return err
    return {"kinds": _DETAIL_KINDS, **_detail_store.status()}


# --- Ask a question in plain English (Phase 3, 2026-10-20) -----------------------
# Haiku reads the question and calls the lookups below as tools; our code runs
# them, so the privacy rules stay in _detail_query and the private links never
# leave the owner's own answers. No quote or approval for now (user decision
# 2026-10-20): every question is answered and logged with its cost in ask_log.
try:
    import ask_engine as _ask
except ImportError:
    from webapp import ask_engine as _ask

ASK_MODEL = os.environ.get("ASK_MODEL") or _ask.DEFAULT_MODEL
ASK_DAILY_LIMIT = int(os.environ.get("ASK_DAILY_LIMIT") or 200)           # per user; high while we learn what usage looks like
ASK_MONTHLY_USD_CAP = float(os.environ.get("ASK_MONTHLY_USD_CAP") or 25)  # all users together
ASK_CONTACT_CAP = 1000   # contacts scanned by the my_contacts_* tools


def _rel_label(cat):
    if not cat:
        return None
    return (_CATEGORY_DESC.get(cat) or (None,))[0] or cat.replace("_", " ").title()


def _ask_idx(name):
    """(vertex id, label) of the node a name resolves to, or (None, None)."""
    _load_igraph()
    if _igraph_graph is None or not name:
        return None, None
    node = _resolve_name(name)
    if not node:
        return None, None
    idx = _igraph_name_to_idx.get(node)
    if idx is None:
        idx = _igraph_name_to_idx.get(_get_label(node))
    return idx, (_get_label(node) if idx is not None else None)


def _ask_neighbors(idx):
    """{neighbour vertex id: (prob, best category, [categories])}, the
    strongest edge per neighbour."""
    best = {}
    g = _igraph_graph
    for eid in g.incident(idx):
        s, t = g.es[eid].tuple
        other = t if s == idx else s
        if other == idx:
            continue
        p = float(_igraph_prob[eid])
        if other not in best or p > best[other][0]:
            mask = int(_igraph_cats_mask[eid])
            cats = [_igraph_cats_vocab[b] for b in range(len(_igraph_cats_vocab)) if mask & (1 << b)]
            rel = max(cats, key=lambda c: _CATEGORY_PROB.get(c, 0.0)) if cats else None
            best[other] = (p, rel, cats)
    return best


def _ask_kind(label):
    return "person" if _looks_like_person(label) else "organization"


def _ask_route(p):
    return {"steps": p.get("length"), "odds": p.get("prob_label"), "strength": p.get("band"),
            "route": [{"name": "You" if s.get("you") else (s.get("label") or s.get("node")),
                       "tie_to_next": ("your own link" if s.get("relation") == "MY_LINK" else _rel_label(s.get("relation")))}
                      for s in p.get("path", [])]}


def _ask_tools(owner, contacts):
    """Tool name -> callable for one user's question (ask_engine.TOOLS)."""
    def not_found(name):
        return {"error": f"'{name}' not found in the database; try search_names"}

    def contact_idx():
        out = {}
        for c in contacts:
            if c.get("contact_type") == _ml.UNMATCHED:
                continue
            idx, label = _ask_idx(c["contact"])
            if idx is not None:
                out[idx] = label
            if len(out) >= ASK_CONTACT_CAP:
                break
        return out

    def search_names(query):
        return {"matches": [{"name": e["canonical"], "kind": _ask_kind(e["canonical"]), "sci": e.get("sci"),
                             "connections": e.get("degree")} for e in (_find_entry(query) or [])[:8]]}

    def entity(name):
        r = _entity_info(name, 15)
        if not r.get("found"):
            return not_found(name)
        return {"name": r["name"], "kind": _ask_kind(r["name"]), "sci": r.get("sci"),
                "connections_total": r.get("total_connections"), "other_names": (r.get("aliases") or [])[:5],
                "strongest_ties": [{"name": c["label"], "kind": "organization" if c["is_org"] else "person",
                                    "tie": c["relation_label"]} for c in r.get("connections", [])]}

    def path(from_name, to_name):
        if _path_process_pool is not None:
            res = _path_process_pool.submit(_find_path_dispatch, from_name, to_name, 6, 3, False,
                                            None, None).result(timeout=90)
        else:
            res = _find_path_dispatch(from_name, to_name)
        res = _drop_removed_link_paths(res)
        if res.get("error"):
            return {"error": res["error"]}
        out = {"routes": [_ask_route(p) for p in res.get("paths", [])]}
        if not out["routes"]:
            out["note"] = ("no chain of documented connections found" if res.get("src_found") and res.get("tgt_found")
                           else f"not found: {from_name if not res.get('src_found') else to_name}")
        return out

    def my_reach(target):
        res = _drop_removed_link_paths(_reach_via_contacts(owner, contacts, target, 3))
        if res.get("error"):
            return {"error": res["error"]}
        return {"routes": [dict(_ask_route(p), via_contact=p.get("via_contact")) for p in res.get("paths", [])],
                "contacts_considered": res.get("contacts_considered"), "note": res.get("note")}

    def my_contacts():
        rows = []
        for c in contacts:
            matched = c.get("contact_type") != _ml.UNMATCHED
            rows.append({"name": c["contact"], "in_database": matched,
                         "sci": _get_node_sci(_get_label(_resolve_name(c["contact"]) or c["contact"])) if matched else None,
                         "visibility": c.get("visibility")})
        rows.sort(key=lambda r: -(r["sci"] or 0))
        return {"count": len(rows), "contacts": rows}

    def my_contacts_near(name):
        x, label = _ask_idx(name)
        if x is None:
            return not_found(name)
        nb = _ask_neighbors(x)
        direct, two = [], []
        mine = contact_idx()
        for ci, clabel in mine.items():
            if ci == x:
                continue
            if ci in nb:
                direct.append({"contact": clabel, "tie": _rel_label(nb[ci][1])})
                continue
            best = None
            for mid, (p, rel, _c) in _ask_neighbors(ci).items():
                if mid in nb:
                    score = p * nb[mid][0]
                    if best is None or score > best[0]:
                        best = (score, mid, rel, nb[mid][1])
            if best:
                two.append((best[0], {"contact": clabel, "via": _get_label(_igraph_nodes[best[1]]),
                                      "contact_tie_to_via": _rel_label(best[2]), "via_tie_to_target": _rel_label(best[3])}))
        two.sort(key=lambda t: -t[0])
        return {"name": label, "direct": direct, "two_steps": [t[1] for t in two[:50]],
                "contacts_checked": len(mine)}

    def my_contacts_ties(categories=None, keyword=None, category=None):
        cats = {c.strip().upper() for c in (categories or []) + ([category] if category else []) if c and c.strip()}
        kw = (keyword or "").strip().lower() or None
        if not cats and not kw:
            return {"error": "give categories or a keyword"}
        unknown = sorted(c for c in cats if c not in _CATEGORY_DESC)
        if unknown:
            return {"error": f"unknown categories {unknown}"}
        rows = []
        for ci, clabel in contact_idx().items():
            for other, (p, rel, ecats) in _ask_neighbors(ci).items():
                hit = [c for c in ecats if c in cats] if cats else ecats
                if cats and not hit:
                    continue
                olabel = _get_label(_igraph_nodes[other])
                if kw and kw not in olabel.lower():
                    continue
                best = max(hit, key=lambda c: _CATEGORY_PROB.get(c, 0.0)) if hit else rel
                rows.append((p, {"contact": clabel, "tie_to": olabel, "kind": _ask_kind(olabel),
                                 "tie": _rel_label(best)}))
        rows.sort(key=lambda t: -t[0])
        return {"ties": [r[1] for r in rows[:100]], "total": len(rows)}

    def common_connections(name_a, name_b):
        a, la = _ask_idx(name_a)
        b, lb = _ask_idx(name_b)
        if a is None:
            return not_found(name_a)
        if b is None:
            return not_found(name_b)
        na, nb = _ask_neighbors(a), _ask_neighbors(b)
        shared = sorted(set(na) & set(nb), key=lambda i: -(na[i][0] * nb[i][0]))
        return {"a": la, "b": lb, "directly_tied": b in na, "total": len(shared),
                "shared": [{"name": _get_label(_igraph_nodes[i]), "kind": _ask_kind(_get_label(_igraph_nodes[i])),
                            "tie_to_a": _rel_label(na[i][1]), "tie_to_b": _rel_label(nb[i][1])} for i in shared[:40]]}

    def detail(kind):
        def run(name):
            r = _detail_query(kind, name.strip())
            if r.get("loading"):
                return {"error": "these records are still loading on the server after an update; try again in a few minutes"}
            return r
        return run

    return {"search_names": search_names, "entity": entity, "path": path, "my_reach": my_reach,
            "my_contacts": my_contacts, "my_contacts_near": my_contacts_near, "my_contacts_ties": my_contacts_ties,
            "common_connections": common_connections, "donors_to": detail("donors"),
            "donations_by": detail("donations"), "pac_money": detail("pac"), "campaign_vendors": detail("vendors"),
            "leadership": detail("leadership"), "lobbying": detail("lobbying"),
            "insider_trades": detail("trades")}


def _ask_answer(email, question):
    """Run one question end to end and log it (sync; called in a thread)."""
    t0 = time.time()
    p = _ml_db()
    contacts = _ml.list_links(p, email)
    owner = _display_name_for_email(email) or email
    system = _ask.system_prompt(owner, len(contacts), [(k, v[0]) for k, v in _CATEGORY_DESC.items()],
                                datetime.now(timezone.utc).strftime("%Y-%m-%d"))
    flags = {}
    try:
        import anthropic
        client = anthropic.Anthropic(api_key=mentioned_with_fallback._get_anthropic_key(), timeout=60, max_retries=2)
        res = _ask.run(question, _ask_tools(owner, contacts), client=client, model=ASK_MODEL, system=system)
    except Exception as e:
        logger.exception("ask: question failed")
        flags["error"] = f"{type(e).__name__}: {str(e)[:300]}"
        res = {"status": "error", "answer": "Sorry, something went wrong answering that. It's been logged and we'll look into it.",
               "calls": [], "unanswerable": None, "usage": {}, "cost_usd": None, "model": ASK_MODEL, "steps": 0}
    if res["status"] == "answered":
        bad = _ask.unverified_numbers(res["answer"], res["calls"])
        if bad:
            flags["unverified_numbers"] = bad
    ms = int((time.time() - t0) * 1000)
    try:
        ask_id = _ask.log_ask(p, email, question, res, ms, flags)
    except Exception:
        logger.exception("ask: logging failed")
        ask_id = None
    out = {"id": ask_id, "status": res["status"], "answer": res["answer"], "calls": res["calls"],
           "unanswerable": res.get("unanswerable")}
    if res["status"] != "answered":
        out["capabilities"] = _ask.CAPABILITIES
        out["not_available"] = _ask.NOT_AVAILABLE
    if email in _ADMIN_EMAILS:
        out["meta"] = {"cost_usd": res.get("cost_usd"), "usage": res.get("usage"), "model": res.get("model"),
                       "steps": res.get("steps"), "ms": ms, "flags": flags}
    return out


class AskRequest(BaseModel):
    question: str = Field(..., min_length=3, max_length=500)


class AskFeedbackRequest(BaseModel):
    helpful: bool
    note: Optional[str] = Field(None, max_length=1000)


@app.post("/api/my/ask")
async def my_ask(req: AskRequest, request: Request):
    email, err = _ml_guard(request)
    if err:
        return err
    if _paid_feature_blocked(request, email):
        return JSONResponse(status_code=402, content={"status": "subscription_required",
                                                      "answer": "Questions are part of the subscription."})
    if not _graph_backend_ready():
        return {"status": "error", "answer": "The database is still loading after an update. Try again in a few minutes."}
    p = _ml_db()
    if _ask.asked_today(p, email) >= ASK_DAILY_LIMIT:
        return JSONResponse(status_code=429, content={
            "status": "limit", "answer": f"You've asked {ASK_DAILY_LIMIT} questions today, the beta's daily limit. "
                                         "It resets at midnight UTC."})
    if _ask.month_cost(p) >= ASK_MONTHLY_USD_CAP or not mentioned_with_fallback._get_anthropic_key():
        logger.warning("ask: paused (monthly cap %.2f reached or no API key)", ASK_MONTHLY_USD_CAP)
        return {"status": "paused", "answer": "Questions are paused for the moment. Please try again later."}
    loop = asyncio.get_event_loop()
    return await loop.run_in_executor(None, _ask_answer, email, req.question.strip())


@app.post("/api/my/ask/{ask_id}/feedback")
async def my_ask_feedback(ask_id: int, req: AskFeedbackRequest, request: Request):
    email, err = _ml_guard(request)
    if err:
        return err
    if not _ask.set_feedback(_ml_db(), email, ask_id, req.helpful, req.note):
        return JSONResponse(status_code=404, content={"success": False, "error": "not found"})
    return {"success": True}


@app.get("/api/internal/user-links/ask-log")
async def internal_ask_log(request: Request, days: float = Query(default=7, gt=0, le=366)):
    """The question log, for ask_report.py. Same Bypass path and token as the
    latency check, and 404 without the token. Access is logged (decision 4)."""
    import hmac
    token = os.environ.get("USER_LINKS_SYNC_TOKEN") or ""
    supplied = request.headers.get("X-Sync-Token") or ""
    if not token or not hmac.compare_digest(supplied.encode(), token.encode()):
        return JSONResponse(status_code=404, content={"detail": "Not Found"})
    since = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    rows = _ask.recent(_ml_db(), since, limit=2000)
    logger.info("ask-log read: %d rows since %s", len(rows), since)
    return {"days": days, "rows": rows, "model": ASK_MODEL, "daily_limit": ASK_DAILY_LIMIT,
            "monthly_cap_usd": ASK_MONTHLY_USD_CAP, "month_cost_usd": round(_ask.month_cost(_ml_db()), 4)}


@app.get("/api/internal/user-links/visits")
async def internal_visits(request: Request, hours: float = Query(default=24, gt=0, le=24 * 90)):
    """Who used the site, for logins_report.py (2026-10-21): user_visits rows
    last active within `hours`, with the tester's name when known. Same Bypass
    path and token as the latency check, and 404 without the token."""
    import hmac
    token = os.environ.get("USER_LINKS_SYNC_TOKEN") or ""
    supplied = request.headers.get("X-Sync-Token") or ""
    if not token or not hmac.compare_digest(supplied.encode(), token.encode()):
        return JSONResponse(status_code=404, content={"detail": "Not Found"})
    _flush_visits()
    cutoff = (datetime.now(timezone.utc) - timedelta(hours=hours)).strftime("%Y-%m-%d %H:%M:%S")
    conn = db.connect(_ml_db())
    try:
        rows = [dict(r) for r in conn.execute(
            "SELECT v.email, v.day, v.first_at, v.last_at, v.requests, v.searches, v.paths, v.questions, v.sign_ins, "
            "t.name FROM user_visits v LEFT JOIN testers t ON t.email = v.email WHERE v.last_at >= ? "
            "ORDER BY v.last_at DESC", (cutoff,)).fetchall()]
    finally:
        conn.close()
    for r in rows:
        r["admin"] = r["email"] in _ADMIN_EMAILS
    logger.info("visits read: %d rows since %s", len(rows), cutoff)
    return {"hours": hours, "rows": rows}


# Fediverse: the crawlie account lives on GoToSocial at social.sixdegrees.net
# (optiplex, via Cloudflare Tunnel) but its handle is @crawlie@sixdegrees.net,
# so remote servers discover it here first. GoToSocial's host/account-domain
# split requires these three to redirect to the real host. Like
# /request-access, they're outside the Access gate via a Bypass app for
# sixdegrees.net/.well-known.
_FEDIVERSE_HOST = os.environ.get("FEDIVERSE_HOST", "social.sixdegrees.net")


@app.get("/.well-known/webfinger")
@app.get("/.well-known/nodeinfo")
@app.get("/.well-known/host-meta")
async def fediverse_well_known(request: Request):
    query = f"?{request.url.query}" if request.url.query else ""
    return RedirectResponse(f"https://{_FEDIVERSE_HOST}{request.url.path}{query}", status_code=301)


def _instant_access_open() -> bool:
    """Would a hooconnex request submitted now be auto-approved? Same test as
    request_access_submit, so the page never promises instant access the
    submit won't give (2026-12-11)."""
    try:
        conn = db.connect(_test_department_db_path())
        try:
            return _signup_capacity(conn.cursor(), "hooconnex.com")["auto"]
        finally:
            conn.close()
    except Exception:
        logger.exception("instant-access check failed")
        return False


# hooconnex's sign-up page (2026-12-11): ad visitors opened the old "Request
# access / private beta / reviewed by hand" form and none sent it. This one is
# email-only, says what you get, and says "instant" only while auto-approval
# has room. sixdegrees.net keeps _REQUEST_ACCESS_HTML.
_HOO_ACCESS_OFFERS = {
    True: ("Free during the beta. You're in right away, and we'll email you a sign-in link.", "Get my map"),
    False: ("We're keeping the beta small for now. Leave your email and we'll let you know as soon as a spot opens.",
            "Join the waiting list"),
}


@app.get("/request-access", response_class=HTMLResponse)
async def request_access_page(request: Request):
    site_key = os.environ.get("TURNSTILE_SITE_KEY")
    page = _REQUEST_ACCESS_HTML
    if _is_hooconnex(request):
        page = Path(__file__).with_name("request_access.html").read_text(encoding="utf-8")
        instant = await asyncio.get_running_loop().run_in_executor(None, _instant_access_open)
        offer, button = _HOO_ACCESS_OFFERS[instant]
        page = (page.replace("__OFFER__", offer).replace("__BUTTON__", button)
                .replace("__NODES__", _graph_size_words()[1]))
    if site_key:
        page = page.replace("__TURNSTILE_SCRIPT__",
                            '<script src="https://challenges.cloudflare.com/turnstile/v0/api.js" async defer></script>')
        page = page.replace("__TURNSTILE_WIDGET__", f'<div class="cf-turnstile" data-sitekey="{html.escape(site_key)}"></div>')
    else:
        page = page.replace("__TURNSTILE_SCRIPT__", "").replace("__TURNSTILE_WIDGET__", "")
    return HTMLResponse(_with_web_analytics(page, request), headers={"Cache-Control": "no-cache"})


@app.post("/request-access/submit")
async def request_access_submit(req: AccessRequest, request: Request):
    # Same answer whether the email is new, pending or already approved --
    # this endpoint is public, so it mustn't reveal who has access.
    site = "hooconnex.com" if _is_hooconnex(request) else "sixdegrees.net"
    accepted = {"success": True, "message": f"Thanks! Your request is in. You'll be able to log in at {site} once it's approved."}
    if req.website:
        return accepted  # honeypot tripped: pretend success, store nothing
    ip = request.headers.get("CF-Connecting-IP") or (request.client.host if request.client else "unknown")
    if _access_request_rate_limited(ip):
        return JSONResponse(status_code=429, content={"success": False, "error": "Too many requests. Please try again later."})
    email = req.email.strip().lower()
    if not _EMAIL_RE.match(email):
        return JSONResponse(status_code=400, content={"success": False, "error": "Please enter a valid email address."})
    handle = (req.handle or "").strip() or None
    if handle and not _FEDI_HANDLE_RE.match(handle):
        return JSONResponse(status_code=400, content={"success": False, "error": "Fediverse handles look like @name@server.example."})
    if handle and not handle.startswith("@"):
        handle = "@" + handle
    note = (req.note or "").strip() or None
    loop = asyncio.get_running_loop()
    if not await loop.run_in_executor(None, _turnstile_ok, req.turnstile_token, ip):
        return JSONResponse(status_code=400, content={"success": False, "error": "Verification failed. Please try again."})
    _record_access_request(ip)
    # Fetch the Cloudflare counts off the event loop; _signup_capacity below
    # then reads them from the 5-minute caches.
    if await loop.run_in_executor(None, _cf_access_seat_holders) is None:
        await loop.run_in_executor(None, _cf_access_user_count)
    cap = None
    try:
        conn = db.connect(_test_department_db_path())
        c = conn.cursor()
        # Duplicates are per site: approval for sixdegrees.net doesn't grant
        # hooconnex.com (separate Access policy), so it mustn't swallow a
        # hooconnex request (2026-11-08). Rows without metadata.site predate
        # hooconnex and are sixdegrees.net.
        prior = c.execute("SELECT metadata FROM service_items WHERE item_type = 'access_request' AND submitter_email = ? "
                          "AND status IN ('new', 'needs_review', 'approved')", (email,)).fetchall()
        def _row_site(meta):
            try:
                meta = meta if isinstance(meta, dict) else json.loads(meta or "{}")
                return (meta or {}).get("site") or "sixdegrees.net"
            except (ValueError, TypeError, AttributeError):
                return "sixdegrees.net"
        if any(_row_site(r["metadata"]) == site for r in prior):
            conn.close()
            return accepted
        cap = _signup_capacity(c, site)
        full, auto, auto_used = cap["full"], cap["auto"], cap["auto_used"]
        if full:
            accepted = {"success": True, "message": (
                f"Sorry, {site} is full for now. We're keeping it to a small group while we get started. "
                "You're on the waiting list, and we'll email you when a spot opens.")}
        c.execute("""
            INSERT INTO service_items (item_type, status, priority, subject, body, submitter_email, metadata)
            VALUES ('access_request', 'new', 'normal', ?, ?, ?, ?)
        """, (("Waiting list: " if full else "Access request: ") + email + (f" ({handle})" if handle else ""),
              note or "", email,
              json.dumps({"handle": handle, "source": "request-access page", "site": site, "waitlist": full})))
        conn.commit()
        conn.close()
    except Exception:
        logger.exception("access request insert failed")
        return JSONResponse(status_code=500, content={"success": False, "error": "Something went wrong. Please try again later."})
    auto_note = ""
    if auto:
        ok, msg = await loop.run_in_executor(None, _cf_access_allow_email, email, _CF_ACCESS_POLICY_ID_HOOCONNEX)
        if ok:
            try:
                conn = db.connect(_test_department_db_path())
                conn.cursor().execute(
                    "UPDATE service_items SET status = 'approved', reviewed_by = ?, reviewed_at = ?, resolution_note = ? "
                    "WHERE item_type = 'access_request' AND submitter_email = ? AND status = 'new' "
                    "AND subject LIKE 'Access request: %'",
                    (_AUTO_APPROVER, datetime.now(timezone.utc).isoformat(), f"auto-approved -- {msg}", email))
                conn.commit()
                conn.close()
            except Exception:
                logger.exception("auto-approve: marking request approved failed (Cloudflare already allows it)")
            _access_user_count_cache.update(at=0.0, count=None)
            _seat_holders_cache.update(at=0.0, emails=None)
            sent = await loop.run_in_executor(None, _send_access_approved_email, email, site)
            accepted = {"success": True, "message": (
                f"You're in! We've emailed you a link. Sign in at {site} with this email address.")}
            counted = (f"seat {cap['taken'] + 1} of {cap['limit']}" if cap["mode"] == "seats"
                       else f"{auto_used + 1} of {_AUTO_APPROVE_LIMIT}")
            auto_note = (f"\n\nAUTO-APPROVED ({counted}); "
                         + ("approval email sent." if sent.get("success") else f"approval email NOT sent: {sent.get('error')}"))
        else:
            logger.warning("auto-approve failed, left for manual review: %s", msg)
            auto_note = f"\n\nAuto-approve FAILED ({msg}); review it by hand."
    if full and cap["mode"] == "seats":
        full_note = f"\n\n{cap['taken']} of {cap['limit']} seats taken -- told them we're full."
    elif full and auto_used is not None:
        full_note = f"\n\nAll {_AUTO_APPROVE_LIMIT} auto-approvals used -- told them we're full."
    elif full:
        full_note = f"\n\n{cap['taken']} of {_ACCESS_SEAT_CAP} spots used -- told them we're full."
    else:
        full_note = ""
    summary = (f"New {site} {'WAITING-LIST' if full else 'access'} request: {email}" + (f" ({handle})" if handle else "")
               + full_note + auto_note)
    if note:
        summary += f"\n\n{note[:500]}"
    summary += "\n\nReview: https://sixdegrees.net/admin"
    await loop.run_in_executor(None, _notify_telegram, summary)
    try:
        _notify_operator_of_new_submission("access request", email + (f" ({handle})" if handle else ""), note or "", email)
    except Exception as e:
        print(f"[operator-notify] Error sending operator alert: {e}")
    return accepted


# "Keep me posted" (2026-12-13): a lighter ask than an account, to measure
# interest from ad and post traffic. Lives under /request-access so the
# existing Cloudflare Access bypass covers it. Stored as service_items rows of
# item_type 'updates_signup' with status 'subscribed', so they stay out of the
# access-review queue. Nothing is emailed to the address, so the form can't be
# used to send mail to someone else; honeypot + the hourly per-IP limit keep
# junk down without a Turnstile widget on every page.
class UpdatesSignup(BaseModel):
    email: str = Field(..., max_length=254)
    source: Optional[str] = Field(None, max_length=80)   # where the form was, e.g. "landing", "demo-fb-boor"
    website: Optional[str] = None                         # honeypot


_UPDATES_OK = {"success": True, "message": "Thanks! We'll keep you posted. No spam, and you can ask us to stop any time."}


def _store_updates_signup(email: str, source: str, site: str, item_type: str = "updates_signup") -> bool:
    """Insert unless this email already signed up; True if it's new."""
    label = "Builder waitlist" if item_type == "builder_waitlist" else "Keep me posted"
    conn = db.connect(_test_department_db_path())
    try:
        c = conn.cursor()
        if c.execute("SELECT 1 FROM service_items WHERE item_type = ? AND submitter_email = ?",
                     (item_type, email)).fetchone():
            return False
        c.execute("INSERT INTO service_items (item_type, status, priority, subject, body, submitter_email, metadata) "
                  "VALUES (?, 'subscribed', 'low', ?, '', ?, ?)",
                  (item_type, f"{label}: {email}", email, json.dumps({"source": source, "site": site})))
        conn.commit()
        return True
    finally:
        conn.close()


def _updates_signup_count(item_type: str = "updates_signup") -> Optional[int]:
    try:
        conn = db.connect(_test_department_db_path())
        try:
            row = conn.cursor().execute("SELECT COUNT(*) AS n FROM service_items WHERE item_type = ?",
                                        (item_type,)).fetchone()
            return row["n"] if row else 0
        finally:
            conn.close()
    except Exception:
        logger.exception("updates signup count failed")
        return None


@app.post("/request-access/updates")
async def updates_signup(req: UpdatesSignup, request: Request):
    if req.website:
        return _UPDATES_OK  # honeypot tripped: pretend success, store nothing
    ip = request.headers.get("CF-Connecting-IP") or (request.client.host if request.client else "unknown")
    if _access_request_rate_limited(ip):
        return JSONResponse(status_code=429, content={"success": False, "error": "Too many requests. Please try again later."})
    email = req.email.strip().lower()
    if not _EMAIL_RE.match(email):
        return JSONResponse(status_code=400, content={"success": False, "error": "Please enter a valid email address."})
    source = re.sub(r"[^A-Za-z0-9_.-]", "", (req.source or ""))[:80] or "-"
    site = "hooconnex.com" if _is_hooconnex(request) else "sixdegrees.net"
    _record_access_request(ip)
    loop = asyncio.get_running_loop()
    try:
        new = await loop.run_in_executor(None, _store_updates_signup, email, source, site)
    except Exception:
        logger.exception("updates signup insert failed")
        return JSONResponse(status_code=500, content={"success": False, "error": "Something went wrong. Please try again later."})
    logger.info("UPDATES signup source=%s new=%s", source, new)
    if new:
        total = await loop.run_in_executor(None, _updates_signup_count)
        await loop.run_in_executor(None, _notify_telegram,
                                   f"New 'keep me posted' signup on {site}: {email} (from {source})"
                                   + (f"\n{total} on the list so far." if total is not None else ""))
    return _UPDATES_OK


@app.get("/api/service/queue")
async def get_service_queue(request: Request, status: Optional[str] = "new", item_type: Optional[str] = None,
                             limit: int = 25, sort: str = "created_at"):
    # Admin-only: the queue carries submitter emails, including access
    # requests from members of the public.
    denied = _require_admin(request)
    if denied:
        return denied
    try:
        db_path = _test_department_db_path()
        conn = db.connect(db_path)
        c = conn.cursor()

        if sort not in {"created_at", "priority", "id"}:
            sort = "created_at"

        clauses, params = [], []
        if status:
            clauses.append("status = ?")
            params.append(status)
        if item_type:
            clauses.append("item_type = ?")
            params.append(item_type)
        where = f"WHERE {' AND '.join(clauses)} " if clauses else ""
        params.append(limit)
        c.execute(f"SELECT * FROM service_items {where}ORDER BY {sort} DESC LIMIT ?", params)

        rows = [dict(r) for r in c.fetchall()]
        conn.close()
        return {"success": True, "queue": rows}
    except Exception:
        logger.exception("service/queue failed")
        return JSONResponse(status_code=500, content={"success": False, "error": "failed to load queue (see server logs)"})

@app.post("/api/service/items/{item_id}/review")
async def review_service_item(item_id: int, req: ReviewRequest, request: Request):
    denied = _require_admin(request)
    if denied:
        return denied
    try:
        db_path = _test_department_db_path()
        conn = db.connect(db_path)
        c = conn.cursor()
        
        item = c.execute("SELECT * FROM service_items WHERE id = ?", (item_id,)).fetchone()
        if not item:
            conn.close()
            return JSONResponse(status_code=404, content={"success": False, "error": "Service item not found"})
            
        reviewer = req.reviewed_by or _request_user_email(request) or "admin"
        now_str = datetime.now(timezone.utc).isoformat()

        # Approving an access request = adding the email to the Cloudflare
        # Access allow-list. Only mark it approved if Cloudflare accepted it.
        access_site = None
        if req.status == "approved" and item["item_type"] == "access_request":
            access_site = _access_request_site(item)
            allow_args = [(item["submitter_email"] or "").strip().lower()]
            if access_site == "hooconnex.com":
                if not _CF_ACCESS_POLICY_ID_HOOCONNEX:
                    conn.close()
                    return JSONResponse(status_code=424, content={"success": False,
                                        "error": "CF_ACCESS_POLICY_ID_HOOCONNEX not configured, so a hooconnex.com "
                                                 "request can't be approved (it would also open sixdegrees.net)"})
                allow_args.append(_CF_ACCESS_POLICY_ID_HOOCONNEX)
            ok, msg = await asyncio.get_running_loop().run_in_executor(None, _cf_access_allow_email, *allow_args)
            if not ok:
                conn.close()
                logger.warning("access request %s: Cloudflare allow-list update failed: %s", item_id, msg)
                # 424, not 502: DigitalOcean/Cloudflare replace an origin 502
                # with their own HTML 504 page, which hid this message (2026-09-25).
                return JSONResponse(status_code=424, content={"success": False,
                                    "error": f"Cloudflare allow-list update failed: {msg}"})
            req.note = f"{req.note} — {msg}" if req.note else msg

        c.execute("""
            UPDATE service_items
            SET status = ?, reviewed_by = ?, reviewed_at = ?, resolution_note = ?
            WHERE id = ?
        """, (req.status, reviewer, now_str, req.note, item_id))
        
        conn.commit()
        conn.close()

        if access_site:
            sent = await asyncio.get_running_loop().run_in_executor(
                None, _send_access_approved_email, (item["submitter_email"] or "").strip().lower(), access_site)
            note = "approval email sent" if sent.get("success") else f"approval email NOT sent: {sent.get('error')}"
            return {"success": True, "message": f"Item {item_id} reviewed successfully. Status: {req.status}; {note}"}

        # If approved and it is a suggestion: perform Phase 3 Auto-Edge creation!
        item_type = item["item_type"]
        submitter_email = item["submitter_email"]
        
        if req.status == "approved" and item_type == "suggestion":
            meta = json.loads(item["metadata"])
            subject = meta.get("subject")
            predicate = meta.get("predicate")
            obj = meta.get("object")
            source_name = meta.get("source_name")
            source_url = meta.get("source_url")
            snippet = meta.get("snippet")
            
            # Check if subject and object exist in graph. Self-attested "Add Me" claims
            # (phone contacts AND imported LinkedIn connections -- both go through this
            # same self-reported flow, see AddMeRequest.source in add_me()) are the one
            # exception: subject is the reporting user's own name, which is expected NOT
            # to already be a graph node -- build_scored_edges.py mints a new node for it
            # from the relationships row written below.
            obj_canonical = _resolve_name(obj)
            if predicate in ("SELF_ATTESTED_CONTACT", "LINKEDIN_CONNECTION"):
                # The reporting user's own node: their display name as of
                # approval, not what was stored at click time (often the bare
                # email prefix, "john.kalb").
                subject_canonical = _display_name_for_email(submitter_email) or (subject.strip() if subject else None)
            else:
                subject_canonical = _resolve_name(subject)
            graph_has_nodes = False
            if subject_canonical and obj_canonical:
                # Recorded in the app's own database (user_links); the nightly
                # rebuild pulls it into the harvest database through
                # /api/internal/user-links. This used to sqlite3.connect() a
                # pipeline_cache.db inside the container, which the build
                # never read and every deploy wiped (found 2026-10-05).
                try:
                    tgt_type = 'PERSON' if predicate in {'FAMILY', 'COMMUNICATED_WITH', 'ASSOCIATED_WITH', 'TRANSACTED_WITH', 'SELF_ATTESTED_CONTACT', 'LINKEDIN_CONNECTION'} else 'ORG'
                    evidence_json = json.dumps([{"source": source_name, "url": source_url, "snippet": snippet}])
                    lconn = db.connect(_test_department_db_path())
                    lconn.execute(
                        "INSERT INTO user_links (service_item_id, subject, subject_type, object, object_type, predicate, "
                        "submitter_email, evidence, approved_at) VALUES (?, ?, 'PERSON', ?, ?, ?, ?, ?, ?)",
                        (item_id, subject_canonical, obj_canonical, tgt_type, predicate, submitter_email,
                         evidence_json, now_str))
                    lconn.commit()
                    lconn.close()
                    graph_has_nodes = True
                except Exception:
                    logger.exception("review: recording approved link for item %s failed", item_id)

            # Send notification
            # Use top-level send_email import
            email_subject = "Your connection suggestion has been approved"
            html_body = f"<p>Your suggestion to add the link between <strong>{subject_canonical or subject}</strong> and <strong>{obj}</strong> has been approved.</p>"
            if graph_has_nodes:
                html_body += "<p>It will appear in the network after the next nightly update.</p>"
            else:
                html_body += "<p>However, one or both of the entities were not found in the active graph, so it was queued for a future index rebuild.</p>"
            
            if submitter_email:
                send_email(submitter_email, email_subject, html_body)
                
        elif req.status == "rejected" and item_type == "suggestion":
            meta = json.loads(item["metadata"])
            subject = meta.get("subject")
            obj = meta.get("object")
            # Use top-level send_email import
            email_subject = "Your connection suggestion has been reviewed"
            html_body = f"<p>Your suggestion to add the link between <strong>{subject}</strong> and <strong>{obj}</strong> has been rejected.</p>"
            if submitter_email:
                send_email(submitter_email, email_subject, html_body)
                
        return {"success": True, "message": f"Item {item_id} reviewed successfully. Status: {req.status}"}
    except Exception:
        logger.exception("service item review failed for item_id=%s", item_id)
        return JSONResponse(status_code=500, content={"success": False, "error": "review failed (see server logs)"})

@app.post("/api/service/items/{item_id}/resolve")
async def resolve_service_item(item_id: int, req: ResolveRequest, request: Request):
    denied = _require_admin(request)
    if denied:
        return denied
    try:
        db_path = _test_department_db_path()
        conn = db.connect(db_path)
        c = conn.cursor()
        
        item = c.execute("SELECT * FROM service_items WHERE id = ?", (item_id,)).fetchone()
        if not item:
            conn.close()
            return JSONResponse(status_code=404, content={"success": False, "error": "Service item not found"})
            
        resolver = req.resolved_by or _request_user_email(request) or "admin"
        now_str = datetime.now(timezone.utc).isoformat()
        
        c.execute("""
            UPDATE service_items
            SET status = 'resolved', reviewed_by = ?, reviewed_at = ?, resolution_note = ?
            WHERE id = ?
        """, (resolver, now_str, req.resolution_note, item_id))
        
        conn.commit()
        conn.close()
        
        submitter_email = item["submitter_email"]
        if submitter_email:
            # Use top-level send_email import
            email_subject = f"Service Item Resolved: {item['subject']}"
            html_body = f"<p>Your service item regarding <strong>{item['subject']}</strong> has been resolved.</p>"
            if req.resolution_note:
                html_body += f"<p>Resolution note: {req.resolution_note}</p>"
            send_email(submitter_email, email_subject, html_body)
            
        return {"success": True, "message": f"Item {item_id} resolved successfully."}
    except Exception:
        logger.exception("service item resolve failed for item_id=%s", item_id)
        return JSONResponse(status_code=500, content={"success": False, "error": "resolve failed (see server logs)"})

@app.post("/api/service/notify/{item_id}")
async def notify_service_item(item_id: int, request: Request):
    denied = _require_admin(request)
    if denied:
        return denied
    try:
        db_path = _test_department_db_path()
        conn = db.connect(db_path)
        c = conn.cursor()
        
        item = c.execute("SELECT * FROM service_items WHERE id = ?", (item_id,)).fetchone()
        if not item:
            conn.close()
            return JSONResponse(status_code=404, content={"success": False, "error": "Service item not found"})
            
        submitter_email = item["submitter_email"]
        if not submitter_email:
            conn.close()
            return JSONResponse(status_code=400, content={"success": False, "error": "Item has no submitter email"})
            
        # Use top-level send_email import
        email_subject = f"Notification regarding service item: {item['subject']}"
        html_body = f"<p>This is a notification regarding your service item <strong>{item['subject']}</strong>.</p>"
        html_body += f"<p>Current status: <strong>{item['status']}</strong></p>"
        if item["resolution_note"]:
            html_body += f"<p>Resolution note: {item['resolution_note']}</p>"
            
        res = send_email(submitter_email, email_subject, html_body)
        conn.close()
        
        if res["success"]:
            return {"success": True, "message": f"Notification sent successfully to {submitter_email}"}
        else:
            return JSONResponse(status_code=500, content={"success": False, "error": res["error"]})
    except Exception:
        logger.exception("service item notify failed for item_id=%s", item_id)
        return JSONResponse(status_code=500, content={"success": False, "error": "notification failed (see server logs)"})

@app.get("/api/service/metrics")
async def get_service_metrics():
    try:
        db_path = _test_department_db_path()
        conn = db.connect(db_path)
        c = conn.cursor()
        
        # Calculate approval rate (approved suggestions / total suggestions)
        c.execute("SELECT COUNT(*) FROM service_items WHERE item_type = 'suggestion' AND status = 'approved'")
        approved_count = c.fetchone()[0]
        c.execute("SELECT COUNT(*) FROM service_items WHERE item_type = 'suggestion'")
        total_suggestions = c.fetchone()[0]
        
        approval_rate = (approved_count / total_suggestions) if total_suggestions > 0 else 0.0
        
        # Calculate avg resolution time in seconds
        c.execute("SELECT created_at, reviewed_at FROM service_items WHERE reviewed_at IS NOT NULL")
        times = []
        for row in c.fetchall():
            try:
                created = datetime.fromisoformat(row["created_at"])
                reviewed = datetime.fromisoformat(row["reviewed_at"])
                if created.tzinfo is None:
                    created = created.replace(tzinfo=timezone.utc)
                if reviewed.tzinfo is None:
                    reviewed = reviewed.replace(tzinfo=timezone.utc)
                times.append((reviewed - created).total_seconds())
            except Exception:
                pass
                
        avg_res_time = (sum(times) / len(times)) if times else 0.0
        
        # Calculate per-tester metrics
        c.execute("SELECT id, email, name FROM testers")
        testers = [dict(r) for r in c.fetchall()]
        
        tester_metrics = []
        for t in testers:
            email = t["email"]
            c.execute("SELECT COUNT(*) FROM service_items WHERE submitter_email = ?", (email,))
            sub_count = c.fetchone()[0]
            
            c.execute("SELECT COUNT(*) FROM service_items WHERE submitter_email = ? AND item_type = 'suggestion' AND status = 'approved'", (email,))
            t_approved = c.fetchone()[0]
            c.execute("SELECT COUNT(*) FROM service_items WHERE submitter_email = ? AND item_type = 'suggestion'", (email,))
            t_total_sug = c.fetchone()[0]
            t_app_rate = (t_approved / t_total_sug) if t_total_sug > 0 else 0.0
            
            churn_signal = False
            if sub_count >= 3:
                c.execute("SELECT MAX(event_at) FROM tester_events WHERE tester_id = ?", (t["id"],))
                last_event_at = c.fetchone()[0]
                if last_event_at:
                    try:
                        last_dt = datetime.fromisoformat(last_event_at)
                        if last_dt.tzinfo is None:
                            last_dt = last_dt.replace(tzinfo=timezone.utc)
                        current_dt = datetime.now(timezone.utc)
                        if (current_dt - last_dt).days >= 7:
                            churn_signal = True
                    except Exception:
                        pass
                        
            tester_metrics.append({
                "email": email,
                "name": t["name"],
                "submission_count": sub_count,
                "approval_rate": t_app_rate,
                "churn_signal": churn_signal
            })
            
        conn.close()
        return {
            "success": True,
            "metrics": {
                "approval_rate": approval_rate,
                "avg_resolution_time_seconds": avg_res_time,
                "testers": tester_metrics
            }
        }
    except Exception:
        logger.exception("service/metrics failed")
        return JSONResponse(status_code=500, content={"success": False, "error": "failed to load metrics (see server logs)"})

def _parse_db_timestamp(value):
    """ops_metrics.db's `timestamp` column comes back as a plain string in
    SQLite mode but a native datetime.datetime in Postgres mode
    (RealDictCursor's default) -- handle both rather than assume one, unlike
    the existing datetime.fromisoformat(x) call a few routes up this file,
    which would raise TypeError on a real datetime object."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    try:
        dt = datetime.fromisoformat(str(value))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _get_analytics_summary(recent_sample_limit: int = 5000):
    """Anonymous visitor-tracking summary (see the session-cookie + request
    logging in the top-of-file middleware). Total counts are fast SQL
    aggregates regardless of table size; the top-paths/recent-activity
    breakdown works from a bounded sample of the most recent events (their
    `metadata` is a JSON string parsed here in Python -- deliberately not a
    DB-side JSON extraction, since that syntax differs between SQLite and
    Postgres and this table is queried from both locally and in production)."""
    db_path = DATA_DIR / "ops_metrics.db"
    conn = db.connect(str(db_path))
    c = conn.cursor()

    c.execute("SELECT COUNT(*) AS n FROM anonymous_events")
    total_events = dict(c.fetchone())["n"]
    c.execute("SELECT COUNT(DISTINCT session_id) AS n FROM anonymous_events")
    unique_sessions = dict(c.fetchone())["n"]
    c.execute("SELECT MIN(timestamp) AS first_ts, MAX(timestamp) AS last_ts FROM anonymous_events")
    row = dict(c.fetchone())
    first_event = _parse_db_timestamp(row["first_ts"])
    last_event = _parse_db_timestamp(row["last_ts"])

    c.execute("SELECT session_id, event_type, metadata, timestamp FROM anonymous_events "
              "ORDER BY id DESC LIMIT ?", (recent_sample_limit,))
    recent = [dict(r) for r in c.fetchall()]
    conn.close()

    now = datetime.now(timezone.utc)
    path_counts: dict = {}
    sessions_24h = set()
    sessions_7d = set()
    events_24h = 0
    for r in recent:
        ts = _parse_db_timestamp(r["timestamp"])
        try:
            meta = json.loads(r["metadata"]) if r["metadata"] else {}
        except (ValueError, TypeError):
            meta = {}
        path = meta.get("path", "(unknown)")
        path_counts[path] = path_counts.get(path, 0) + 1
        if ts is not None:
            age = now - ts
            if age.total_seconds() <= 86400:
                events_24h += 1
                sessions_24h.add(r["session_id"])
            if age.total_seconds() <= 7 * 86400:
                sessions_7d.add(r["session_id"])

    top_paths = sorted(path_counts.items(), key=lambda kv: -kv[1])[:20]

    return {
        "total_events": total_events,
        "unique_sessions": unique_sessions,
        "first_event": first_event.isoformat() if first_event else None,
        "last_event": last_event.isoformat() if last_event else None,
        "sample_size": len(recent),
        "sample_is_full_table": len(recent) < recent_sample_limit,
        "events_last_24h": events_24h,
        "unique_sessions_last_24h": len(sessions_24h),
        "unique_sessions_last_7d": len(sessions_7d),
        "top_paths": [{"path": p, "count": n} for p, n in top_paths],
    }


@app.get("/api/analytics")
async def get_analytics():
    try:
        return {"success": True, "analytics": _get_analytics_summary()}
    except Exception:
        logger.exception("analytics summary failed")
        return JSONResponse(status_code=500, content={"success": False, "error": "failed to load analytics (see server logs)"})


@app.get("/analytics")
async def analytics_page_redirect():
    """Analytics got merged into the unified /admin dashboard (traffic +
    service queue in one place) -- this old URL just forwards there now."""
    return RedirectResponse(url="/admin")


@app.get("/admin", response_class=HTMLResponse)
async def admin_page(request: Request):
    """Unified admin dashboard: traffic analytics + the service queue
    (suggestions/disputes/Q&A questions/legal-review items) in one page,
    merging what used to be the separate /analytics page and the raw
    /api/service/queue JSON endpoint. Gated (unlike the old /analytics,
    which was public) since the queue surfaces real submitter emails and
    question text, not just aggregate path counts."""
    denied = _require_admin(request)
    if denied:
        return HTMLResponse("<h1>403</h1><p>Admin authorization required -- log in as an allowlisted admin.</p>",
                             status_code=403)
    try:
        a = _get_analytics_summary()
    except Exception:
        logger.exception("admin page: analytics summary failed")
        a = None

    if a:
        rows_html = "".join(
            f"<tr><td>{html.escape(p['path'])}</td><td>{p['count']:,}</td></tr>" for p in a["top_paths"]
        ) or "<tr><td colspan='2'>No data yet</td></tr>"
        sample_note = (
            "" if a["sample_is_full_table"]
            else f"<p class='sub'>Path breakdown is based on the {a['sample_size']:,} most recent events, not the full history.</p>"
        )
        analytics_html = f"""
  <p class="sub">Anonymous session-cookie tracking, captured since {html.escape(a['first_event'] or 'n/a')}. Last event: {html.escape(a['last_event'] or 'n/a')}.</p>
  <div class="stat-grid">
    <div class="stat"><div class="n">{a['total_events']:,}</div><div class="label">Total events (all time)</div></div>
    <div class="stat"><div class="n">{a['unique_sessions']:,}</div><div class="label">Unique sessions (all time)</div></div>
    <div class="stat"><div class="n">{a['events_last_24h']:,}</div><div class="label">Events, last 24h</div></div>
    <div class="stat"><div class="n">{a['unique_sessions_last_24h']:,}</div><div class="label">Unique sessions, last 24h</div></div>
    <div class="stat"><div class="n">{a['unique_sessions_last_7d']:,}</div><div class="label">Unique sessions, last 7d</div></div>
  </div>
  <h3>Top paths</h3>
  {sample_note}
  <table><thead><tr><th>Path</th><th>Requests</th></tr></thead><tbody>{rows_html}</tbody></table>"""
    else:
        analytics_html = "<p class='sub'>Analytics unavailable -- see server logs.</p>"

    page_html = f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Admin</title>
<style>
  * {{ box-sizing: border-box; margin: 0; padding: 0; }}
  body {{ font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif;
          background: #0d1117; color: #e6edf3; padding: 2rem 1rem; }}
  .container {{ max-width: 1100px; margin: 0 auto; }}
  h1 {{ font-size: 1.6rem; color: #58a6ff; margin-bottom: 0.25rem; }}
  h2 {{ font-size: 1.2rem; color: #c9d1d9; margin: 2.5rem 0 0.75rem; }}
  h3 {{ font-size: 1.1rem; color: #c9d1d9; margin: 1.5rem 0 0.5rem; }}
  p.sub {{ color: #8b949e; font-size: 0.85rem; margin-bottom: 1.5rem; }}
  .stat-grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(160px, 1fr));
                gap: 0.75rem; margin-bottom: 1rem; }}
  .stat {{ background: #161b22; border: 1px solid #30363d; border-radius: 8px; padding: 1rem; }}
  .stat .n {{ font-size: 1.6rem; font-weight: 600; color: #58a6ff; }}
  .stat .label {{ color: #8b949e; font-size: 0.8rem; margin-top: 0.25rem; }}
  table {{ width: 100%; border-collapse: collapse; background: #161b22; border: 1px solid #30363d;
           border-radius: 8px; overflow: hidden; }}
  th, td {{ text-align: left; padding: 0.5rem 0.9rem; border-bottom: 1px solid #21262d; font-size: 0.85rem;
            vertical-align: top; }}
  th {{ color: #8b949e; font-weight: 600; background: #1c2128; }}
  tr:last-child td {{ border-bottom: none; }}
  .truncate {{ max-width: 260px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }}
  .controls {{ display: flex; gap: 0.6rem; flex-wrap: wrap; align-items: center; margin-bottom: 0.75rem; }}
  select, button, input[type=text] {{ background: #161b22; color: #e6edf3; border: 1px solid #30363d;
            border-radius: 6px; padding: 0.4rem 0.6rem; font-size: 0.85rem; }}
  button {{ cursor: pointer; }}
  button:hover {{ border-color: #58a6ff; }}
  button.danger:hover {{ border-color: #f85149; }}
  .note-input {{ width: 130px; }}
  .actions {{ display: flex; gap: 0.3rem; flex-wrap: wrap; }}
  .badge {{ display: inline-block; padding: 0.1rem 0.5rem; border-radius: 10px; font-size: 0.75rem; }}
  .badge.new, .badge.needs_review {{ background: #3d2d00; color: #d29922; }}
  .badge.approved, .badge.resolved {{ background: #0d3320; color: #3fb950; }}
  .badge.rejected {{ background: #3d0d0d; color: #f85149; }}
  .badge.archived {{ background: #21262d; color: #8b949e; }}
  #queue-status {{ font-size: 0.8rem; color: #8b949e; margin-left: 0.5rem; }}
</style></head>
<body><div class="container">
  <h1>🛠️ Admin</h1>
  <p class="sub">Traffic analytics + the service queue (suggestions, disputes, Q&amp;A questions, legal review), in one place.</p>

  <h2>📊 Traffic Analytics</h2>
  {analytics_html}

  <h2>📋 Service Queue</h2>
  <div class="controls">
    <label>Status: <select id="q-status" onchange="loadQueue()">
      <option value="new" selected>new</option>
      <option value="needs_review">needs_review</option>
      <option value="approved">approved</option>
      <option value="rejected">rejected</option>
      <option value="resolved">resolved</option>
      <option value="archived">archived</option>
      <option value="">(any)</option>
    </select></label>
    <label>Type: <select id="q-type" onchange="loadQueue()">
      <option value="" selected>(any)</option>
      <option value="suggestion">suggestion</option>
      <option value="dispute">dispute</option>
      <option value="qa_question">qa_question</option>
      <option value="legal_review">legal_review</option>
      <option value="access_request">access_request</option>
    </select></label>
    <label>Limit: <select id="q-limit" onchange="loadQueue()">
      <option value="25">25</option>
      <option value="50" selected>50</option>
      <option value="100">100</option>
    </select></label>
    <button onclick="loadQueue()">Refresh</button>
    <span id="queue-status"></span>
  </div>
  <div style="overflow-x:auto;">
  <table><thead><tr>
    <th>ID</th><th>Type</th><th>Status</th><th>Subject / body</th><th>Submitter</th><th>Created</th><th>Resolution note</th><th>Actions</th>
  </tr></thead><tbody id="queue-body"><tr><td colspan="8">Loading...</td></tr></tbody></table>
  </div>
</div>
<script>
function esc(s) {{
  const d = document.createElement('div');
  d.textContent = (s === null || s === undefined) ? '' : String(s);
  return d.innerHTML;
}}
async function loadQueue() {{
  const status = document.getElementById('q-status').value;
  const type = document.getElementById('q-type').value;
  const limit = document.getElementById('q-limit').value;
  const statusEl = document.getElementById('queue-status');
  const body = document.getElementById('queue-body');
  statusEl.textContent = 'loading...';
  const params = new URLSearchParams({{limit}});
  if (status) params.set('status', status);
  if (type) params.set('item_type', type);
  try {{
    const res = await fetch('/api/service/queue?' + params.toString(), {{credentials: 'include'}});
    const d = await res.json();
    if (!d.success) {{ statusEl.textContent = 'error: ' + (d.error || 'failed'); return; }}
    const items = d.queue || [];
    statusEl.textContent = items.length + ' item(s)';
    if (!items.length) {{
      body.innerHTML = '<tr><td colspan="8">No items match this filter.</td></tr>';
      return;
    }}
    body.innerHTML = items.map(renderRow).join('');
  }} catch (e) {{
    statusEl.textContent = 'error: ' + e;
  }}
}}
function renderRow(item) {{
  const bodyText = (item.subject || '') + (item.body ? (' — ' + item.body) : '');
  const canReview = ['new', 'needs_review'].includes(item.status);
  const actions = canReview ? `
    <div class="actions">
      <input class="note-input" type="text" placeholder="note (optional)" id="note-${{item.id}}">
      <button onclick="doReview(${{item.id}}, 'approved')">Approve</button>
      <button class="danger" onclick="doReview(${{item.id}}, 'rejected')">Reject</button>
      <button onclick="doResolve(${{item.id}})">Resolve</button>
      <button onclick="doNotify(${{item.id}})">Notify</button>
    </div>` : `<div class="actions"><button onclick="doNotify(${{item.id}})">Notify</button></div>`;
  return `<tr>
    <td>${{item.id}}</td>
    <td>${{esc(item.item_type)}}</td>
    <td><span class="badge ${{esc(item.status)}}">${{esc(item.status)}}</span></td>
    <td class="truncate" title="${{esc(bodyText)}}">${{esc(bodyText)}}</td>
    <td>${{esc(item.submitter_email || '')}}</td>
    <td>${{esc((item.created_at || '').replace('T', ' ').slice(0, 16))}}</td>
    <td class="truncate" title="${{esc(item.resolution_note)}}">${{esc(item.resolution_note || '')}}</td>
    <td>${{actions}}</td>
  </tr>`;
}}
async function doReview(id, status) {{
  const note = document.getElementById('note-' + id)?.value || null;
  const d = await postJson(`/api/service/items/${{id}}/review`, {{status, note}});
  if (!d.success) return;  // keep the error visible -- a reload would overwrite it
  await loadQueue();
  setQueueStatus(d.message || `Item ${{id}} marked ${{status}}.`);  // says whether the approval email went
}}
async function doResolve(id) {{
  const note = document.getElementById('note-' + id)?.value || null;
  const d = await postJson(`/api/service/items/${{id}}/resolve`, {{resolution_note: note}});
  if (d.success) setQueueStatus(`Item ${{id}} resolved.`);
  loadQueue();
}}
async function doNotify(id) {{
  const d = await postJson(`/api/service/notify/${{id}}`, {{}});
  if (d.success) setQueueStatus(`Notified for item ${{id}}.`);
  loadQueue();
}}
function setQueueStatus(msg) {{
  const el = document.getElementById('queue-status');
  el.textContent = msg;
  el.style.color = '#3fb950';
  setTimeout(() => {{ el.style.color = ''; }}, 3000);
}}
async function postJson(url, body) {{
  const btns = document.querySelectorAll('#queue-body button');
  btns.forEach(b => b.disabled = true);
  document.getElementById('queue-status').textContent = 'working...';
  try {{
    const res = await fetch(url, {{method: 'POST', credentials: 'include',
      headers: {{'Content-Type': 'application/json'}}, body: JSON.stringify(body)}});
    const d = await res.json().catch(() => ({{success: false, error: `HTTP ${{res.status}} (non-JSON response)`}}));
    if (!d.success) {{
      const el = document.getElementById('queue-status');
      el.textContent = 'error: ' + (d.error || 'request failed');
      el.style.color = '#f85149';
    }}
    return d;
  }} catch (e) {{
    document.getElementById('queue-status').textContent = 'error: ' + e;
    return {{success: false, error: String(e)}};
  }} finally {{
    btns.forEach(b => b.disabled = false);
  }}
}}
loadQueue();
</script>
</body></html>"""
    return HTMLResponse(page_html, headers={"Cache-Control": "no-cache"})


@app.get("/", response_class=HTMLResponse)
async def index(request: Request):
    if _is_guest(request):
        if request.query_params.get("signin"):
            return RedirectResponse("/signin", status_code=302)
        return HTMLResponse(_hooconnex_guest_page(request), headers={"Cache-Control": "no-cache"})
    page = _hooconnex_page() if _is_hooconnex(request) else HTML_TEMPLATE
    return HTMLResponse(page, headers={"Cache-Control": "no-cache"})


def _hooconnex_guest_page(request: Request):
    """The hooconnex main page for a visitor who isn't signed in (2026-12-30):
    a guest banner with Sign in, members-only controls hidden, Turnstile for
    the bot check, and window.HC_GUEST for the page script."""
    page = _hooconnex_page()
    site_key = os.environ.get("TURNSTILE_SITE_KEY") or ""
    builder = _builder_email(request)
    builder_name = None
    if builder:
        try:
            builder_name = (_builder_row(builder) or {}).get("name")
        except Exception:
            logger.exception("builder name for page failed")
    # Builders (2026-12-31) also get My links; guests get the anonymous contact
    # check (#psi-section) without the members' "visible to other members" option.
    # builders see only their own links in My links: the other tools are members'
    hidden = "#suggest-btn, #qa-ask-box" + (", #mylinks-main .ml-card:not(#ml-card-links)" if builder
                                            else ", #mylinks-section, #import-visible-row")
    head = (f"<style>{hidden} {{ display: none !important; }}\n"
            "#guest-bar { background:#161b22; border:1px solid #1f6feb; border-radius:8px; padding:0.7rem 1rem;"
            " margin:0 0 1rem; font-size:0.9rem; color:#c9d1d9; }\n#guest-bar a { color:#58a6ff; }\n"
            ".build-cta { margin-top:10px; font-size:0.9rem; color:#c9d1d9; }\n.build-cta a { color:#58a6ff; }\n"
            "#human-check { margin: 1rem 0; }</style>\n"
            f"<script>window.HC_GUEST = true; window.HC_TS_KEY = {json.dumps(site_key)};"
            + (f" window.HC_BUILDER = true; window.HC_BUILDER_NAME = {json.dumps(builder_name or '')};" if builder else "")
            + "</script>\n")
    if site_key:
        head += '<script src="https://challenges.cloudflare.com/turnstile/v0/api.js?render=explicit" async defer></script>\n'
    if builder:
        bar = ('<div id="guest-bar">You&rsquo;re signed in as a builder'
               + (f" ({html.escape(builder_name)})" if builder_name else "")
               + '. <a href="#psi-section" onclick="hcGoContacts(); return false;">Check your contacts</a> and press '
               '&ldquo;+ Add me&rdquo; for people you know. Public figures and organizations show by name; other people '
               'appear as &ldquo;A private individual&rdquo;. <a href="#" onclick="hcBuilderSignOut(); return false;">Sign out</a></div>\n'
               '  <div id="crawlie-ticker">')
    else:
        bar = ('<div id="guest-bar">You&rsquo;re searching as a guest: public figures and organizations are shown by '
               'name, and other people appear as &ldquo;A private individual&rdquo;. '
               'Not finding your people? <a href="/builders">Become a builder</a>, or '
               '<a href="#psi-section" onclick="hcGoContacts(); return false;">start from your contacts</a>. '
               'Members: <a href="/signin">Sign in</a>.</div>\n'
               '  <div id="crawlie-ticker">')
    page = page.replace("</head>", head + "</head>", 1).replace('<div id="crawlie-ticker">', bar, 1)
    return _with_web_analytics(page, request)


_hooconnex_html = None


def _hooconnex_page():
    """The main page under the hooconnex name, with the subscription features
    (marked data-paid) hidden."""
    global _hooconnex_html
    if _hooconnex_html is None:
        page = HTML_TEMPLATE
        for old, new in (("<title>Network Pathfinder</title>", "<title>hooconnex</title>"),
                         ("<h1>🔗 Network Pathfinder</h1>", "<h1>🔗 hooconnex</h1>"),
                         ("sixdegrees.net &bull; built for research and discovery",
                          "hooconnex.com &bull; built for research and discovery"),
                         ("</head>", "<style>[data-paid] { display: none !important; }</style>\n</head>")):
            assert old in page, old
            page = page.replace(old, new, 1)
        _hooconnex_html = page
    return _hooconnex_html

@app.get("/faq", response_class=HTMLResponse)
async def faq_page():
    faq_path = Path(__file__).with_name("faq_v3.html")
    try:
        return HTMLResponse(faq_path.read_text(encoding="utf-8"))
    except Exception:
        logger.exception("faq page failed to load")
        return HTMLResponse("<h1>FAQ unavailable</h1>", status_code=500)

HTML_TEMPLATE = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Network Pathfinder</title>
<style>
  * { box-sizing: border-box; margin: 0; padding: 0; }
  body { font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif;
         background: #0d1117; color: #e6edf3; min-height: 100vh; display: flex;
         flex-direction: column; align-items: center; padding: 2rem 1rem; }
  .container { max-width: 700px; width: 100%; }
  h1 { font-size: 1.8rem; margin-bottom: 0.5rem; color: #58a6ff; }
  p.sub { color: #8b949e; margin-bottom: 1rem; font-size: 0.95rem; line-height: 1.5; }
  .hero-actions { display:flex; gap:10px; flex-wrap:wrap; margin-bottom: 1.25rem; }
  .hero-actions .secondary-btn { margin-top: 0; }
  .search-pair { background: #161b22; border: 1px solid #30363d; border-radius: 8px;
                  padding: 1.5rem; margin-bottom: 1.5rem; position: relative; }
  .search-pair h2 { font-size: 1rem; color: #c9d1d9; margin-bottom: 0.5rem; }
  .autocomplete-wrap { position: relative; }
  .autocomplete-wrap input {
    width: 100%; background: #0d1117; color: #e6edf3; border: 1px solid #30363d;
    border-radius: 6px; padding: 0.7rem 1rem; font-size: 1rem;
    outline: none; transition: border-color 0.2s; }
  .autocomplete-wrap input:focus { border-color: #58a6ff; }
  .autocomplete-wrap input::placeholder { color: #484f58; }
  .search-spinner { position: absolute; right: 1rem; top: 50%; margin-top: -0.45em; }
  .dropdown { display: none; position: absolute; top: 100%; left: 0; right: 0;
               background: #1c2128; border: 1px solid #30363d; border-top: none;
               border-radius: 0 0 6px 6px; max-height: 280px; overflow-y: auto;
               z-index: 100; }
  .dropdown.show { display: block; }
  .dropdown-item { position: relative; padding: 0.6rem 2.2rem 0.6rem 1rem; cursor: pointer; font-size: 0.9rem; }
  .dropdown-item:hover, .dropdown-item.highlighted { background: #30363d; }
  .dropdown-item .name { color: #e6edf3; }
  .dropdown-item .sub { color: #8b949e; font-size: 0.8rem; margin-left: 0.5rem; }
  .dropdown-item .alias { display: block; color: #8b949e; font-size: 0.75rem; margin-top: 0.15rem; }
  .dropdown-item .whois-btn { position: absolute; right: 6px; top: 50%; transform: translateY(-50%);
    color: #58a6ff; font-size: 1rem; line-height: 1; cursor: pointer; opacity: 0.55; padding: 4px 6px; }
  .dropdown-item .whois-btn:hover { opacity: 1; }
  #whois-modal { max-width: 460px; max-height: 82vh; overflow-y: auto; }
  #whois-modal .wi-hdr { font-weight: 600; color: #e6edf3; font-size: 1.05rem; }
  #whois-modal .wi-meta { color: #8b949e; font-size: 0.8rem; margin: 0.35rem 0 0.9rem; }
  #whois-modal .wi-alias { color: #8b949e; font-size: 0.8rem; margin-bottom: 0.9rem; }
  #whois-modal .wi-conn { display: flex; justify-content: space-between; gap: 0.75rem;
    padding: 0.35rem 0; border-top: 1px solid #21262d; font-size: 0.85rem; }
  #whois-modal .wi-conn:first-of-type { border-top: none; }
  #whois-modal .wi-conn .wi-rel { color: #8b949e; white-space: nowrap; font-size: 0.78rem; }
  #whois-modal .wi-conn .wi-org { color: #d29922; }
  #whois-modal .wi-sec { font-size: 0.72rem; text-transform: uppercase; letter-spacing: 0.05em;
    color: #6e7681; margin: 1rem 0 0.3rem; }
  #whois-modal .wi-news-btn { margin-top: 1rem; }
  #whois-modal .wi-news a { display: block; color: #58a6ff; font-size: 0.82rem; margin-top: 0.4rem; }
  #whois-modal .wi-pick { cursor: pointer; border-radius: 4px; padding-left: 0.4rem; padding-right: 0.4rem; }
  #whois-modal .wi-pick:hover, #whois-modal .wi-pick:focus { background: #1f6feb22; outline: none; }
  #whois-modal .wi-pick.wi-on { background: #1f6feb33; }
  .selected-tag .via { color: #8b949e; margin-left: 0.4rem; font-size: 0.82rem; }
  .selected-tag .which { margin-left: 0.6rem; color: #8b949e; font-size: 0.8rem; text-decoration: underline; cursor: pointer; }
  .selected-tag .which:hover { color: #58a6ff; }
  .namesake-hint { color: #8b949e; font-size: 0.82rem; margin: 0 0 0.8rem; text-align: left; }
  .namesake-hint a { color: #58a6ff; }
  .selected-tag { display: inline-flex; align-items: center; background: #1f6feb22;
                   border: 1px solid #1f6feb44; border-radius: 6px; padding: 0.4rem 0.8rem;
                   margin: 0.5rem 0; font-size: 0.9rem; color: #58a6ff; }
  .selected-tag .clear { margin-left: 0.5rem; cursor: pointer; color: #8b949e; font-size: 1rem; }
  .selected-tag .clear:hover { color: #f85149; }
  button { background: #238636; color: #fff; border: none; border-radius: 6px;
           padding: 0.7rem 1.5rem; font-size: 1rem; cursor: pointer;
           transition: background 0.2s; }
  button:hover:not(:disabled) { background: #2ea043; }
  button:disabled { opacity: 0.4; cursor: not-allowed; }
  .secondary-btn { background: #30363d; border: 1px solid #30363d; margin-top: 1rem; }
  .secondary-btn:hover { background: #484f58; border-color: #8b949e; }
  #results { margin-top: 1.5rem; }
  .path-result { background: #161b22; border: 1px solid #30363d; border-radius: 8px;
                  padding: 1.5rem; margin-bottom: 1rem; position: relative; }
  .path-result .length { color: #8b949e; font-size: 0.85rem; margin-bottom: 1rem; }
  .path-header { display: flex; align-items: center; gap: 0.75rem; margin-bottom: 0.75rem;
                 flex-wrap: wrap; }
  .path-rank { font-weight: 600; color: #e6edf3; font-size: 0.9rem; }
  .path-viability { font-size: 0.8rem; font-weight: 600; padding: 2px 8px;
                    border: 1px solid; border-radius: 12px; }
  .path-header .length { margin-bottom: 0; margin-left: auto; }
  .path-chain { display: flex; align-items: center; gap: 0.4rem; flex-wrap: wrap; }
  .step-rel small { color: #6e7681; font-weight: 600; }
  .path-note { color: #6e7681; font-size: 0.78rem; line-height: 1.5; margin-top: 0.5rem;
               padding: 0.75rem; background: #0d1117; border-radius: 6px; }
  .bmp-box { margin-top: 0.85rem; padding: 0.85rem; background: #0d1117;
             border: 1px solid #1f6feb44; border-radius: 8px; }
  .bmp-pitch { font-size: 0.85rem; color: #adbac7; line-height: 1.5; margin-bottom: 0.7rem; }
  .bmp-hero { display: flex; align-items: baseline; gap: 0.5rem; margin-bottom: 0.5rem; }
  .bmp-mult { font-size: 2.1rem; font-weight: 800; color: #3fb950; line-height: 1; }
  .bmp-mult-label { font-size: 0.95rem; font-weight: 600; color: #3fb950; }
  .bmp-sub { color: #6e7681; font-size: 0.8rem; }
  .bmp-btn { background: #1f6feb; color: #fff; border: none; border-radius: 6px;
             padding: 0.5rem 1rem; font-size: 0.9rem; font-weight: 600; cursor: pointer; }
  .bmp-btn:hover { background: #388bfd; }
  .bmp-steps { margin-top: 0.85rem; }
  .pb-title { font-weight: 700; color: #e6edf3; font-size: 0.95rem; margin-bottom: 0.4rem; }
  .pb-intro { font-size: 0.8rem; color: #8b949e; line-height: 1.5; margin-bottom: 0.8rem; }
  .pb-step { padding: 0.6rem 0.7rem; margin-bottom: 0.5rem; background: #161b22;
             border-left: 3px solid #1f6feb; border-radius: 4px; }
  .pb-step-h { font-size: 0.88rem; color: #e6edf3; line-height: 1.5; }
  .pb-num { display: inline-block; width: 1.4em; height: 1.4em; line-height: 1.4em;
            text-align: center; background: #1f6feb; color: #fff; border-radius: 50%;
            font-size: 0.78rem; font-weight: 700; margin-right: 0.35rem; }
  .pb-rel { font-size: 0.76rem; color: #6e7681; margin-top: 0.3rem; padding-left: 1.75em; }
  .pb-target { padding: 0.6rem 0.7rem; margin: 0.5rem 0; background: #12261a;
               border-radius: 4px; color: #3fb950; font-size: 0.9rem; }
  .pb-note { font-size: 0.78rem; color: #8b949e; line-height: 1.5; margin-top: 0.6rem;
             padding: 0.6rem; background: #161b22; border-radius: 4px; }
  .tip-prob { color: #3fb950; font-weight: 600; font-size: 0.95rem; margin: 6px 0; }
  .tip-calc { font-family: ui-monospace, monospace; font-size: 0.9rem; color: #e6edf3;
              background: #0d1117; border-radius: 6px; padding: 8px 10px; margin: 8px 0; }
  .tip-method-link { color: #58a6ff; font-size: 0.82rem; cursor: pointer; margin-top: 8px; }
  .tip-method-link:hover { text-decoration: underline; }
  .path-step { display: flex; align-items: center; gap: 0.5rem; margin: 0.5rem 0;
                flex-wrap: wrap; }
  .step-node { color: #e6edf3; font-weight: 500; cursor: pointer; }
  .step-node:hover { color: #58a6ff; }
  .step-arrow { color: #484f58; }
  .step-rel { color: #8b949e; font-size: 0.85rem; cursor: help;
               border-bottom: 1px dotted #484f58; padding-bottom: 1px; }
  .no-path { background: #161b22; border: 1px solid #30363d; border-radius: 8px;
              padding: 1.5rem; text-align: center; color: #8b949e; }
  .error-msg { background: #161b22; border: 1px solid #f8514944; border-radius: 8px;
                padding: 1rem; color: #f85149; }
  .tooltip { display: none; position: fixed; top: 50%; left: 50%; transform: translate(-50%, -50%);
              background: #1c2128; border: 1px solid #30363d; border-radius: 8px;
              padding: 1.5rem; max-width: 400px; z-index: 200; box-shadow: 0 8px 32px #00000066; }
  .tooltip.show { display: block; }
  .tooltip .close { float: right; cursor: pointer; color: #8b949e; font-size: 1.2rem; }
  .tooltip .tooltip-title { font-weight: 600; color: #e6edf3; margin-bottom: 0.5rem; }
  .tooltip .tooltip-desc { color: #8b949e; font-size: 0.9rem; line-height: 1.5; }
  .instructions { background: #161b22; border: 1px solid #30363d; border-radius: 8px;
                   padding: 1rem; margin-bottom: 1.5rem; font-size: 0.9rem; color: #8b949e; }
  .instructions strong { color: #58a6ff; }
  .psi-section { margin-top: 2rem; padding: 1.5rem; background: #161b22; border: 1px solid #30363d; border-radius: 8px; text-align: center; }
  .psi-section button { background: #1f6feb; color: #fff; border: none; border-radius: 6px; padding: 0.7rem 1.5rem; font-size: 1rem; cursor: pointer; }
  .psi-section button:hover { background: #388bfd; }
  .ml-card { border: 1px solid #30363d; border-radius: 6px; padding: 10px 12px; margin: 10px 0; text-align: left; }
  .ml-card-head { font-size: 0.85rem; color: #c9d1d9; margin-bottom: 4px; }
  .ml-result:empty { display: none; }
  .ml-result { margin-top: 8px; padding-top: 8px; border-top: 1px solid #21262d; }
  .ml-clear { float: right; margin-left: 8px; }
  .psi-note { color: #8b949e; font-size: 0.8rem; margin-top: 0.5rem; }
  .psi-result { display: inline-block; margin-left: 1rem; font-weight: 600; color: #3fb950; }
  .psi-result div { font-weight: 400; }
  .add-me-btn { background: transparent !important; color: #58a6ff !important; border: 1px solid #30363d !important;
                border-radius: 5px !important; padding: 0.1rem 0.5rem !important; font-size: 0.75rem !important;
                font-weight: 400; margin-left: 0.4rem; cursor: pointer; }
  .add-me-btn:hover { background: #1f6feb22 !important; }
  .add-me-btn:disabled { opacity: 0.5; cursor: default; }
  .psi-spinner { display: inline-block; width: 0.9em; height: 0.9em; border: 2px solid #30363d;
                 border-top-color: #58a6ff; border-radius: 50%; vertical-align: -0.15em;
                 margin-right: 0.4em; animation: psi-spin 0.7s linear infinite; }
  @keyframes psi-spin { to { transform: rotate(360deg); } }
  
  /* Modal system for User Submissions */
  .modal { display: none; position: fixed; top: 50%; left: 50%; transform: translate(-50%, -50%);
           background: #1c2128; border: 1px solid #30363d; border-radius: 8px;
           padding: 1.5rem; max-width: 500px; width: 90%; z-index: 250; box-shadow: 0 8px 32px #00000088; }
  .modal.show { display: block; }
  .modal-overlay { display: none; position: fixed; top: 0; left: 0; right: 0; bottom: 0;
                   background: rgba(0, 0, 0, 0.6); z-index: 240; }
  .modal-overlay.show { display: block; }
  .modal-title { font-weight: 600; color: #e6edf3; margin-bottom: 1rem; font-size: 1.1rem; }
  .modal-close { float: right; cursor: pointer; color: #8b949e; font-size: 1.2rem; }
  .form-group { margin-bottom: 1rem; text-align: left; }
  .form-group label { display: block; font-size: 0.85rem; color: #8b949e; margin-bottom: 0.3rem; }
  .form-group input, .form-group select, .form-group textarea {
    width: 100%; background: #0d1117; color: #e6edf3; border: 1px solid #30363d;
    border-radius: 6px; padding: 0.5rem 0.8rem; font-size: 0.9rem; outline: none; }
  .form-group input:focus, .form-group select:focus, .form-group textarea:focus { border-color: #58a6ff; }
  .modal-actions { display: flex; justify-content: flex-end; gap: 0.5rem; margin-top: 1.5rem; }
  
  /* Tabs UI for suggest link modal */
  .tabs { display: flex; border-bottom: 1px solid #30363d; margin-bottom: 1rem; }
  .tab { padding: 0.5rem 1rem; cursor: pointer; color: #8b949e; border-bottom: 2px solid transparent; font-size: 0.9rem; font-weight: 600; }
  .tab.active { color: #58a6ff; border-color: #58a6ff; }
  .tab-content { display: none; }
  .tab-content.active { display: block; }

  /* Homepage crawlie ticker */
  #crawlie-ticker { background: #161b22; border: 1px solid #30363d; border-radius: 6px;
                    padding: 0.6rem 1rem; margin: 0.75rem 0 1.25rem; font-size: 0.88rem;
                    color: #c9d1d9; min-height: 1.3em; }
  #crawlie-text { transition: opacity 0.4s ease; opacity: 1; }
  #crawlie-text.fading { opacity: 0; }

  #qa-ask-box { display: flex; flex-wrap: wrap; align-items: center; gap: 0.5rem;
                margin: 0 0 1.25rem; font-size: 0.85rem; color: #8b949e; }
  #qa-ask-label { flex: 0 0 auto; }
  #qa-ask-box input { background: #0d1117; color: #e6edf3; border: 1px solid #30363d;
                       border-radius: 6px; padding: 0.5rem 0.8rem; font-size: 0.9rem; outline: none; }
  #qa-ask-box input:focus { border-color: #58a6ff; }
  #qa-ask-input { flex: 1 1 260px; min-width: 200px; }
  #qa-ask-email { flex: 0 1 200px; min-width: 140px; }
  #qa-ask-status { flex: 1 1 100%; font-size: 0.8rem; }
  #qa-ask-status.ok { color: #3fb950; }
  #qa-ask-status.err { color: #f85149; }
</style>
</head>
<body>
<div class="container">
  <h1>🔗 Network Pathfinder</h1>
  <p class="sub">Explore <strong>7.4 million relationships</strong> among 3.4 million people and organizations, drawn from FEC campaign finance, SEC filings, IRS nonprofit filings, lobbying disclosures, court records, patents, GDELT news, Wikidata and released Epstein documents. Find hidden paths between any two people or organizations. <strong>An organization works as an end point too:</strong> put yourself as A and an organization such as the Gates Foundation as B to see who could introduce you to someone there, even if you don't know whom to ask. Start by entering any two people or organizations, compare the paths the system finds, then use Build My Path, Check My Contacts, and the FAQ to decide how to use the results.</p>

  <div id="crawlie-ticker"><span id="crawlie-text"></span></div>

  <div id="qa-ask-box" data-paid>
    <span id="qa-ask-label">Got a comparison or PageRank question of your own?</span>
    <input id="qa-ask-input" type="text" maxlength="500" placeholder="e.g. how does Elon Musk's PageRank compare to Bill Gates?">
    <input id="qa-ask-email" type="email" maxlength="200" placeholder="email (optional, to get the answer)">
    <button id="qa-ask-btn" class="secondary-btn" onclick="submitQaQuestion()">Ask</button>
    <span id="qa-ask-status"></span>
  </div>

  <div class="hero-actions">
    <button class="secondary-btn" onclick="window.location.href='/faq'">📘 FAQ / Start Here</button>
  </div>

  <div class="instructions">
    <strong>How to use:</strong><br>
    1. Click <strong>A</strong> and start typing a person's or organization's name — suggestions appear below<br>
    2. Click a name to select it<br>
    3. Do the same for <strong>B</strong>: another person, or an organization you want a way into<br>
    4. Click <strong>🔍 Find Path</strong> to see the connection
  </div>

  <div class="search-pair">
    <h2>A: person or organization</h2>
    <div class="autocomplete-wrap">
      <input id="src-input" type="text" placeholder="Type a person or organization…" autocomplete="off" spellcheck="false">
      <span class="search-spinner psi-spinner" id="src-search-spinner" style="display:none;"></span>
      <div id="src-dropdown" class="dropdown"></div>
    </div>
    <div id="src-selected"></div>
  </div>

  <div class="search-pair">
    <h2>B: person or organization</h2>
    <div class="autocomplete-wrap">
      <input id="tgt-input" type="text" placeholder="A person, or an organization like Gates Foundation…" autocomplete="off" spellcheck="false">
      <span class="search-spinner psi-spinner" id="tgt-search-spinner" style="display:none;"></span>
      <div id="tgt-dropdown" class="dropdown"></div>
    </div>
    <div id="tgt-selected"></div>
  </div>

  <div style="display: flex; gap: 10px; align-items: center; margin-top: 15px;">
    <button id="find-btn" onclick="findPath()" disabled>🔍 Find Path</button>
    <button id="suggest-btn" class="secondary-btn" style="margin-top: 0; padding: 0.7rem 1.5rem;" onclick="showSuggestModal()">➕ Suggest Link</button>
  </div>
  <label style="display:block; margin-top:10px; font-size:0.82rem; color:#8b949e; cursor:pointer;">
    <input type="checkbox" id="include-deceased" onchange="if(state.src.selected&&state.tgt.selected) findPath();" style="vertical-align:middle; margin-right:6px;">
    Include deceased people as go-betweens (off by default — the dead can&rsquo;t make introductions, but may reveal historical connections)
  </label>

  <div id="results" class="results"></div>
  
  <div class="psi-section" id="psi-section" style="display:none;">
    <div id="psi-guest-intro" style="display:none; text-align:left; margin-bottom:10px;">
      <h3 style="margin:0 0 4px;">Start from someone you know <a href="/builders" id="psi-builder-link" style="font-size:0.8rem;font-weight:400;color:#58a6ff;margin-left:6px;">or become a builder</a></h3>
      <div class="psi-note">Check your phone contacts or LinkedIn connections against the network. The check runs in your
      browser: your list is never uploaded and nothing is saved. Then pick a match to start your path from.</div>
    </div>
    <div style="display:flex; gap:10px; flex-wrap:wrap; align-items:center;">
      <button id="psi-btn">🔒 Check My Contacts</button>
      <button id="linkedin-btn" onclick="document.getElementById('linkedin-instructions').style.display='block'">💼 Check My LinkedIn Connections</button>
    </div>
    <span id="psi-loading" style="display:none;"></span>
    <span id="psi-result" style="display:none;"></span>
    <p class="psi-note" id="psi-note">Your contacts are hashed in your browser and never sent in plaintext.</p>
    <label class="psi-note" id="import-visible-row" style="display:block;"><input type="checkbox" id="import-visible" checked>
      Make the links I add from this list visible to other members (labelled self-reported; you or they can hide any of them)</label>
    <div id="linkedin-instructions" style="display:none;" class="psi-note">
      LinkedIn doesn't let apps read your connections directly, so this needs one export step on their side first (your connections are still hashed in your browser and never sent in plaintext):
      <ol style="margin:6px 0 6px 1.2rem; padding:0;">
        <li>On LinkedIn: <strong>Settings &amp; Privacy → Data privacy → Get a copy of your data</strong></li>
        <li>Choose <strong>"Connections"</strong> and request the archive — LinkedIn emails it to you, sometimes within minutes but it can take up to 24 hours</li>
        <li>Download it, unzip it, then come back and select <strong>Connections.csv</strong> below</li>
      </ol>
      <button class="secondary-btn" style="padding:0.4rem 0.9rem; font-size:0.85rem;" onclick="window.open('https://www.linkedin.com/mypreferences/d/download-my-data', '_blank')">Open LinkedIn data export ↗</button>
      <button class="secondary-btn" style="padding:0.4rem 0.9rem; font-size:0.85rem;" onclick="document.getElementById('linkedin-file').click()">I have Connections.csv — select it</button>
    </div>
    <input type="file" id="psi-file" accept=".vcf,.csv,.txt" style="display:none" onchange="doOPRF(this)">
    <input type="file" id="linkedin-file" accept=".csv" style="display:none" onchange="doLinkedInImport(this)">
  </div>

  <div class="psi-section" id="mylinks-section" style="display:none;">
    <h3 style="margin:0 0 4px;">My links <span style="font-size:0.75rem;color:#d29922;border:1px solid #d29922;border-radius:4px;padding:1px 6px;margin-left:6px;">Beta &mdash; free while we test; not a subscription</span></h3>
    <div id="mylinks-agree" style="display:none;" class="psi-note">
      Links you add are <strong>visible</strong> to other members by default, labelled &ldquo;self-reported&rdquo; with your
      name, because more links make the service more useful for everyone. You can make any link private, and the other
      person can hide a link about them.
      Before using this, please read and accept the <a href="/terms" target="_blank">user agreement</a>.
      <div style="margin-top:8px;"><button id="mylinks-accept-btn" onclick="myLinksAccept()">I have read and agree to the user agreement</button></div>
    </div>
    <div id="mylinks-main" style="display:none;text-align:left;">
      <div class="psi-note" style="margin:4px 0 6px;">
        These are the people you know who matched someone in our database. Links you add are <strong>visible</strong>
        to other members (labelled self-reported, with your name) unless you make them private; private links are used only
        in your own searches. The other person can always hide a link about them.
        <div id="ml-existing-ask" style="display:none;margin-top:6px;padding:6px 8px;border:1px solid #1f6feb;border-radius:6px;"></div>
      </div>
      <!-- each tool is a card with its own result and a Clear button (2026-10-20: results
           used to pile up below everything, with no way to finish a step) -->
      <div class="ml-card" id="ml-card-places" style="display:none;">
        <div class="ml-card-head"><strong>Where have you been?</strong> (new) Add places you've worked, studied, served on a
          board or belonged to, with your years. Like your links, these are <strong>private</strong>: only you see them and
          they're used only in your own searches. With years, you meet the people who were there at the same time.</div>
        <div style="display:flex;gap:6px;flex-wrap:wrap;align-items:center;margin:6px 0;">
          <input id="place-org" type="text" list="place-org-list" maxlength="300" placeholder="Organization or school" style="flex:2;min-width:200px;" oninput="placeSuggest()">
          <datalist id="place-org-list"></datalist>
          <input id="place-from" type="number" min="1930" max="2100" placeholder="From (year)" style="width:110px;">
          <input id="place-to" type="number" min="1930" max="2100" placeholder="To (year)" style="width:110px;">
          <button onclick="placeAdd()">Add</button>
        </div>
        <div id="place-msg" class="psi-note" style="margin:0;"></div>
        <div id="place-list" style="margin:4px 0;"></div>
        <div id="start-result" style="margin-top:8px;"></div>
      </div>
      <div class="ml-card" id="ml-card-links">
        <div class="ml-card-head"><strong>Your links</strong> <span id="mylinks-summary" class="psi-note" style="margin:0;"></span>
          <button class="add-me-btn" id="mylinks-toggle" onclick="myLinksToggle()">Show</button></div>
        <div id="mylinks-body" style="display:none;">
          <div id="mylinks-list" style="max-height:320px;overflow:auto;margin-top:4px;"></div>
          <div class="psi-note" style="margin-top:6px;"><a href="/api/my/links/export" id="mylinks-export">Download my links (CSV)</a></div>
        </div>
      </div>
      <div class="ml-card" data-paid>
        <div class="ml-card-head"><strong>Ask a question</strong> (new): ask in your own words about connections, your contacts, boards,
          lobbying or political money. Answers use only our records and your own links, which stay private to you.</div>
        <div style="display:flex;gap:8px;flex-wrap:wrap;align-items:center;margin:4px 0;">
          <input id="ask-q" type="text" maxlength="500" placeholder="e.g. Which of my contacts are closest to the Ford Foundation?" style="flex:1;min-width:220px;" onkeydown="if(event.key==='Enter')myAsk()">
          <button id="ask-btn" onclick="myAsk()">Ask</button>
        </div>
        <div class="psi-note" style="margin:0 0 4px;font-size:0.8rem;">Try:
          <a href="#" onclick="return askExample(this)">How do I reach Bill Gates?</a> &middot;
          <a href="#" onclick="return askExample(this)">Who do Warren Buffett and Bill Gates have in common?</a> &middot;
          <a href="#" onclick="return askExample(this)">Who are the biggest donors to Warnock for Georgia?</a> &middot;
          <a href="#" onclick="return askExample(this)">Who is on the General Motors board?</a>
        </div>
        <div id="ask-result" class="psi-note ml-result" data-input="ask-q" style="max-height:520px;overflow:auto;"></div>
      </div>
      <div class="ml-card">
        <div class="ml-card-head"><strong>Find my best route</strong>: type anyone in the database. We find which of your contacts is
          closest to them and show the route &mdash; <em>You &rarr; your contact &rarr; &hellip; &rarr; them</em> &mdash;
          plus up to two alternatives through other contacts.</div>
        <div style="display:flex;gap:8px;flex-wrap:wrap;align-items:center;margin:6px 0;">
          <input id="reach-target" type="text" placeholder="How do I reach&hellip; (a person or organization)" style="flex:1;min-width:220px;" onkeydown="if(event.key==='Enter')myReach()">
          <button onclick="myReach()">Find my best route</button>
        </div>
        <div id="reach-result" class="psi-note ml-result" data-input="reach-target"></div>
      </div>
      <div class="ml-card">
        <div class="ml-card-head"><strong>Which worlds do your links reach?</strong> (new): the network falls on its own
          into a few hundred worlds, groups of people linked far more to each other than to anyone outside. Links that
          reach several worlds open doors that a bigger network inside one world does not.</div>
        <button onclick="myWorlds()" style="margin:6px 0;">Show my worlds</button>
        <div id="worlds-result" class="psi-note"></div>
      </div>
      <div class="ml-card" data-paid>
        <div class="ml-card-head"><strong>Explore records</strong> (preview): the details behind links &mdash; donors and amounts, PAC money,
          campaign vendors, boards and officers, lobbying. Donations and roles of a <em>person</em> are shown only for
          verified public figures.</div>
        <div style="display:flex;gap:8px;flex-wrap:wrap;align-items:center;margin:4px 0;">
          <select id="detail-kind">
            <option value="donors">Biggest donors to&hellip;</option>
            <option value="donations">Where donations went from&hellip;</option>
            <option value="leadership">Board &amp; officers of&hellip;</option>
            <option value="lobbying">Lobbying by / for&hellip;</option>
            <option value="trades">Insider stock trades at / by&hellip;</option>
            <option value="pac">PAC money of&hellip;</option>
            <option value="vendors">Campaign vendors of&hellip;</option>
          </select>
          <input id="detail-name" type="text" placeholder="A committee, candidate, organization or public figure" style="flex:1;min-width:220px;" onkeydown="if(event.key==='Enter')myDetail()">
          <button onclick="myDetail()">Look up</button>
        </div>
        <div id="detail-result" class="psi-note ml-result" data-input="detail-name" style="max-height:420px;overflow:auto;"></div>
      </div>
    </div>
  </div>

  <div class="footer-meta" style="margin-top: 2rem; border-top: 1px solid #30363d; padding-top: 1.5rem; text-align: center;">
    <div style="display:flex; gap:10px; justify-content:center; flex-wrap:wrap;">
      <button class="secondary-btn" onclick="window.open('https://docs.google.com/forms/d/e/1FAIpQLSfOR_ydz782hR27PzVrQ_xhqjl0k_ek_49c8RSuFTfp7ciP_A/viewform?usp=sf_link', '_blank')">💬 Give Feedback</button>
    </div>
    <p style="font-size: 0.8rem; color: #8b949e; margin-top: 1rem;">sixdegrees.net &bull; built for research and discovery</p>
  </div>
  
  <div id="tooltip" class="tooltip" onclick="hideTooltip()">
    <span class="close" onclick="hideTooltip()">✕</span>
    <div id="tooltip-content"></div>
  </div>

  <!-- Modal Overlay -->
  <div id="modal-overlay" class="modal-overlay" onclick="closeAllModals()"></div>

  <!-- Suggest Connection Modal -->
  <div id="suggest-modal" class="modal" style="max-width: 550px;">
    <span class="modal-close" onclick="closeAllModals()">✕</span>
    <div class="modal-title">➕ Suggest a New Connection</div>
    
    <div class="tabs">
      <div id="tab-ai" class="tab active" onclick="switchSuggestTab('ai')">🤖 Paste AI Proof (Recommended)</div>
      <div id="tab-manual" class="tab" onclick="switchSuggestTab('manual')">📝 Manual Entry</div>
    </div>
    
    <!-- Tab A: AI Extraction -->
    <div id="content-ai" class="tab-content active">
      <form id="suggest-ai-form" onsubmit="analyzeAIProof(event)">
        <div class="form-group">
          <label for="sug-ai-text">Paste Copilot, ChatGPT, or Claude conversation proof</label>
          <textarea id="sug-ai-text" required rows="6" placeholder="Paste the full chat output or proof text here. e.g. 'Louis R. Cohen is married to Bonnie R. Cohen, as verified in her Senate questionnaire...'"></textarea>
        </div>
        <button type="submit" id="ai-analyze-btn" style="width:100%; background:#1f6feb;">⚡ Analyze Proof with AI</button>
      </form>
      
      <!-- AI Parsed Results (Hidden by default, shown after API extracts) -->
      <div id="ai-parsed-results" style="display:none; margin-top:1.5rem; border-top:1px dashed #30363d; padding-top:1rem;">
        <div style="font-size:0.85rem; font-weight:600; color:#58a6ff; margin-bottom:0.8rem;">✓ Successfully Extracted (Review & edit below if needed):</div>
        <form id="suggest-form" onsubmit="submitSuggestion(event)">
          <div style="display:grid; grid-template-columns:1fr 1fr; gap:10px;">
            <div class="form-group">
              <label for="sug-subject">Person A (Subject)</label>
              <input type="text" id="sug-subject" required>
            </div>
            <div class="form-group">
              <label for="sug-object">Person B (Object)</label>
              <input type="text" id="sug-object" required>
            </div>
          </div>
          <div class="form-group">
            <label for="sug-predicate">Relationship (Predicate)</label>
            <select id="sug-predicate" required>
              <option value="FAMILY">Family / Spouse</option>
              <option value="FRIEND">Friend / Social</option>
              <option value="EMPLOYMENT">Employment</option>
              <option value="CO_DIRECTOR">Co-Director (Board)</option>
              <option value="CO_OFFICER">Co-Officer (Corporate)</option>
              <option value="CO_EXECUTIVE">Co-Executive</option>
              <option value="MEMBERSHIP">Shared Membership / Affiliation</option>
              <option value="ADVISORY">Advisory / Trustee</option>
              <option value="DONATION">Political Donation</option>
              <option value="LOBBYING">Lobbying</option>
              <option value="TRAVEL_MET">Travel or Documented Meeting</option>
              <option value="PUBLIC_OFFICE">Held Public Office</option>
            </select>
          </div>
          <div class="form-group">
            <label for="sug-source-name">Source Name</label>
            <input type="text" id="sug-source-name" required>
          </div>
          <div class="form-group">
            <label for="sug-source-url">Source URL (Verification Link)</label>
            <input type="url" id="sug-source-url">
          </div>
          <div class="form-group">
            <label for="sug-snippet">Supporting Snippet / Quote</label>
            <textarea id="sug-snippet" required rows="2"></textarea>
          </div>
          <div class="form-group">
            <label for="sug-email">Your Email (Optional)</label>
            <input type="email" id="sug-email" placeholder="you@example.com">
          </div>
          <div class="modal-actions">
            <button type="button" class="secondary-btn" style="margin-top:0;" onclick="closeAllModals()">Cancel</button>
            <button type="submit" id="sug-submit-btn">Submit Structured Connection</button>
          </div>
        </form>
      </div>
    </div>
    
    <!-- Tab B: Manual Entry -->
    <div id="content-manual" class="tab-content">
      <form id="suggest-manual-form" onsubmit="submitManualSuggestion(event)">
        <div style="display:grid; grid-template-columns:1fr 1fr; gap:10px;">
          <div class="form-group">
            <label for="sug-manual-subject">Person A (Subject)</label>
            <input type="text" id="sug-manual-subject" required placeholder="e.g. Bonnie R. Cohen">
          </div>
          <div class="form-group">
            <label for="sug-manual-object">Person B (Object)</label>
            <input type="text" id="sug-manual-object" required placeholder="e.g. Louis R. Cohen">
          </div>
        </div>
        <div class="form-group">
          <label for="sug-manual-predicate">Relationship (Predicate)</label>
          <select id="sug-manual-predicate" required>
            <option value="" disabled selected>Select relationship type...</option>
            <option value="FAMILY">Family / Spouse</option>
            <option value="FRIEND">Friend / Social</option>
            <option value="EMPLOYMENT">Employment</option>
            <option value="CO_DIRECTOR">Co-Director (Board)</option>
            <option value="CO_OFFICER">Co-Officer (Corporate)</option>
            <option value="CO_EXECUTIVE">Co-Executive</option>
            <option value="MEMBERSHIP">Shared Membership / Affiliation</option>
            <option value="ADVISORY">Advisory / Trustee</option>
            <option value="DONATION">Political Donation</option>
            <option value="LOBBYING">Lobbying</option>
            <option value="TRAVEL_MET">Travel or Documented Meeting</option>
            <option value="PUBLIC_OFFICE">Held Public Office</option>
          </select>
        </div>
        <div class="form-group">
          <label for="sug-manual-source-name">Source Name</label>
          <input type="text" id="sug-manual-source-name" required placeholder="e.g. Senate Confirmation Document">
        </div>
        <div class="form-group">
          <label for="sug-manual-source-url">Source URL (Verification Link)</label>
          <input type="url" id="sug-manual-source-url" required placeholder="https://example.com/proof">
        </div>
        <div class="form-group">
          <label for="sug-manual-snippet">Supporting Snippet / Quote</label>
          <textarea id="sug-manual-snippet" required rows="2" placeholder="Exact quote proving the relationship..."></textarea>
        </div>
        <div class="form-group">
          <label for="sug-manual-email">Your Email (Optional)</label>
          <input type="email" id="sug-manual-email" placeholder="you@example.com">
        </div>
        <div class="modal-actions">
          <button type="button" class="secondary-btn" style="margin-top:0;" onclick="closeAllModals()">Cancel</button>
          <button type="submit" id="sug-manual-submit-btn">Submit Connection</button>
        </div>
      </form>
    </div>
  </div>

  <!-- Dispute Connection Modal -->
  <div id="dispute-modal" class="modal">
    <span class="modal-close" onclick="closeAllModals()">✕</span>
    <div class="modal-title">⚠️ Dispute or Correct a Link</div>
    <form id="dispute-form" onsubmit="submitDispute(event)">
      <input type="hidden" id="disp-edge-key">
      <div class="form-group">
        <label>Disputing Link:</label>
        <div id="disp-edge-display" style="font-weight:600; font-size:0.95rem; color:#58a6ff; padding: 0.3rem 0;"></div>
      </div>
      <div class="form-group">
        <label for="disp-reason">Why is this connection incorrect or misleading?</label>
        <textarea id="disp-reason" required rows="4" placeholder="Explain the error (e.g. namesakes conflated, outdated role, wrong citation)..."></textarea>
      </div>
      <div class="form-group">
        <label for="disp-source-url">Corrective Source URL (Optional verification link)</label>
        <input type="url" id="disp-source-url" placeholder="https://example.com/proof">
      </div>
      <div class="form-group">
        <label for="disp-email">Your Email (Optional, used for notification only)</label>
        <input type="email" id="disp-email" placeholder="you@example.com">
      </div>
      <div class="modal-actions">
        <button type="button" class="secondary-btn" style="margin-top:0;" onclick="closeAllModals()">Cancel</button>
        <button type="submit" id="disp-submit-btn" style="background:#d1242f;">Submit Dispute</button>
      </div>
    </form>
  </div>

  <!-- Identity / "Who is this?" Modal -->
  <div id="whois-modal" class="modal" role="dialog" aria-modal="true" aria-label="Identity card">
    <span class="modal-close" id="whois-close-btn" role="button" tabindex="0"
      onclick="closeWhoisModal()"
      onkeydown="if(event.key==='Enter'||event.key===' '){event.preventDefault();closeWhoisModal();}">✕</span>
    <div id="whois-body">Loading…</div>
  </div>
</div>

<script src="/contact-psi.js"></script>
<script>
// via: the one connection that says WHICH person a shared name means
// ("Mark Peters" at NYC Dept of Investigation, not the union officer) --
// see _find_path_igraph()'s src_via/tgt_via.
const state = { src: { selected: null, via: null, viaLabel: null }, tgt: { selected: null, via: null, viaLabel: null },
                exclude: [] };  // go-betweens the user ruled out ("not this one?"), cleared when an endpoint changes
window.excludeNode = function(name) {
  if (state.exclude.indexOf(name) < 0 && state.exclude.length < 10) state.exclude.push(name);
  findPath();
};
window.unexcludeNode = function(i) { state.exclude.splice(i, 1); findPath(); };
function excludedNote() {
  if (!state.exclude.length) return '';
  return '<div class="path-note" style="margin:0 0 10px 0;">Avoiding: ' + state.exclude.map((n, i) =>
    '<strong>' + escHtml(n) + '</strong> <a href="#" onclick="unexcludeNode(' + i + '); return false;" style="color:#58a6ff;" title="Allow again">(allow)</a>'
  ).join(', ') + '</div>';
}
let _pathGen = 0;  // guards against a slow narrative fetch from a stale search landing after a newer one
let searchTimeout = null;

// The server picks the 50 best matches; the dropdown shows an exact match of
// what was typed first, then the rest A-Z, so someone unsure of a spelling
// can scan for the name (beta tester request, 2026-11-21).
function sortForScanning(items, typed) {
  if (!Array.isArray(items)) return [];
  const norm = s => (s || '').toLowerCase().replace(/[.,;]/g, ' ').replace(/\s+/g, ' ').trim();
  const t = norm(typed);
  const name = it => it.name || it.canonical || '';
  const exact = it => norm(name(it)) === t || norm(it.canonical) === t;
  return items.map((it, i) => [it, i]).sort((a, b) => {
    const ea = exact(a[0]), eb = exact(b[0]);
    if (ea !== eb) return ea ? -1 : 1;
    if (ea) return a[1] - b[1];           // several exact matches keep the server's order
    return name(a[0]).localeCompare(name(b[0]), undefined, { sensitivity: 'base' }) || a[1] - b[1];
  }).map(x => x[0]);
}

['src', 'tgt'].forEach(prefix => {
  const input = document.getElementById(prefix + '-input');
  const dropdown = document.getElementById(prefix + '-dropdown');
  const spinner = document.getElementById(prefix + '-search-spinner');
  let highlightedIdx = -1;
  let currentResults = [];
  let searchGen = 0;  // guards against an earlier, slower query's response landing after a later one's and clobbering the dropdown with stale results
  const searchSid = prefix + Math.random().toString(36).slice(2, 12);

  input.addEventListener('input', function() {
    const val = this.value.trim();
    state[prefix].selected = null;
    state[prefix].fromContacts = false;
    updateSelected(prefix);
    updateButton();
    clearTimeout(searchTimeout);
    spinner.style.display = 'none';
    if (val.length < 2) { dropdown.classList.remove('show'); currentResults = []; searchGen++; return; }
    const myGen = ++searchGen;
    searchTimeout = setTimeout(async () => {
      // Shown once the debounce pause fires (not on every keystroke) so it
      // doesn't flicker while actively typing -- only once we're actually
      // waiting on the server.
      spinner.style.display = 'inline-block';
      try {
        // sid + seq let the server skip queries a newer keystroke replaced
        const res = await fetch('/api/search?q=' + encodeURIComponent(val) + '&sid=' + searchSid + '&seq=' + myGen);
        const data = await res.json();
        if (myGen !== searchGen) return;  // a newer keystroke already started a different query
        spinner.style.display = 'none';
        currentResults = sortForScanning(data, val);
        highlightedIdx = -1;
        renderDropdown(prefix, currentResults);
      } catch(e) {
        if (myGen === searchGen) spinner.style.display = 'none';
        console.error('Search failed:', e);
      }
    }, 250);
  });

  input.addEventListener('keydown', function(e) {
    if (e.key === 'ArrowDown') {
      e.preventDefault();
      highlightedIdx = Math.min(highlightedIdx + 1, currentResults.length - 1);
      highlightItem(prefix, highlightedIdx);
    } else if (e.key === 'ArrowUp') {
      e.preventDefault();
      highlightedIdx = Math.max(highlightedIdx - 1, -1);
      highlightItem(prefix, highlightedIdx);
    } else if (e.key === 'Enter') {
      e.preventDefault();
      if (highlightedIdx >= 0 && highlightedIdx < currentResults.length)
        selectItem(prefix, highlightedIdx);
      else if (currentResults.length === 1)
        selectItem(prefix, 0);
    } else if (e.key === 'Escape') {
      dropdown.classList.remove('show');
    }
  });

  input.addEventListener('blur', function() {
    setTimeout(() => dropdown.classList.remove('show'), 200);
  });

  input.addEventListener('focus', function() {
    if (currentResults.length > 0) dropdown.classList.add('show');
  });

  function renderDropdown(prefix, items) {
    const dd = document.getElementById(prefix + '-dropdown');
    const val = document.getElementById(prefix + '-input').value.trim();
    if (!items || items.length === 0) {
      if (val.length >= 2) {
        dd.innerHTML = '<div class="dropdown-item" style="color:#8b949e;cursor:default;">No match found</div>'
          + (window.HC_GUEST
             ? '<div class="dropdown-item" style="color:#8b949e;cursor:default;font-size:0.85rem;">Without an account, only public '
               + 'figures and organizations are searchable. Not finding who you want? '
               + '<a href="/builders" onmousedown="location.href=\'/builders\'" style="color:#58a6ff;">Become a builder</a> or '
               + '<a href="#psi-section" onmousedown="hcGoContacts()" style="color:#58a6ff;">start from your contacts</a>.</div>'
             : '');
        dd.classList.add('show');
      } else {
        dd.classList.remove('show');
      }
      return;
    }
    dd.innerHTML = items.map((item, i) => {
      let aliasHtml = '';
      const displayName = item.name || item.canonical;
      const sciBadge = item.sci ? ' <span style="font-size:0.75rem; color:#58a6ff; background:#1f6feb22; padding:1px 5px; border-radius:10px; margin-left:5px; font-weight:600;" title="Social Capital Index (percentile rank)">' + item.sci + '</span>' : '';
      if (item.aliases && item.aliases.length > 0)
        aliasHtml = '<span class="alias">also: ' + escHtml(item.aliases.join(', ')) + '</span>';
      // Disambiguation aid for common names (e.g. many different "Cohen"s):
      // raw connection count reads more concretely at a glance than the SCI
      // percentile alone -- "2 connections" vs "497 connections" is more
      // immediately meaningful than "48" vs "100".
      const degreeBadge = item.degree
        ? '<span class="sub">' + item.degree + ' connection' + (item.degree === 1 ? '' : 's') + '</span>'
        : '';
      return '<div class="dropdown-item" data-index="' + i + '" data-name="' + escHtml(displayName) + '"'
        + ' onmousedown="selectItem(\'' + prefix + '\', ' + i + ')"'
        + ' onmouseover="highlightIdx(\'' + prefix + '\', ' + i + ')">'
        + '<span class="name">' + escHtml(displayName) + sciBadge + '</span>'
        + degreeBadge
        + aliasHtml
        + '<span class="whois-btn" title="Who is this? Show connections" tabindex="0" role="button"'
        + ' onmousedown="event.stopPropagation();event.preventDefault();showWhois(\'' + prefix + '\',' + i + ')"'
        + ' onkeydown="if(event.key===\'Enter\'||event.key===\' \'){event.preventDefault();event.stopPropagation();showWhois(\'' + prefix + '\',' + i + ')}">&#9432;</span>'
        + '</div>';
    }).join('');
    dd.classList.add('show');
  }

  window['highlightIdx'] = function(prefix, idx) {
    highlightedIdx = idx;
    highlightItem(prefix, idx);
  };

  function highlightItem(prefix, idx) {
    const dd = document.getElementById(prefix + '-dropdown');
    dd.querySelectorAll('.dropdown-item').forEach((el, i) => {
      el.classList.toggle('highlighted', i === idx);
    });
  }
});

window.selectItem = function(prefix, idx) {
  const dd = document.getElementById(prefix + '-dropdown');
  const items = dd.querySelectorAll('.dropdown-item');
  if (idx < 0 || idx >= items.length) return;
  const name = items[idx].getAttribute('data-name') || items[idx].querySelector('.name').childNodes[0].textContent.trim();
  state[prefix].selected = name;
  state[prefix].via = state[prefix].viaLabel = null;
  state.exclude = [];
  document.getElementById(prefix + '-input').value = name;
  dd.classList.remove('show');
  updateSelected(prefix);
  updateButton();
};

function updateSelected(prefix) {
  const el = document.getElementById(prefix + '-selected');
  if (state[prefix].selected) {
    const via = state[prefix].viaLabel;
    el.innerHTML = '<div class="selected-tag">'
      + escHtml(state[prefix].selected)
      + (via ? '<span class="via">· via ' + escHtml(via) + '</span>' : '')
      + '<span class="which" role="button" tabindex="0" title="Several people can share a name -- pick yours by one of their connections"'
      + ' onclick="openWhichOne(\'' + prefix + '\')" onkeydown="if(event.key===\'Enter\'){openWhichOne(\'' + prefix + '\');}">'
      + (via ? 'change' : 'which one?') + '</span>'
      + ' <span class="clear" onclick="clearSelection(\'' + prefix + '\')">✕</span></div>';
  } else {
    el.innerHTML = '';
  }
}

window.clearSelection = function(prefix) {
  state[prefix].selected = null;
  state[prefix].via = state[prefix].viaLabel = null;
  state.exclude = [];
  document.getElementById(prefix + '-input').value = '';
  document.getElementById(prefix + '-selected').innerHTML = '';
  updateButton();
};

function updateButton() {
  document.getElementById('find-btn').disabled = !(state.src.selected && state.tgt.selected);
}

async function findPath() {
  if (!state.src.selected || !state.tgt.selected) return;
  const myGen = ++_pathGen;
  const btn = document.getElementById('find-btn');
  btn.disabled = true;
  btn.textContent = '⏳ Searching...';
  document.getElementById('results').innerHTML = '';
  try {
    const incDec = !!(document.getElementById('include-deceased') && document.getElementById('include-deceased').checked);
    const params = new URLSearchParams({ src_name: state.src.selected, tgt_name: state.tgt.selected });
    if (incDec) params.set('include_deceased', 'true');
    if (state.src.via) params.set('src_via', state.src.via);
    if (state.tgt.via) params.set('tgt_via', state.tgt.via);
    state.exclude.forEach(n => params.append('exclude', n));
    const res = await fetch('/api/path?' + params.toString(), {
      headers: { 'Accept': 'application/json' }
    });
    const data = await res.json();
    let html = '';
    if (data.error === 'human_check' && window.HC_GUEST) {
      // guests pass a one-time bot check (Turnstile), then the search reruns
      btn.disabled = false;
      btn.textContent = '🔍 Find Path';
      if (await hcHumanCheck()) findPath();
      return;
    }
    if (data.error === 'warming_up') {
      state._warmupRetries = (state._warmupRetries || 0) + 1;
      if (state._warmupRetries <= 20) {
        document.getElementById('results').innerHTML = '<div class="no-path">⏳ Still starting up, retrying…</div>';
        btn.textContent = '⏳ Warming up...';
        setTimeout(findPath, 3000);
        return;
      }
      document.getElementById('results').innerHTML = '<div class="error-msg">Taking longer than expected to start up — please retry in a bit.</div>';
      btn.disabled = false;
      btn.textContent = '🔍 Find Path';
      return;
    }
    state._warmupRetries = 0;
    if (data.error === 'graph_unavailable') {
      html = '<div class="error-msg">Path search is temporarily unavailable. Please try again later.</div>';
    } else if (data.error) {
      html = '<div class="error-msg">' + escHtml(data.error) + '</div>' + (data.build_cta ? HC_BUILD_CTA : '');
    } else if (!data.paths || data.paths.length === 0) {
      html = '<div class="no-path">No ' + (incDec ? '' : 'living ') + 'path found between <strong>' + escHtml(state.src.selected) + '</strong> and <strong>' + escHtml(state.tgt.selected) + '</strong>';
      ['src', 'tgt'].forEach(pf => {
        if (state[pf].via) html += '<div style="margin-top:8px;font-size:0.85rem;">Only paths through ' + escHtml(state[pf].viaLabel)
          + ' were allowed for ' + escHtml(state[pf].selected) + '. <a href="#" onclick="setVia(\'' + pf + '\', -1); return false;" style="color:#58a6ff;">Allow any ' + escHtml(state[pf].selected) + '</a></div>';
      });
      if (!incDec && data.deceased_excluded > 0) {
        html += '<div style="margin-top:8px;font-size:0.85rem;">' + data.deceased_excluded + ' deceased ' + (data.deceased_excluded===1?'person was':'people were') + ' excluded as possible go-betweens. <a href="#" onclick="document.getElementById(\'include-deceased\').checked=true; findPath(); return false;" style="color:#58a6ff;">Include deceased intermediaries</a> to see historical connections.</div>';
      }
      if (state.exclude.length) html += '<div style="margin-top:8px;font-size:0.85rem;">' + excludedNote() + '</div>';
      html += HC_BUILD_CTA + '</div>';
      document.getElementById('results').innerHTML = html;
      // No connection anywhere in the scored graph -- last-resort check
      // against live news coverage (see /api/path/fallback). A cached
      // result (from an earlier lookup of this exact pair) renders
      // instantly with no extra round-trip; otherwise fetch live.
      if (data.fallback_cached && data.fallback_cached.found) {
        // Cached positive -- render immediately, no extra round-trip.
        renderFallbackCard(data.fallback_cached, state.src.selected, state.tgt.selected);
      } else if (!data.fallback_cached && data.src_found && data.tgt_found && !window.HC_GUEST) {
        // No cache entry yet (cached negatives render nothing -- we already
        // confirmed there's no connection, the "no path found" message above covers it).
        fetchFallback(state.src.selected, state.tgt.selected, myGen);
      }
      btn.disabled = false;
      btn.textContent = '🔍 Find Path';
      return;
    } else {
      if (data.narrative) {
        html += '<div class="narrative-briefing" style="background:#161b22; border:1px solid #30363d; border-left:4px solid #58a6ff; border-radius:8px; padding:1.2rem; margin-bottom:1.5rem; text-align:left;">';
        html += '  <div style="font-weight:700; color:#58a6ff; font-size:0.95rem; margin-bottom:0.6rem; display:flex; align-items:center; gap:6px;">';
        html += '    <span>📋 Executive Summary (AI GraphRAG Briefing)</span>';
        html += '  </div>';
        html += '  <div style="font-size:0.9rem; color:#c9d1d9; line-height:1.6; font-style:normal;">' + escHtml(data.narrative) + '</div>';
        html += '</div>';
      }
      html += namesakeHint(data.paths[0], data);
      html += excludedNote();
      data.paths.forEach((p, idx) => {
        const bandColors = {Strong:'#3fb950', Plausible:'#d29922', Weak:'#db6d28', Tenuous:'#8b949e'};
        const bc = bandColors[p.band] || '#8b949e';
        html += '<div class="path-result">';
        html += '<div class="path-header">';
        html += '<span class="path-rank">' + (idx === 0 ? 'Best path' : 'Alternate ' + idx) + '</span>';
        const vid = 'via' + Math.random().toString(36).slice(2);
        html += '<span class="path-viability" id="' + vid + '" style="color:' + bc + ';border-color:' + bc + ';cursor:pointer;" title="Click to explain">'
              + escHtml(p.band) + ' &middot; ' + escHtml(p.prob_label) + '</span>';
        html += '<span class="length">' + p.length + ' hop' + (p.length !== 1 ? 's' : '') + '</span>';
        html += '</div>';
        (function(pp, id){
          setTimeout(function(){
            const el = document.getElementById(id);
            if (el) el.onclick = function(){ showPathExplain(pp); };
          }, 0);
        })(p, vid);
        html += '<div class="path-chain">';
        p.path.forEach((step, i) => {
          if (i > 0) {
            const prev = p.path[i-1];
            const rel = prev.relation;
            const lp = prev.prob;
            html += '<span class="step-arrow">→</span>';
            if (rel) {
              const ri = Math.random().toString(36).slice(2);
              const lpct = lp != null ? Math.round(lp*100) + '%' : '';
              html += '<span class="step-rel" id="rel-' + ri + '" title="Click for sources">'
                    + escHtml(rel) + (lpct ? ' <small>' + lpct + '</small>' : '') + '</span>';
              if (!step.you && !prev.you && (prev.cats || []).some(c => c === 'SELF_ATTESTED' || c === 'LINKEDIN')) {
                html += selfLinkActions(prev, step);
              }
              html += '<span class="step-arrow">→</span>';
              setTimeout(() => {
                const el = document.getElementById('rel-' + ri);
                if (el) el.onclick = function(e) { showRelTooltip(e, rel, prev.label, step.label); };
              }, 0);
            }
          }
          let nodeHtml = escHtml(step.label);
          // a guest's own end point (e.g. a contact they matched) comes back
          // anonymous; show the name they picked, which only they can see
          const ownEnd = window.HC_GUEST && step.private && (i === 0 || i === p.path.length - 1);
          if (ownEnd) {
            const mine = i === 0 ? state.src.selected : state.tgt.selected;
            if (mine) nodeHtml = escHtml(mine) + ((i === 0 && state.src.fromContacts)
              ? ' <small style="color:#8b949e">(your contact)</small>' : '');
          }
          if (step.sci) {
            nodeHtml += ' <span title="Social Capital Index: ' + step.sci + ' (percentile rank)" style="font-size:0.72rem; color:#58a6ff; background:#1f6feb22; border:1px solid #1f6feb44; border-radius:10px; padding:1px 5px; margin-left:3px; font-weight:600;">' + step.sci + '</span>';
          }
          if (step.deceased) {
            nodeHtml += ' <span title="Deceased ' + escHtml(step.deceased) + ' \u2014 cannot make an introduction" style="color:#8b949e;font-size:0.8em;margin-left:3px;">\u271d</span>';
          }
          if (i > 0 && i < p.path.length - 1 && !step.private) {
            // a go-between can be the wrong person of the same name (or just
            // someone the user won't go through): let them route around it
            const xi = 'x' + Math.random().toString(36).slice(2);
            nodeHtml += ' <a href="#" id="' + xi + '" title="Not the right ' + escHtml(step.label)
                      + '? Find paths that avoid them" style="font-size:0.72rem; color:#8b949e; margin-left:3px; text-decoration:none;">not this one?</a>';
            (function(n, id){
              setTimeout(function(){
                const el = document.getElementById(id);
                if (el) el.onclick = function(e){ e.preventDefault(); excludeNode(n); };
              }, 0);
            })(step.node, xi);
          }
          html += '<span class="step-node">' + nodeHtml + '</span>';
        });
        html += '</div>';
        // Build My Path: available for any path that has at least one intermediary
        if (p.length >= 2 && p.guided_probability != null) {
          const passPct = (p.probability*100);
          const guidPct = (p.guided_probability*100);
          const passStr = passPct >= 1 ? passPct.toFixed(0)+'%' : passPct.toFixed(1)+'%';
          const guidStr = guidPct >= 1 ? guidPct.toFixed(0)+'%' : guidPct.toFixed(1)+'%';

          const mult = (p.probability > 0) ? (p.guided_probability / p.probability) : 1;
          const multStr = mult >= 10 ? mult.toFixed(0) : mult.toFixed(1);
          const bid = 'bmp' + Math.random().toString(36).slice(2);
          html += '<div class="bmp-box">';
          html += '<div class="bmp-hero"><span class="bmp-mult">' + multStr + '\u00d7</span> <span class="bmp-mult-label">more likely to connect</span></div>';
          html += '<div class="bmp-pitch">Working this route actively with <strong>Build My Path</strong> \u2014 staying involved and getting a real introduction at each step \u2014 beats passively hoping a message gets passed along. <span class="bmp-sub">(about ' + guidStr + ' vs ' + passStr + ')</span></div>';
          html += '<button class="bmp-btn" id="' + bid + '">\ud83e\udded Build My Path</button>';
          html += '<div class="bmp-steps" id="' + bid + '-steps" style="display:none;"></div>';
          html += '</div>';
          (function(pp, id){
            setTimeout(function(){
              const b = document.getElementById(id);
              if (b) b.onclick = function(){ renderPlaybook(pp, id + '-steps'); };
            }, 0);
          })(p, bid);
        }
        html += '</div>';
      });
      html += '<div class="path-note">Viability = estimated probability the chain would pass a warm introduction at each step (each person would take the call). Multiple alternate paths shown — your own knowledge may favor a different one.</div>';
      if (window.HC_GUEST && !state.src.fromContacts)
        html += HC_BUILD_CTA.replace('Not finding what you want?', 'Want the path from you, not a public figure?');
    }
    document.getElementById('results').innerHTML = html;
    if (data.paths && data.paths.length > 0 && !data.narrative && !window.HC_GUEST) {
      fetchNarrative(data.paths[0], myGen);
    }
  } catch(e) {
    document.getElementById('results').innerHTML = '<div class="error-msg">Error: ' + e.message + '</div>';
  }
  btn.disabled = false;
  btn.textContent = '🔍 Find Path';
}

// Guests' bot check (2026-12-30): show a Turnstile widget above the results;
// once solved, /api/human sets a cookie for a few hours. Resolves true when
// the cookie is set.
function hcHumanCheck(containerId) {
  return new Promise(resolve => {
    const results = document.getElementById(containerId || 'results');
    results.style.display = '';
    results.innerHTML = '<div id="human-check"><div class="no-path">One quick check that you&rsquo;re a person, then '
      + (containerId ? 'your contacts are checked' : 'your search runs') + '.</div><div id="human-widget"></div></div>';
    const start = () => {
      if (!window.turnstile) { setTimeout(start, 300); return; }
      window.turnstile.render('#human-widget', {
        sitekey: window.HC_TS_KEY,
        callback: async token => {
          try {
            const r = await fetch('/api/human', { method: 'POST', headers: { 'Content-Type': 'application/json' },
                                                  body: JSON.stringify({ token }) });
            if (r.ok) { results.innerHTML = ''; resolve(true); return; }
          } catch (e) { /* falls through */ }
          results.innerHTML = '<div class="error-msg">The check didn&rsquo;t go through. Reload the page and try again.</div>';
          resolve(false);
        },
        'error-callback': () => { results.innerHTML = '<div class="error-msg">The check couldn&rsquo;t load. Reload the page and try again.</div>'; resolve(false); },
      });
    };
    if (!window.HC_TS_KEY) { resolve(false); return; }
    start();
  });
}

// --- Builders + anonymous contact paths (2026-12-31) ---------------------------
// Where "Not finding what you want?" points: the builder page, or the contact
// check below the results. A match's name is what the guest uploaded, so the
// page may show it even though the server returns it as "A private individual".
const HC_BUILD_CTA = '<div class="build-cta">Not finding what you want? '
  + '<a href="/builders">Add to the network: become a builder</a>'
  + (window.HC_GUEST ? ', or <a href="#psi-section" onclick="hcGoContacts(); return false;">start from your contacts</a>' : '')
  + '.</div>';

function hcGoContacts() {
  const sec = document.getElementById('psi-section');
  if (!sec) return;
  sec.style.display = '';
  sec.scrollIntoView({ behavior: 'smooth', block: 'start' });
}

function psiStartFrom(btn) {
  const cand = psiRowCandidate(btn);
  if (!cand) return;
  state.src.selected = cand.name;
  state.src.via = state.src.viaLabel = null;
  state.src.fromContacts = true;
  state.exclude = [];
  document.getElementById('src-input').value = cand.name;
  updateSelected('src');
  updateButton();
  const tgt = document.getElementById('tgt-input');
  window.scrollTo({ top: 0, behavior: 'smooth' });
  if (state.tgt.selected) findPath();
  else if (tgt) { tgt.focus(); tgt.placeholder = 'Who do you want to reach? (a public figure or organization)'; }
}

async function hcBuilderSignOut() {
  await fetch('/builders/signout', { method: 'POST' }).catch(() => null);
  location.href = '/';
}

async function fetchNarrative(topPath, gen) {
  // Fetched separately from the path results so a slow/down Gemini call
  // (2-6s+) never delays the part of the response people actually wait on
  // -- see /api/narrative. Best-effort: if it fails or a newer search has
  // since started (gen mismatch), just leave the briefing box out.
  try {
    const res = await fetch('/api/narrative', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ path: topPath.path, length: topPath.length, guided_probability: topPath.guided_probability }),
    });
    const data = await res.json();
    if (!data.narrative || gen !== _pathGen) return;
    const results = document.getElementById('results');
    const div = document.createElement('div');
    div.className = 'narrative-briefing';
    div.style.cssText = 'background:#161b22; border:1px solid #30363d; border-left:4px solid #58a6ff; border-radius:8px; padding:1.2rem; margin-bottom:1.5rem; text-align:left;';
    div.innerHTML = '<div style="font-weight:700; color:#58a6ff; font-size:0.95rem; margin-bottom:0.6rem; display:flex; align-items:center; gap:6px;">'
                   + '<span>📋 Executive Summary (AI GraphRAG Briefing)</span></div>'
                   + '<div style="font-size:0.9rem; color:#c9d1d9; line-height:1.6; font-style:normal;">' + escHtml(data.narrative) + '</div>';
    results.insertBefore(div, results.firstChild);
  } catch (e) { /* narrative is a nice-to-have; ignore failures */ }
}

async function fetchFallback(srcName, tgtName, gen) {
  // Live last-resort check (see webapp/mentioned_with_fallback.py and
  // /api/path/fallback) -- only reached when the primary graph search
  // found no connection at all. A GDELT search + Haiku classification can
  // take a few seconds, so this is its own round-trip after the "no path
  // found" message is already showing, same reasoning as fetchNarrative.
  // Best-effort: a gen mismatch (user started a new search) or any
  // failure just leaves the "no path found" message as the final state.
  try {
    const params = new URLSearchParams({ src_name: srcName, tgt_name: tgtName });
    const res = await fetch('/api/path/fallback?' + params.toString());
    const data = await res.json();
    if (gen !== _pathGen || !data.paths || data.paths.length === 0) return;
    const p = data.paths[0];
    const ev = p.fallback_evidence || {};
    renderFallbackCard({
      category: p.path[0] && p.path[0].relation,
      reason: ev.reason, source_url: ev.source_url,
      article_title: ev.article_title, article_date: ev.article_date,
    }, srcName, tgtName);
  } catch (e) { /* best-effort, like fetchNarrative */ }
}

function renderFallbackCard(fb, srcName, tgtName) {
  const results = document.getElementById('results');
  const div = document.createElement('div');
  div.style.cssText = 'background:#161b22; border:1px solid #30363d; border-left:4px solid #d29922; border-radius:8px; padding:1.2rem; margin-top:1rem; text-align:left;';
  const catLabel = escHtml(fb.category || 'NEWS_COMENTION');
  const dateStr = fb.article_date ? String(fb.article_date).slice(0, 8) : '';
  let html = '<div style="font-weight:700; color:#d29922; font-size:0.9rem; margin-bottom:0.4rem;">⚠️ Possible connection found via live news search (unverified)</div>';
  html += '<div style="font-size:0.85rem; color:#8b949e; margin-bottom:0.6rem;">Not a confirmed relationship in the network -- this is a last-resort check against recent news coverage between <strong>' + escHtml(srcName) + '</strong> and <strong>' + escHtml(tgtName) + '</strong>, not a verified professional or personal connection.</div>';
  html += '<div style="font-size:0.9rem; color:#c9d1d9;"><strong>' + catLabel + '</strong>' + (fb.reason ? '<div style="margin-top:4px;">' + escHtml(fb.reason) + '</div>' : '') + '</div>';
  if (fb.source_url) {
    html += '<div style="margin-top:8px;"><a href="' + escHtml(fb.source_url) + '" target="_blank" rel="noopener" style="color:#58a6ff; font-size:0.8rem;">🔗 ' + escHtml(fb.article_title || 'Source article') + (dateStr ? ' (' + dateStr + ')' : '') + '</a></div>';
  }
  div.innerHTML = html;
  results.appendChild(div);
}

async function showRelTooltip(event, rtype, src, tgt) {
  try {
    const content = document.getElementById('tooltip-content');
    let html = '';
    // Lead with the call-acceptance probability for this link category
    try {
      const cres = await fetch('/api/category-info?cat=' + encodeURIComponent(rtype));
      const ci = await cres.json();
      const pct = Math.round((ci.probability || 0) * 100);
      html += '<div class="tooltip-title">' + escHtml(ci.label || rtype) + '</div>';
      html += '<div class="tip-prob">' + pct + '% &mdash; probability a phone call would be accepted on this link alone</div>';
      html += '<div class="tooltip-desc">' + escHtml(ci.desc || '') + '</div>';
    } catch(e) {
      const res = await fetch('/api/relation-info?rtype=' + encodeURIComponent(rtype));
      const info = await res.json();
      html += '<div class="tooltip-title">' + escHtml(info.title || rtype) + '</div>'
            + '<div class="tooltip-desc">' + escHtml(info.desc || '') + '</div>';
    }
    html += '<div class="tip-method-link" onclick="event.stopPropagation(); showMethodology();">How are these probabilities calculated? &rsaquo;</div>';

    // Sources & evidence
    if (src && tgt) {
      try {
        const eres = await fetch('/api/evidence?src=' + encodeURIComponent(src) + '&tgt=' + encodeURIComponent(tgt) + '&rel=' + encodeURIComponent(rtype));
        const edata = await eres.json();
        if (edata.evidence && edata.evidence.length > 0) {
          html += '<div style="margin-top:8px;border-top:1px solid #30363d;padding-top:6px;"><strong style="font-size:0.85rem;">Sources &amp; Evidence:</strong></div>';
          edata.evidence.forEach(function(ev) {
            html += '<div style="margin-top:6px;font-size:0.8rem;">';
            if (ev.source) {
              if (ev.url)
                html += '<a href="' + escHtml(ev.url) + '" target="_blank" rel="noopener" style="color:#58a6ff;text-decoration:none;">🔗 ' + escHtml(ev.source) + '</a>';
              else
                html += '<span style="color:#8b949e;">' + escHtml(ev.source) + '</span>';
            }
            if (ev.snippet) {
              html += '<div style="margin-top:3px;padding:4px 8px;background:#0d1117;border-left:2px solid #30363d;color:#c9d1d9;font-style:italic;">“' + escHtml(ev.snippet) + '”</div>';
            }
            if (ev.doc) {
              html += '<div style="color:#6e7681;font-size:0.75rem;margin-top:2px;">📄 ' + escHtml(ev.doc) + (ev.page ? ', p.' + escHtml(String(ev.page)) : '') + '</div>';
            }
            html += '</div>';
          });
        }
      } catch(e) {}
    }

    // Append Dispute/Correction link at the bottom of the tooltip
    if (src && tgt) {
      const edgeKey = src + '|' + tgt + '|' + rtype;
      html += '<div style="margin-top:12px;border-top:1px solid #30363d;padding-top:8px;text-align:right;">';
      html += '  <span class="tip-method-link" onclick="event.stopPropagation(); showDisputeModal(\'' + escHtml(edgeKey) + '\')">⚠️ Dispute / Correct this link</span>';
      html += '</div>';
    }

    content.innerHTML = html;
    document.getElementById('tooltip').classList.add('show');
  } catch(e) { console.error(e); }
}

function renderPlaybook(p, containerId) {
  const el = document.getElementById(containerId);
  if (!el) return;
  if (el.style.display !== 'none' && el.innerHTML) { el.style.display = 'none'; el.innerHTML = ''; return; }
  el.style.display = 'block';
  const nodes = p.path;
  let html = '<div class="pb-title">Your introduction plan</div>';
  html += '<div class="pb-intro">Work the chain one step at a time. After each person agrees, <strong>you</strong> personally contact the next \u2014 carrying the introduction forward. Tell each person you\u2019ll let them know once the intro is made (that accountability is what makes this work).</div>';
  // Only people make introductions. An organization on the route is what two
  // people share (a board, an employer), so it is folded into the step between
  // the people on either side of it, never "reach out to <organization>" (2026-11-19).
  const relText = i => {
    const r = nodes[i].relation;
    if (!r) return '';
    return escHtml(r.replace(/_/g,' ').toLowerCase()) + (nodes[i].prob != null ? ' \u2248' + Math.round(nodes[i].prob*100) + '%' : '');
  };
  const last = nodes.length - 1;
  const people = [];
  nodes.forEach((n, i) => { if (!n.org || i === 0 || i === last) people.push(i); });
  let stepNum = 0;
  for (let k = 0; k < people.length - 1; k++) {
    const a = people[k], b = people[k+1];
    const A = nodes[a], B = nodes[b];
    const orgs = nodes.slice(a + 1, b);
    stepNum++;
    html += '<div class="pb-step">';
    html += '<div class="pb-step-h"><span class="pb-num">' + stepNum + '</span> ';
    const who = (k === 0)
      ? (A.org ? 'Start with your contact at <strong>' + escHtml(A.label) + '</strong> and ask them'
               : 'Contact <strong>' + escHtml(A.label) + '</strong> (your connection) and ask')
      : 'Once you\u2019re introduced, ask <strong>' + escHtml(A.label) + '</strong>';
    if (B.org) {
      html += who + ' who they know at <strong>' + escHtml(B.label) + '</strong> who could introduce you.</div>';
    } else {
      html += who + ' for an introduction to <strong>' + escHtml(B.label) + '</strong>.</div>';
    }
    if (!orgs.length) {
      if (nodes[a].relation) html += '<div class="pb-rel">Their connection: ' + relText(a) + ' likely to take the call</div>';
    } else {
      const via = orgs.map(o => '<strong>' + escHtml(o.label) + '</strong>').join(' \u2192 ');
      html += '<div class="pb-rel">How they\u2019re connected: ' + (orgs.length === 1 ? 'both linked to ' : 'linked through ') + via
            + ' (' + escHtml(A.label) + ': ' + relText(a) + '; ' + escHtml(B.label) + ': ' + relText(b - 1) + ').';
      if (orgs.length > 1) {
        html += ' This step runs through ' + orgs.length + ' organizations with no named person between them, so it is a weak lead: ask who they know at each one.';
      }
      html += '</div>';
    }
    html += '</div>';
  }
  html += '<div class="pb-target">\ud83c\udfaf Goal reached: <strong>' + escHtml(nodes[last].label) + '</strong></div>';
  html += '<div class="pb-note">Estimated success staying involved at each step: <strong style="color:#3fb950;">' + (p.guided_probability*100).toFixed(p.guided_probability*100>=1?0:1) + '%</strong> (vs ~' + (p.probability*100).toFixed(p.probability*100>=1?0:1) + '% if you just passed a message along and hoped). These are estimates \u2014 your own knowledge of these people matters most.</div>';
  el.innerHTML = html;
}

function showPathExplain(p) {
  const content = document.getElementById('tooltip-content');
  const start = p.path[0].label, end = p.path[p.path.length-1].label;
  const pct = (p.probability != null) ? (p.probability*100) : 0;
  const pctStr = pct >= 1 ? pct.toFixed(0) + '%' : pct.toFixed(2) + '%';
  let html = '<div class="tooltip-title">' + escHtml(p.band) + ' connection &middot; ' + escHtml(p.prob_label) + '</div>';
  html += '<div class="tooltip-desc">This is the estimated likelihood that an introduction could be passed all the way along this path \u2014 from <strong>'
        + escHtml(start) + '</strong> to <strong>' + escHtml(end) + '</strong>. It combines two things: whether each person would take the call, and whether each intermediary would actually pass you along.</div>';
  // Factor 1: link strength (product of per-edge take-call probs)
  html += '<div class="tip-calc">';
  let parts = [];
  for (let i = 0; i < p.path.length - 1; i++) {
    const lp = p.path[i].prob;
    if (lp != null) parts.push(Math.round(lp*100) + '%');
  }
  const linkPct = (p.link_prob != null) ? p.link_prob*100 : 0;
  const linkStr = linkPct >= 1 ? linkPct.toFixed(0) + '%' : linkPct.toFixed(1) + '%';
  html += '<div style="color:#8b949e;font-size:0.78rem;margin-bottom:3px;">Link strength (each step\u2019s call accepted)</div>';
  html += parts.join(' &times; ') + ' = <strong>' + linkStr + '</strong>';
  // Factor 2: forwarding (only intermediaries forward)
  if (p.n_relays > 0) {
    const fwdPct = Math.round((p.forward_rate || 0.37)*100);
    const fwdCompStr = (p.forward_prob*100).toFixed(p.forward_prob*100 >= 1 ? 0 : 1) + '%';
    html += '<div style="color:#8b949e;font-size:0.78rem;margin:8px 0 3px;">Forwarding (' + p.n_relays + ' intermedi' + (p.n_relays===1?'ary':'aries') + ' must pass you on, ' + fwdPct + '% each)</div>';
    html += Array(p.n_relays).fill(fwdPct + '%').join(' &times; ') + ' = <strong>' + fwdCompStr + '</strong>';
    html += '<div style="color:#8b949e;font-size:0.78rem;margin:8px 0 3px;">Combined</div>';
    html += linkStr + ' &times; ' + fwdCompStr + ' = <strong>' + pctStr + '</strong>';
  } else {
    html += '<div style="color:#8b949e;font-size:0.78rem;margin:8px 0 3px;">Direct connection \u2014 no intermediary needed, so no forwarding discount.</div>';
  }
  html += '</div>';
  html += '<div class="tooltip-desc" style="margin-top:6px;">A direct (1-hop) connection has no forwarding step. Each additional intermediary multiplies in a ~37% chance they\u2019ll actually make the introduction (Milgram/Watts) \u2014 which is why long chains, even strong ones, become tenuous. Click any relationship label for that link\u2019s detail.</div>';
  html += '<div class="tip-method-link" onclick="event.stopPropagation(); showMethodology();">How are these probabilities calculated? &rsaquo;</div>';
  content.innerHTML = html;
  document.getElementById('tooltip').classList.add('show');
}

async function showMethodology() {
  try {
    const res = await fetch('/api/methodology');
    const d = await res.json();
    const content = document.getElementById('tooltip-content');
    let html = '<div class="tooltip-title">How connection probabilities work</div>';
    (d.text || '').split('\n\n').forEach(function(para){
      html += '<div class="tooltip-desc" style="margin-top:8px;">' + escHtml(para) + '</div>';
    });
    content.innerHTML = html;
    document.getElementById('tooltip').classList.add('show');
  } catch(e) { console.error(e); }
}

function hideTooltip() {
  document.getElementById('tooltip').classList.remove('show');
}

/* Modal system handlers for Suggest & Dispute forms */
function showSuggestModal() {
  document.getElementById('modal-overlay').classList.add('show');
  document.getElementById('suggest-modal').classList.add('show');
}

function showDisputeModal(edgeKey) {
  document.getElementById('modal-overlay').classList.add('show');
  document.getElementById('dispute-modal').classList.add('show');
  document.getElementById('disp-edge-key').value = edgeKey;
  
  // Format edgeKey for display (e.g. "Donald Trump ↔ Bill Clinton (FAMILY)")
  const parts = edgeKey.split('|');
  if (parts.length === 3) {
    document.getElementById('disp-edge-display').textContent = parts[0] + ' \u2194 ' + parts[1] + ' (' + parts[2].replace(/_/g, ' ') + ')';
  } else {
    document.getElementById('disp-edge-display').textContent = edgeKey;
  }
}

function closeAllModals() {
  document.getElementById('modal-overlay').classList.remove('show');
  document.getElementById('suggest-modal').classList.remove('show');
  document.getElementById('dispute-modal').classList.remove('show');
  document.getElementById('whois-modal').classList.remove('show');
  restoreWhoisFocus();

  // Clean up any AI parsing state
  document.getElementById('ai-parsed-results').style.display = 'none';
  document.getElementById('suggest-ai-form').reset();
  document.getElementById('suggest-form').reset();
  document.getElementById('suggest-manual-form').reset();
}

document.addEventListener('keydown', function(e) {
  if (e.key === 'Escape' && document.getElementById('whois-modal').classList.contains('show')) {
    closeWhoisModal();
  }
});

// --- Identity / "Who is this?" card -------------------------------------
// ⓘ on each search-result row opens this: a graph-only snapshot of who the
// name is connected to, so a user can tell two same-named people apart
// (e.g. which "Louis Cohen") BEFORE running a path. Live news headlines
// are a deliberate second click (/api/entity/news) -- that GDELT query
// costs a few seconds and most identity checks don't need it.
//
// Focus management (2026-09-21): this modal is a plain <div>, not a native
// <dialog>, so it gets none of <dialog>.showModal()'s free behavior --
// moving focus in on open and restoring it to whatever triggered the modal
// on close. whoisTriggerEl below tracks that trigger manually so keyboard
// users land back where they started, matching the old "insert page, focus
// returns to caller on close" pattern this was modeled on.
let whoisTriggerEl = null;
let whoisTriggerFallback = null;

window.showWhois = function(prefix, idx) {
  const dd = document.getElementById(prefix + '-dropdown');
  const items = dd.querySelectorAll('.dropdown-item');
  if (idx < 0 || idx >= items.length) return;
  const name = items[idx].getAttribute('data-name');
  if (name) {
    whoisTriggerEl = items[idx].querySelector('.whois-btn') || document.activeElement;
    // The dropdown auto-hides ~200ms after its input blurs (see the
    // input 'blur' listener above), which happens the moment focus moves
    // to the ⓘ button to open this modal -- so by close time whoisTriggerEl
    // is very likely sitting inside a display:none ancestor and physically
    // can't be focused again (confirmed via Playwright test, 2026-09-21).
    // Fall back to the visible search input it belongs to.
    whoisTriggerFallback = document.getElementById(prefix + '-input');
    openWhoisModal(name);
  }
};

// "Which Mark Peters?" -- the identity card in pick mode: each connection
// is a choice, and the path must then reach the person through it.
let _whichPrefix = null, _whichConns = [];

function openWhichOne(prefix) {
  whoisTriggerEl = document.querySelector('#' + prefix + '-selected .which');
  whoisTriggerFallback = document.getElementById(prefix + '-input');
  openWhoisModal(state[prefix].selected, prefix);
}

window.setVia = function(prefix, i) {
  const c = i >= 0 ? _whichConns[i] : null;
  state[prefix].via = c ? c.name : null;
  state[prefix].viaLabel = c ? c.label : null;
  if (document.getElementById('whois-modal').classList.contains('show')) closeWhoisModal();
  updateSelected(prefix);
  if (state.src.selected && state.tgt.selected) findPath();
};

// One line above the results saying which link each end was reached
// through, so a path to the wrong namesake is visible and fixable.
function namesakeHint(p, data) {
  if (!p || !p.path || p.path.length < 2) return '';
  const ends = { src: p.path[1], tgt: p.path[p.path.length - 2] };
  const lines = [];
  ['src', 'tgt'].forEach(pf => {
    const who = escHtml(state[pf].selected);
    if (state[pf].via) {
      lines.push(who + ': only paths through ' + escHtml(state[pf].viaLabel)
        + ' · <a href="#" onclick="setVia(\'' + pf + '\', -1); return false;">allow any ' + who + '</a>');
    } else if (!data[pf + '_public']) {
      lines.push(who + ' is reached through ' + escHtml(ends[pf].label || ends[pf].node)
        + '. Not the ' + who + ' you meant? <a href="#" onclick="openWhichOne(\'' + pf + '\'); return false;">Pick which one</a>');
    }
  });
  return lines.length ? '<div class="namesake-hint">' + lines.join('<br>') + '</div>' : '';
}

let _lookupOk = null;
async function lookupAvailable() {
  // contact lookup (beta, /contact-lookup): shown only to users it's open to
  if (_lookupOk === null) {
    if (window.HC_GUEST) return false;
    _lookupOk = fetch('/api/lookup/status').then(r => r.ok).catch(() => false);
  }
  return _lookupOk;
}

async function openWhoisModal(name, pickFor) {
  const body = document.getElementById('whois-body');
  document.getElementById('modal-overlay').classList.add('show');
  document.getElementById('whois-modal').classList.add('show');
  document.getElementById('whois-close-btn').focus();
  body.innerHTML = '<div class="wi-hdr">' + escHtml(name) + '</div><div class="wi-meta">Loading connections…</div>';
  try {
    const res = await fetch('/api/entity?name=' + encodeURIComponent(name) + (pickFor ? '&limit=40' : ''));
    const d = await res.json();
    if (!d.found) {
      body.innerHTML = '<div class="wi-hdr">' + escHtml(name) + '</div><div class="wi-meta">No record found for this name.</div>';
      return;
    }
    const total = d.degree || d.total_connections || 0;
    let html = '<div class="wi-hdr">' + escHtml(d.name);
    if (d.sci) html += ' <span style="font-size:0.72rem;color:#58a6ff;background:#1f6feb22;padding:1px 6px;border-radius:10px;font-weight:600;">SCI ' + d.sci + '</span>';
    html += '</div>';
    html += '<div class="wi-meta">' + total + ' connection' + (total === 1 ? '' : 's') + ' in the network</div>';
    if (d.aliases && d.aliases.length) html += '<div class="wi-alias">Also known as: ' + escHtml(d.aliases.join(', ')) + '</div>';
    const conns = d.connections || [];
    if (pickFor) {
      _whichPrefix = pickFor;
      _whichConns = conns;
      html += '<div class="wi-meta">Several people can share this name, and their records are stored together. '
        + 'Pick a connection that belongs to the person you mean, and paths will reach them only through it.</div>';
      html += '<div class="wi-conn wi-pick' + (state[pickFor].via ? '' : ' wi-on') + '" role="button" tabindex="0" onclick="setVia(\'' + pickFor + '\', -1)"'
        + ' onkeydown="if(event.key===\'Enter\'){setVia(\'' + pickFor + '\', -1);}"><span>Any ' + escHtml(d.name) + '</span><span class="wi-rel">all records</span></div>';
    }
    if (conns.length) {
      const rowHtml = c => {
        const i = conns.indexOf(c);
        const pick = pickFor ? ' wi-pick' + (state[pickFor].via === c.name ? ' wi-on' : '') + '" role="button" tabindex="0" onclick="setVia(\'' + pickFor + '\', ' + i + ')"'
          + ' onkeydown="if(event.key===\'Enter\'){setVia(\'' + pickFor + '\', ' + i + ');}' : '';
        return '<div class="wi-conn' + pick + '"><span' + (c.is_org ? ' class="wi-org"' : '') + '>' + escHtml(c.label)
          + '</span><span class="wi-rel">' + escHtml(c.relation_label || c.relation || '—') + '</span></div>';
      };
      const orgs = conns.filter(c => c.is_org);
      const ppl = conns.filter(c => !c.is_org);
      if (orgs.length) html += '<div class="wi-sec">Organizations</div>' + orgs.map(rowHtml).join('');
      if (ppl.length) html += '<div class="wi-sec">People</div>' + ppl.map(rowHtml).join('');
      if (d.total_connections > conns.length)
        html += '<div class="wi-meta" style="margin-top:0.6rem;">+ ' + (d.total_connections - conns.length) + ' more, strongest shown first</div>';
    } else {
      html += '<div class="wi-meta">No connection detail available for this entry.</div>';
    }
    const encName = encodeURIComponent(d.name).replace(/'/g, '%27');
    html += '<button class="secondary-btn wi-news-btn" onclick="loadWhoisNews(this, \'' + encName + '\')">📰 Show recent news headlines</button>';
    html += '<div class="wi-news" id="wi-news"></div>';
    html += '<a id="wi-lookup" class="secondary-btn wi-news-btn" style="display:none;text-decoration:none;text-align:center;" '
      + 'href="/contact-lookup?name=' + encName + '" target="_blank" rel="noopener">📇 Find contact info</a>';
    body.innerHTML = html;
    lookupAvailable().then(ok => { const b = document.getElementById('wi-lookup'); if (ok && b) b.style.display = 'block'; });
  } catch (e) {
    body.innerHTML = '<div class="wi-hdr">' + escHtml(name) + '</div><div class="wi-meta">Could not load identity info.</div>';
  }
}

async function loadWhoisNews(btn, encName) {
  btn.disabled = true;
  btn.textContent = '📰 Searching news…';
  const out = document.getElementById('wi-news');
  try {
    const res = await fetch('/api/entity/news?name=' + encName);
    const d = await res.json();
    if (d.unavailable) {
      out.innerHTML = '<div class="wi-meta" style="margin-top:0.6rem;">News search is temporarily unavailable — try again shortly.</div>';
      btn.disabled = false; btn.textContent = '📰 Retry news search';
      return;
    }
    const arts = d.articles || [];
    if (!arts.length) {
      out.innerHTML = '<div class="wi-meta" style="margin-top:0.6rem;">No recent news coverage found for this name.</div>';
      btn.style.display = 'none';
      return;
    }
    out.innerHTML = arts.map(a => '<a href="' + escHtml(a.url) + '" target="_blank" rel="noopener">🔗 '
      + escHtml(a.title || a.url) + (a.date ? ' (' + escHtml(a.date) + ')' : '') + '</a>').join('');
    btn.style.display = 'none';
  } catch (e) {
    out.innerHTML = '<div class="wi-meta" style="margin-top:0.6rem;">News search failed.</div>';
    btn.disabled = false; btn.textContent = '📰 Retry news search';
  }
}

function closeWhoisModal() {
  document.getElementById('whois-modal').classList.remove('show');
  document.getElementById('modal-overlay').classList.remove('show');
  restoreWhoisFocus();
}

function restoreWhoisFocus() {
  if (whoisTriggerEl && document.contains(whoisTriggerEl)) whoisTriggerEl.focus();
  // focus() on an element with a display:none ancestor (the dropdown, by
  // now auto-hidden) is a silent no-op -- verify it actually took, and if
  // not, land on the visible search input instead of leaving focus on body.
  if (document.activeElement !== whoisTriggerEl && whoisTriggerFallback) {
    whoisTriggerFallback.focus();
  }
  whoisTriggerEl = null;
  whoisTriggerFallback = null;
}

function switchSuggestTab(tabName) {
  // Tabs
  document.getElementById('tab-ai').classList.toggle('active', tabName === 'ai');
  document.getElementById('tab-manual').classList.toggle('active', tabName === 'manual');
  
  // Content
  document.getElementById('content-ai').classList.toggle('active', tabName === 'ai');
  document.getElementById('content-manual').classList.toggle('active', tabName === 'manual');
}

async function analyzeAIProof(event) {
  event.preventDefault();
  const btn = document.getElementById('ai-analyze-btn');
  const oldText = btn.textContent;
  btn.textContent = '⚡ Analyzing proof with AI...';
  btn.disabled = true;
  
  const text = document.getElementById('sug-ai-text').value;
  try {
    const res = await fetch('/api/extract-proof', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ text })
    });
    const d = await res.json();
    if (d.success && d.claim) {
      // Populates the structured review form
      document.getElementById('sug-subject').value = d.claim.subject || '';
      document.getElementById('sug-object').value = d.claim.object || '';
      document.getElementById('sug-predicate').value = d.claim.predicate || 'FAMILY';
      document.getElementById('sug-source-name').value = d.claim.source_name || '';
      document.getElementById('sug-source-url').value = d.claim.source_url || '';
      document.getElementById('sug-snippet').value = d.claim.snippet || '';
      
      // Reveal the review panel
      document.getElementById('ai-parsed-results').style.display = 'block';
    } else {
      alert('AI Extraction Error: ' + (d.error || 'Failed to analyze text. Please enter the details manually in Tab B.'));
    }
  } catch (e) {
    alert('Network error analyzing proof: ' + e.message);
  } finally {
    btn.textContent = oldText;
    btn.disabled = false;
  }
}

async function submitSuggestion(event) {
  event.preventDefault();
  const btn = document.getElementById('sug-submit-btn');
  const oldText = btn.textContent;
  btn.textContent = '⏳ Submitting...';
  btn.disabled = true;

  const payload = {
    subject: document.getElementById('sug-subject').value,
    predicate: document.getElementById('sug-predicate').value,
    object: document.getElementById('sug-object').value,
    source_name: document.getElementById('sug-source-name').value,
    source_url: document.getElementById('sug-source-url').value,
    snippet: document.getElementById('sug-snippet').value,
    email: document.getElementById('sug-email').value || null
  };

  try {
    const res = await fetch('/api/suggest-link', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload)
    });
    const d = await res.json();
    if (d.success) {
      alert(d.message);
      closeAllModals();
    } else {
      alert('Error: ' + d.error);
    }
  } catch (e) {
    alert('Network error: ' + e.message);
  } finally {
    btn.textContent = oldText;
    btn.disabled = false;
  }
}

async function submitManualSuggestion(event) {
  event.preventDefault();
  const btn = document.getElementById('sug-manual-submit-btn');
  const oldText = btn.textContent;
  btn.textContent = '⏳ Submitting...';
  btn.disabled = true;

  const payload = {
    subject: document.getElementById('sug-manual-subject').value,
    predicate: document.getElementById('sug-manual-predicate').value,
    object: document.getElementById('sug-manual-object').value,
    source_name: document.getElementById('sug-manual-source-name').value,
    source_url: document.getElementById('sug-manual-source-url').value,
    snippet: document.getElementById('sug-manual-snippet').value,
    email: document.getElementById('sug-manual-email').value || null
  };

  try {
    const res = await fetch('/api/suggest-link', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload)
    });
    const d = await res.json();
    if (d.success) {
      alert(d.message);
      closeAllModals();
    } else {
      alert('Error: ' + d.error);
    }
  } catch (e) {
    alert('Network error: ' + e.message);
  } finally {
    btn.textContent = oldText;
    btn.disabled = false;
  }
}

async function submitDispute(event) {
  event.preventDefault();
  const btn = document.getElementById('disp-submit-btn');
  const oldText = btn.textContent;
  btn.textContent = '⏳ Submitting...';
  btn.disabled = true;

  const payload = {
    edge_key: document.getElementById('disp-edge-key').value,
    reason: document.getElementById('disp-reason').value,
    source_url: document.getElementById('disp-source-url').value || null,
    email: document.getElementById('disp-email').value || null
  };

  try {
    const res = await fetch('/api/dispute-link', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload)
    });
    const d = await res.json();
    if (d.success) {
      alert(d.message);
      document.getElementById('dispute-form').reset();
      closeAllModals();
    } else {
      alert('Error: ' + d.error);
    }
  } catch (e) {
    alert('Network error: ' + e.message);
  } finally {
    btn.textContent = oldText;
    btn.disabled = false;
  }
}

function escHtml(s) {
  if (!s) return '';
  return String(s).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/"/g,'&quot;');
}

let addMeSubmittedCount = 0;

async function submitAddMe(btn) {
  const name = btn.dataset.name;
  const source = btn.dataset.source || 'contacts';
  const sourceText = source === 'linkedin' ? 'a LinkedIn connection' : 'someone whose contact info happens to be in your phone';
  if (!confirm(
    `Add a connection between you and ${name}?\n\n`
    + `Only confirm if they would actually take your call today -- not just ${sourceText}. `
    + `Casual or stale contacts (people you haven't really talked to in a long time) don't belong here; this is meant for real, current relationships.\n\n`
    + `This will be recorded with your login email as the source and submitted for review.`
  )) return;
  await doAddMeSubmit(btn);
}

async function selectAllAddMe() {
  // One consolidated confirmation instead of a native confirm() per person
  // -- looping submitAddMe() directly would pop up N separate dialogs,
  // which defeats the point of a one-click "select all".
  const selectAllBtn = document.getElementById('select-all-btn');
  // :not(#select-all-btn) -- this button reuses .add-me-btn for its
  // styling, so a plain '.add-me-btn' query would include itself and try
  // to submit a match with no data-name.
  const buttons = Array.from(document.querySelectorAll('.add-me-btn:not(#select-all-btn):not(.psi-unsure):not(.psi-none-btn)'));
  if (!buttons.length) return;
  const names = buttons.map(b => b.dataset.name);
  if (!confirm(
    `Add connections with all ${buttons.length} matched people?\n\n`
    + `Only confirm for people who'd actually take your call today -- not casual or stale contacts. `
    + `Each will be recorded with your login email as the source and submitted for review:\n\n`
    + names.join('\n')
  )) return;
  if (selectAllBtn) selectAllBtn.remove();
  // Sequential, not parallel -- a large contact list could have dozens of
  // matches, and hammering /api/contacts/add-me all at once isn't necessary
  // for something the user is already waiting on with the confirmation
  // dialog just shown.
  for (const btn of buttons) {
    await doAddMeSubmit(btn);
  }
}

async function doAddMeSubmit(btn) {
  const name = btn.dataset.name;
  const source = btn.dataset.source || 'contacts';
  btn.disabled = true;
  btn.textContent = 'Submitting…';
  // Any previous failure notice for THIS button (a retry) -- clear it before
  // trying again so stale/duplicate notices don't stack up next to the button.
  const staleNotice = btn.nextElementSibling;
  if (staleNotice && staleNotice.classList && staleNotice.classList.contains('add-me-notice')) {
    staleNotice.remove();
  }
  const controller = new AbortController();
  const timeoutId = setTimeout(() => controller.abort(), 30000);
  try {
    const res = await fetch('/api/contacts/add-me', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ person_name: name, source: source,
                             visible: !(document.getElementById('import-visible') && !document.getElementById('import-visible').checked) }),
      signal: controller.signal,
    });
    const data = await res.json();
    if (data.success) {
      addMeSubmittedCount++;
      const row = btn.closest('.psi-row');
      btn.outerHTML = data.visible_link
        ? ' <span style="color:#3fb950">✓ Added (visible, self-reported)</span>'
        : data.private_link
        ? ' <span style="color:#3fb950">✓ Added to your private links</span>'
        : data.duplicate
          ? ' <span style="color:#8b949e">✓ Already submitted</span>'
          : ' <span style="color:#3fb950">✓ Submitted for review</span>';
      updateAddMeSummary();
      if (data.private_link) myLinksLoad();
      psiRowAnswered(row);
    } else if (data.error === 'agreement_required') {
      btn.outerHTML = ' <span style="color:#d29922">Accept the user agreement under "My links" first</span>';
      myLinksLoad();
    } else {
      btn.outerHTML = ` <span style="color:#f85149">Error: ${escHtml(data.error || 'failed')}</span>`;
    }
  } catch (e) {
    // Scoped next to THIS button, not appended to #psi-result -- that shared
    // container also holds the successful match list from checkContacts(),
    // and dumping an unrelated failure notice in there read as if the whole
    // contact check had failed even though it had already succeeded.
    const message = e.name === 'AbortError'
      ? 'Timed out -- the server is taking longer than expected. Try again.'
      : `Couldn't reach the server (${e.message}) -- try again.`;
    btn.disabled = false;
    btn.textContent = '+ Add me';
    const notice = document.createElement('span');
    notice.className = 'add-me-notice';
    notice.style.color = '#f85149';
    notice.style.marginLeft = '6px';
    notice.textContent = message;
    btn.insertAdjacentElement('afterend', notice);
  } finally {
    clearTimeout(timeoutId);
  }
}

function updateAddMeSummary() {
  let summary = document.getElementById('add-me-summary');
  if (!summary) {
    summary = document.createElement('div');
    summary.id = 'add-me-summary';
    summary.style.cssText = 'margin-top:10px;font-weight:600;color:#3fb950;';
    // at the TOP of the results: with a long match list, a line added at
    // the bottom went unnoticed and users didn't know they were finished
    const results = document.getElementById('psi-result');
    results.insertBefore(summary, results.firstChild);
  }
  summary.textContent = `${addMeSubmittedCount} connection${addMeSubmittedCount === 1 ? '' : 's'} submitted for review. You're done -- no further action needed.`;
}


let psiCandidates = {};

function psiRowCandidate(el) {
  const row = el.closest('.psi-row');
  const cands = psiCandidates[row.dataset.row] || [];
  const sel = row.querySelector('.psi-pick');
  return cands[sel ? Number(sel.value) : 0];
}

function psiPickChanged(sel) {
  const c = psiRowCandidate(sel);
  const row = sel.closest('.psi-row');
  const btn = row.querySelector('.add-me-btn:not(.psi-none-btn)');
  if (btn) btn.dataset.name = c.name;
  const tier = row.querySelector('.psi-tier');
  if (tier) tier.textContent = `(${{ exact: 'Definite', phonetic: 'Likely', possible: 'Possible' }[c.tier]})`;
}

function psiWhois(btn) {
  whoisTriggerEl = btn;
  whoisTriggerFallback = null;
  openWhoisModal(psiRowCandidate(btn).name);
}

async function psiNoneOfThese(btn) {
  btn.disabled = true;
  const r = await fetch(ML_BASE + '/unmatched', {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ contact: btn.dataset.contact, source: btn.dataset.source }),
  }).catch(() => null);
  const d = r ? await r.json().catch(() => ({})) : {};
  const row = btn.closest('.psi-row');
  if (r && r.ok) {
    row.querySelectorAll('button, select').forEach(el => el.remove());
    row.insertAdjacentHTML('beforeend', ' <span style="color:#8b949e">Kept privately as not in the database yet</span>');
    myLinksLoad();
    psiRowAnswered(row);
  } else {
    btn.disabled = false;
    btn.insertAdjacentHTML('afterend', ` <span style="color:#f85149">${escHtml(d.error === 'agreement_required'
      ? 'Accept the user agreement under "My links" first' : (d.error || 'Could not save that'))}</span>`);
  }
}


// Two independent input paths under the same "Check My Contacts" section,
// chosen once at page load by initContactCheckUI():
//   Phone contacts (psi-btn) -- mobile-only, since there's no meaningful
//   phone-contacts source on desktop:
//     - Contact Picker API present (Chrome/Edge on Android): native picker,
//       no file/export step at all.
//     - Any other mobile browser (iOS Safari/WebKit, and Android browsers
//       that don't implement the Contact Picker API -- Samsung Internet,
//       Firefox Android, etc.): the file-upload flow below. Every mobile
//       OS's own Contacts app can export a .vcf via its share sheet, so
//       this always works even though it's an extra step vs. the native
//       picker.
//     - Desktop: psi-btn hidden -- there's no contacts file to pick and no
//       picker API to call.
//   LinkedIn connections (linkedin-btn) -- shown on every platform
//   (including desktop, where people most often manage a LinkedIn data
//   export from), since it's just a CSV upload either way; see
//   doLinkedInImport() below.
function initContactCheckUI() {
  const section = document.getElementById('psi-section');
  const btn = document.getElementById('psi-btn');
  const note = document.getElementById('psi-note');
  const hasContactPicker = 'contacts' in navigator && 'ContactsManager' in window;
  // iPadOS 13+ reports itself as "MacIntel" with no "iPad" in the UA string,
  // so UA-string matching alone misses it -- the standard workaround is
  // touch-point detection on an otherwise-Mac platform.
  const isIOS = /iPad|iPhone|iPod/.test(navigator.userAgent)
    || (navigator.platform === 'MacIntel' && navigator.maxTouchPoints > 1);
  const isMobile = isIOS || /Android|Mobi/.test(navigator.userAgent);
  const baseNote = 'Your contacts are hashed in your browser and never sent in plaintext.';

  // The section itself is always visible now (LinkedIn import works on any
  // platform); only the phone-contacts button is conditional.
  section.style.display = '';

  if (hasContactPicker) {
    btn.style.display = '';
    btn.onclick = pickContactsNative;
    note.textContent = baseNote;
  } else if (isMobile) {
    // This browser can't hand contacts to a website directly (only Chrome/
    // Edge on Android support the Contact Picker API) -- the button opens
    // the OS file picker instead, so contacts have to be exported first.
    btn.style.display = '';
    btn.onclick = () => document.getElementById('psi-file').click();
    note.textContent = baseNote + (isIOS
      ? ' Your browser needs a file: in Contacts, tap Share → Export vCard, then select that file here.'
      : ' Your browser can’t share contacts with websites directly — export them first (Contacts app → Settings/Menu → Export → .vcf), then select that file here.');
  } else if (window.HC_GUEST) {
    // Desktop guests and builders (2026-12-31): a contacts file (.vcf / .csv)
    // exported from their phone, Google or Outlook contacts.
    btn.style.display = '';
    btn.textContent = '📇 Upload a contacts file';
    btn.onclick = () => document.getElementById('psi-file').click();
    note.textContent = baseNote + ' Export your contacts as a .vcf or .csv file (Google Contacts, Outlook or your phone), then select it here.';
  } else {
    // Desktop: no phone-contacts source available -- hide just that button,
    // LinkedIn import stays visible.
    btn.style.display = 'none';
  }
  if (window.HC_GUEST) {
    document.getElementById('psi-guest-intro').style.display = 'block';
    if (window.HC_BUILDER) {
      document.getElementById('psi-builder-link').style.display = 'none';
      const ex = document.getElementById('mylinks-export');
      if (ex) ex.href = ML_BASE + '/export';
    }
    const q = new URLSearchParams(location.search);
    if (q.has('contacts') || q.has('builder')) setTimeout(hcGoContacts, 300);
  }
}

// A contacts file: vCard, any CSV with name columns (First/Last Name or
// Name, plus Company and Title if present), or one name per line. Parsed
// here in the browser (contact_psi.js); company and title only rank
// same-named people and are shown next to each match.
async function doOPRF(input) {
  const file = input.files[0];
  if (!file) return;
  input.value = '';
  const { names, info } = contactPsiNamesAndInfo(contactPsiParseFile(await file.text()).contacts);
  await checkContacts(names, 'No contacts found in file', 'contacts', info);
}

function contactPsiNamesAndInfo(contacts) {
  const info = {};
  for (const c of contacts) {
    if (!(c.name in info) || (!info[c.name].company && c.company)) info[c.name] = { company: c.company, position: c.title };
  }
  return { names: Object.keys(info), info };
}


// --- My links (private-service beta) ---------------------------------------
let myLinksEnabled = false;   // set once /api/my/links answers (user is in the beta)
// builders (2026-12-31) use the same handlers under /api/builder/links
const ML_BASE = window.HC_BUILDER ? '/api/builder/links' : '/api/my/links';
async function myLinksLoad() {
  let res;
  if (window.HC_GUEST && !window.HC_BUILDER) return;   // guests have no links
  try { res = await fetch(ML_BASE); } catch (e) { return; }
  if (!res.ok) return;   // not in the beta: the panel stays hidden
  myLinksEnabled = true;
  const d = await res.json();
  document.getElementById('mylinks-section').style.display = 'block';
  document.getElementById('mylinks-agree').style.display = d.agreement_accepted ? 'none' : 'block';
  document.getElementById('mylinks-main').style.display = d.agreement_accepted ? 'block' : 'none';
  if (!d.agreement_accepted) return;
  contribLoad();
  const pub = d.public_count, max = d.max_public;
  document.getElementById('mylinks-summary').textContent =
    `${d.links.length} link${d.links.length === 1 ? '' : 's'} — ${pub} visible to other members, the rest private (only you see them).`;
  // one-time question: links added while links were private by default stay
  // private unless their owner says yes (2026-11-27)
  const ask = document.getElementById('ml-existing-ask');
  if (ask) {
    if (d.existing_private_to_ask > 0) {
      ask.style.display = 'block';
      ask.innerHTML = `Links are now visible to other members by default, because more links make the service more useful. `
        + `You added <strong>${d.existing_private_to_ask}</strong> link${d.existing_private_to_ask === 1 ? '' : 's'} while links were private, `
        + `and ${d.existing_private_to_ask === 1 ? 'it stays' : 'they stay'} private unless you say so. Make ${d.existing_private_to_ask === 1 ? 'it' : 'them'} visible? `
        + `<button onclick="myLinksExisting(true)">Yes, make them visible</button> <button class="secondary-btn" onclick="myLinksExisting(false)">No, keep them private</button>`;
    } else {
      ask.style.display = 'none';
    }
  }
  const list = document.getElementById('mylinks-list');
  list.innerHTML = d.links.map(l => {
    if (l.contact_type === 'UNMATCHED') {
      return `<div style="display:flex;gap:8px;align-items:center;padding:2px 0;"><span style="flex:1">${escHtml(l.contact)}</span>`
           + '<span style="color:#8b949e" title="Not matched to anyone in the database; not used in searches">not in database yet</span>'
           + `<button class="add-me-btn" title="Delete" onclick="myLinkDelete(${l.id}, this)">✕</button></div>`;
    }
    const isPub = l.visibility === 'public';
    const badge = isPub ? '<span style="color:#58a6ff">visible</span>' : '<span style="color:#8b949e">private</span>';
    // Any matched link can be visible (2026-11-27) unless the other person hid it.
    const toggle = isPub
      ? `<button class="add-me-btn" onclick="myLinkVisibility(${l.id}, 'private')">Make private</button>`
      : (l.can_be_public
          ? `<button class="add-me-btn" title="Adds this link, labelled self-reported with your name, to the shared map other members search" onclick="myLinkVisibility(${l.id}, 'public')">Make visible</button>`
          : (l.contact_type !== 'UNMATCHED' ? '<span style="color:#8b949e;font-size:0.78rem;" title="The other person asked for links about them to stay hidden">hidden by them</span>' : ''));
    const wrong = `<button class="add-me-btn" title="This is a namesake, not my contact" onclick="myLinkWrongPerson(${l.id}, this)">Wrong person</button>`;
    // Who the database matched, so a namesake is visible before it's used:
    // a one-line summary (filled in below) and the full identity card (ⓘ).
    const who = `<button class="whois-btn" title="Who is this in the database?" onclick="myLinkWhois(${l.id}, this)">ⓘ</button>`;
    return `<div style="display:flex;gap:8px;align-items:flex-start;padding:4px 0;border-bottom:1px solid #21262d;">`
         + `<div style="flex:1;min-width:0;"><div>${escHtml(l.contact)} ${who}</div>`
         + `<div class="psi-note" id="ml-who-${l.id}" style="font-size:0.78rem;margin:0;">Looking up who this is in the database…</div></div>`
         + `${badge}${toggle}${wrong}`
         + `<button class="add-me-btn" title="Delete" onclick="myLinkDelete(${l.id}, this)">✕</button></div>`;
  }).join('') || '<div class="psi-note">No links yet — use Check My Contacts or Check My LinkedIn Connections above, then "+ Add me".</div>';
  if (!d.links.length) myLinksToggle(true);
  _myLinksById = Object.fromEntries(d.links.map(l => [l.id, l]));
  d.links.filter(l => l.contact_type !== 'UNMATCHED').forEach(myLinkSummary);
}

let _myLinksById = {};

// A tool's result with a Clear button that empties it and its input.
function mlSet(out, html) {
  out.innerHTML = '<button class="add-me-btn ml-clear" title="Clear this result" onclick="mlClear(this)">✕ Clear</button>' + html;
}
function mlClear(btn) {
  const out = btn.closest('.ml-result');
  out.innerHTML = '';
  const inp = out.dataset.input && document.getElementById(out.dataset.input);
  if (inp) { inp.value = ''; inp.focus(); }
}

// "Your links" is collapsed to its summary line unless open is given.
function myLinksToggle(open) {
  const body = document.getElementById('mylinks-body'), btn = document.getElementById('mylinks-toggle');
  const show = open === undefined ? body.style.display === 'none' : open;
  body.style.display = show ? 'block' : 'none';
  btn.textContent = show ? 'Hide' : 'Show';
}

// "In database: Mark Greene — 17 connections, e.g. Texas House of
// Representatives (Public Office), ..." -- enough to spot a namesake.
async function myLinkSummary(l) {
  const el = document.getElementById('ml-who-' + l.id);
  if (!el) return;
  let d;
  try { d = await (await fetch('/api/entity?limit=3&name=' + encodeURIComponent(l.contact))).json(); }
  catch (e) { el.textContent = ''; return; }
  if (!d || !d.found) { el.textContent = 'Not found in the database any more.'; return; }
  const ex = (d.connections || []).map(c => escHtml(c.label || c.name)
    + (c.relation_label ? ' <span style="opacity:.7">(' + escHtml(c.relation_label) + ')</span>' : '')).join(', ');
  el.innerHTML = 'In database: <strong>' + escHtml(d.name) + '</strong> — ' + (d.total_connections || 0)
    + ' connection' + (d.total_connections === 1 ? '' : 's') + (ex ? ', e.g. ' + ex : '')
    + '. Not your contact? Use “Wrong person”.';
}

function myLinkWhois(id, btn) {
  const l = _myLinksById[id];
  if (!l) return;
  whoisTriggerEl = btn;
  whoisTriggerFallback = null;
  openWhoisModal(l.contact);
}

async function myLinksAccept() {
  const r = await fetch('/api/agreement/accept', { method: 'POST' });
  if (r.ok) myLinksLoad();
}

async function myLinkVisibility(id, visibility) {
  const r = await fetch(`${ML_BASE}/${id}`, { method: 'PATCH', headers: { 'Content-Type': 'application/json' },
                                                body: JSON.stringify({ visibility }) });
  const d = await r.json().catch(() => ({}));
  if (!r.ok) { alertLike(d.error || 'Could not change that link.'); return; }
  myLinksLoad();
}

async function myLinkWrongPerson(id, btn) {
  btn.disabled = true;
  const r = await fetch(`${ML_BASE}/${id}/wrong-person`, { method: 'POST' });
  if (!r.ok) { btn.disabled = false; alertLike('Could not change that link.'); return; }
  myLinksLoad();
}

async function myLinkDelete(id, btn) {
  btn.disabled = true;
  const r = await fetch(`${ML_BASE}/${id}`, { method: 'DELETE' });
  if (!r.ok) { btn.disabled = false; alertLike('Could not delete that link.'); return; }
  myLinksLoad();
}

function alertLike(msg) {
  const el = document.getElementById('mylinks-summary');
  el.textContent = msg; el.style.color = '#f85149';
  setTimeout(() => { el.style.color = ''; myLinksLoad(); }, 4000);
}

async function myReach() {
  const target = document.getElementById('reach-target').value.trim();
  const out = document.getElementById('reach-result');
  if (!target) return;
  out.textContent = 'Searching your links…';
  const r = await fetch('/api/my/reach?target=' + encodeURIComponent(target));
  const d = await r.json().catch(() => ({}));
  if (!r.ok || d.error) { out.textContent = d.error || d.detail || 'Search failed.'; return; }
  if (!d.paths || !d.paths.length) { mlSet(out, escHtml(d.note || 'No route found from your links.')); return; }
  mlSet(out, d.paths.map((p, i) =>
    `<div style="margin:4px 0;"><strong>${i === 0 ? 'Best route' : 'Alternative'}</strong> (${p.length} step${p.length === 1 ? '' : 's'}, via ${p.via_affiliation ? 'your time at ' + escHtml(p.path[0].affiliation ? (p.path[0].affiliation.org + (p.path[0].affiliation.years ? ' (' + p.path[0].affiliation.years + ')' : '')) : p.via_affiliation) : escHtml(p.via_contact)}): `
    + p.path.map(s => s.you ? '<strong>You</strong>' : escHtml(s.label || s.node)).join(' → ') + '</div>').join(''));
}

// "Which worlds do your links reach?" -- descriptive, no ranking (worlds.py).
async function myWorlds() {
  const out = document.getElementById('worlds-result');
  out.textContent = 'Looking up your worlds…';
  const r = await fetch('/api/my/worlds').catch(() => null);
  const d = r ? await r.json().catch(() => ({})) : {};
  if (!r || !r.ok || d.error) { out.textContent = d.error || d.detail || 'Could not work this out right now.'; return; }
  const addMore = 'Use <strong>Check My Contacts</strong> above: your address book is checked in your browser and never uploaded or stored. '
    + 'You choose which matches to add, and whether each one is visible to other members.';
  if (!d.worlds.length) {
    out.innerHTML = (d.links ? `None of your ${d.links} link${d.links === 1 ? '' : 's'} sits in a world yet. ` : 'You have no links in the graph yet. ') + addMore;
    return;
  }
  const n = d.worlds.length;
  const list = (a) => a.map(escHtml).join(', ');
  out.innerHTML = `<div style="margin:6px 0;">Your ${d.links} link${d.links === 1 ? '' : 's'} reach <strong>${n}</strong> of the network's ${d.total_worlds} worlds.`
    + (d.outside ? ` ${d.outside} sit outside any world.` : '') + '</div>'
    + d.worlds.map(w => `<div style="margin:8px 0;padding:6px 8px;border-left:3px solid #1f6feb;">`
      + `<div><strong>${w.orgs.length ? list(w.orgs.slice(0, 3)) : 'A world of ' + w.people.toLocaleString() + ' people'}</strong>`
      + ` <span style="color:#8b949e;font-size:0.8rem;">${w.people.toLocaleString()} people</span></div>`
      + (w.names.length ? `<div style="font-size:0.85rem;">Best-known: ${list(w.names)}</div>` : '')
      + `<div style="font-size:0.85rem;">You reach it through ${list(w.via)}${w.links > w.via.length ? ` and ${w.links - w.via.length} more` : ''}.</div></div>`).join('')
    + `<div class="psi-note" style="font-size:0.8rem;">Worlds are found by the network itself, not by us: groups whose members link mostly to each other. `
    + `Each is named by the organizations most typical of it. Contacts with common names may land on a namesake; fix those in My links with "Wrong person". `
    + `Updated ${escHtml(d.generated || '')}.</div>`
    + `<div class="psi-note" style="font-size:0.8rem;">To reach more worlds: ${addMore}</div>`;
}

async function myLinksExisting(yes) {
  const r = await fetch(ML_BASE + '/existing', {method: 'POST', headers: {'Content-Type': 'application/json'},
                                                   body: JSON.stringify({make_visible: !!yes})}).catch(() => null);
  const d = r ? await r.json().catch(() => ({})) : {};
  const ask = document.getElementById('ml-existing-ask');
  if (ask) ask.innerHTML = yes ? `Done: ${d.made_visible || 0} link(s) are now visible.` : 'OK, they stay private. You can make any of them visible later.';
  myLinksLoad();
}

// A self-reported link in a path: either person can hide it, anyone can report it.
async function selfLinkHide(a, b, el) {
  if (!confirm(`Hide the self-reported link between ${a} and ${b}?\n\nOK hides this link. To hide every user-added link about you, use "Hide all about me".`)) return;
  const r = await fetch('/api/links/hide-about-me', {method: 'POST', headers: {'Content-Type': 'application/json'},
                                                     body: JSON.stringify({a: a, b: b, everything: false})}).catch(() => null);
  const d = r ? await r.json().catch(() => ({})) : {};
  el.outerHTML = `<span style="color:#8b949e;font-size:0.75rem;">${escHtml(d.message || 'Could not hide it.')}</span>`;
}
async function selfLinkHideAll(me, other, el) {
  if (!confirm(`Hide every user-added link about ${me}? Links from public records are not affected.`)) return;
  const r = await fetch('/api/links/hide-about-me', {method: 'POST', headers: {'Content-Type': 'application/json'},
                                                     body: JSON.stringify({a: me, b: other, everything: true})}).catch(() => null);
  const d = r ? await r.json().catch(() => ({})) : {};
  el.outerHTML = `<span style="color:#8b949e;font-size:0.75rem;">${escHtml(d.message || 'Could not hide them.')}</span>`;
}
async function selfLinkReport(a, b, el) {
  const r = await fetch('/api/links/report', {method: 'POST', headers: {'Content-Type': 'application/json'},
                                              body: JSON.stringify({subject: a, contact: b, reason: 'reported from a path'})}).catch(() => null);
  el.outerHTML = `<span style="color:#8b949e;font-size:0.75rem;">${r && r.ok ? 'Reported for review.' : 'Could not report it.'}</span>`;
}
function selfLinkActions(prev, step) {
  const a = prev.node || prev.label, b = step.node || step.label;
  const q = x => escHtml(JSON.stringify(x));
  return ' <span class="self-link-actions" style="font-size:0.72rem;color:#8b949e;">self-reported · '
    + `<a href="#" onclick="selfLinkHide(${q(a)}, ${q(b)}, this);return false;" title="You are one of these two people">this is me — hide it</a> · `
    + `<a href="#" onclick="selfLinkHideAll(${q(b)}, ${q(a)}, this);return false;" title="Hide every user-added link about ${escHtml(b)}">hide all about ${escHtml(b)}</a> · `
    + `<a href="#" onclick="selfLinkReport(${q(a)}, ${q(b)}, this);return false;">report</a></span>`;
}

// --- Where have you been? / N steps from / who from your world (contrib.py) ---
let placeTimer = null, placeSeq = 0;
function placeSuggest() {
  clearTimeout(placeTimer);
  const q = document.getElementById('place-org').value.trim();
  if (q.length < 2) return;
  placeTimer = setTimeout(async () => {
    const mine = ++placeSeq;
    const r = await fetch('/api/search?q=' + encodeURIComponent(q)).catch(() => null);
    if (!r || !r.ok || mine !== placeSeq) return;
    const items = await r.json().catch(() => []);
    // Biggest first among the matches: plain "General Motors" is a thin
    // duplicate of "General Motors Company", but an exact name match ranks it
    // first in the shared search (2026-12-10).
    const top = (items || []).slice(0, 15).map((it, i) => [it, i])
      .sort((a, b) => ((b[0].degree || 0) - (a[0].degree || 0)) || (a[1] - b[1])).map(x => x[0]);
    document.getElementById('place-org-list').innerHTML = top
      .map(it => `<option value="${escHtml(it.canonical || it.name)}">`).join('');
  }, 250);
}
async function contribLoad() {
  let r;
  try { r = await fetch('/api/my/affiliations'); } catch (e) { return; }
  if (!r.ok) return;   // not in this beta
  const d = await r.json();
  document.getElementById('ml-card-places').style.display = 'block';
  document.getElementById('place-list').innerHTML = (d.affiliations || []).map(a =>
    `<div style="display:flex;gap:8px;align-items:center;padding:2px 0;"><span style="flex:1">${escHtml(a.label)}`
    + (a.years ? ` <span style="color:#8b949e">(${escHtml(a.years)})</span>` : ' <span style="color:#8b949e">(no years)</span>')
    + `</span><button class="add-me-btn" title="Delete" onclick="placeDelete(${a.id})">✕</button></div>`).join('');
  contribStart();
}
async function placeAdd() {
  const org = document.getElementById('place-org').value.trim();
  const from = document.getElementById('place-from').value, to = document.getElementById('place-to').value;
  const msg = document.getElementById('place-msg');
  if (!org) { msg.textContent = 'Type an organization or school and pick it from the list.'; return; }
  const body = {org: org, start_year: from ? parseInt(from, 10) : null, end_year: to ? parseInt(to, 10) : null};
  const r = await fetch('/api/my/affiliations', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)});
  const d = await r.json().catch(() => ({}));
  if (!r.ok || !d.success) { msg.textContent = d.error || 'Could not add that place.'; return; }
  msg.textContent = 'Added. Working out your distances…';
  ['place-org', 'place-from', 'place-to'].forEach(id => document.getElementById(id).value = '');
  contribLoad();
}
async function placeDelete(id) {
  await fetch('/api/my/affiliations/' + id, {method: 'DELETE'});
  contribLoad();
}
async function contribStart() {
  const out = document.getElementById('start-result');
  out.innerHTML = '<div class="psi-note">Working out how far you are from some well-known people…</div>';
  const r = await fetch('/api/my/start').catch(() => null);
  const d = r && r.ok ? await r.json().catch(() => null) : null;
  document.getElementById('place-msg').textContent = '';
  if (!d) { out.innerHTML = ''; return; }
  let h = '';
  if (!d.n_links && !d.n_places) {
    out.innerHTML = '<div class="psi-note">Add a place above (or a contact under Your links) to see how close you are to some well-known people.</div>';
    return;
  }
  const deg = (d.degrees || []).filter(x => x.steps);
  if (deg.length) {
    h += '<div style="margin:6px 0 2px;"><strong>You are …</strong></div>';
    h += deg.map(x => {
      const usable = x.band === 'Strong' || x.band === 'Plausible';
      const route = x.path.map(s => s.you ? 'You' : (s.label || s.node)).join(' → ');
      return `<div style="padding:2px 0;" title="${escHtml(route)}"><strong>${x.steps} step${x.steps === 1 ? '' : 's'}</strong> from ${escHtml(x.label)}`
        + (usable ? ' <span style="color:#3fb950;font-size:0.8rem;">(a route good enough to ask for an introduction)</span>'
                  : ' <span style="color:#8b949e;font-size:0.8rem;">(a long-shot route — fun to know, hard to use)</span>')
        + `<div class="psi-note" style="margin:0 0 0 12px;font-size:0.78rem;">${escHtml(route)}</div></div>`;
    }).join('');
  } else if ((d.degrees || []).length) {
    h += '<div class="psi-note">No route yet from your links and places to the well-known people we checked. Add another place or contact.</div>';
  }
  const world = (d.world || []).filter(w => w.count);
  if (world.length) {
    h += '<div style="margin:10px 0 2px;"><strong>Who from your world is in here</strong></div>';
    h += world.map(w => `<div style="padding:3px 0;">${w.count.toLocaleString()} ${w.count === 1 ? 'person' : 'people'} from `
      + `${escHtml(w.label)}${w.same_years ? ' in your years (' + escHtml(w.years) + ')' : ''}: `
      + w.people.map(p => escHtml(p.label || p.name)).join(', ') + (w.count > w.people.length ? ', …' : '')
      + '</div>').join('');
  }
  out.innerHTML = h;
}

// --- Explore records (detail tables, Phase 2 preview) ----------------------
const DETAIL_COLS = {
  usd: '$', n: 'Count', donor: 'Donor', committee: 'Committee', committees: 'Committee(s)', candidate: 'Candidate',
  employer: 'Employer', occupation: 'Occupation', state: 'State', cycles: 'Cycles', other: 'Name', kind: 'Kind',
  purpose: 'Purpose', person: 'Person', org: 'Organization', titles: 'Title(s)', sources: 'Source(s)', year: 'Year',
  years: 'Years', status: 'Status', insider: 'Insider', company: 'Company', trades: 'Trades',
  shares: 'Shares', largest: 'Largest trade', last: 'Last', joint: 'Joint filing', unpriced: 'Unpriced',
  lobbyist: 'Lobbyist', client: 'Client', registrant: 'Firm', issues: 'Issues', covered_position: 'Former post',
};
const DETAIL_SECTIONS = {
  donors: 'Biggest donors', gave: 'Gave to', received: 'Received from', paid: 'Paid', paid_by: 'Paid by',
  people: 'People with a role here', roles: 'Roles', as_client: 'Lobbying for this client',
  at_company: "Insiders' stock trades (SEC)", by_person: 'Own stock trades (SEC)',
  as_registrant: 'Lobbying by this firm', as_lobbyist: 'Lobbying by this person',
};
function detailFmt(k, v) {
  if (v === null || v === undefined) return '';
  if (k === 'usd') return '$' + Math.round(v).toLocaleString();
  if (k === 'titles' || k === 'sources' || k === 'issues' || k === 'committees' || k === 'recorded_as') return escHtml(String(v).split(',').join(', '));
  return escHtml(String(v));
}
function detailTable(rows) {
  if (!rows || !rows.length) return '<div style="color:#8b949e;">None found.</div>';
  const cols = Object.keys(rows[0]).filter(k => k !== 'cmte_id' && k !== 'donor_type' && rows.some(r => r[k] !== '' && r[k] !== null));
  return '<table style="border-collapse:collapse;font-size:0.8rem;width:100%;"><tr>'
    + cols.map(c => `<th style="text-align:left;border-bottom:1px solid #30363d;padding:2px 6px;">${DETAIL_COLS[c] || escHtml(c)}</th>`).join('')
    + '</tr>' + rows.map(r => '<tr>' + cols.map(c =>
        `<td style="padding:2px 6px;border-bottom:1px solid #21262d;${c === 'usd' ? 'text-align:right;white-space:nowrap;' : ''}">${detailFmt(c, r[c])}</td>`).join('') + '</tr>').join('')
    + '</table>';
}
async function myDetail() {
  const name = document.getElementById('detail-name').value.trim();
  const kind = document.getElementById('detail-kind').value;
  const out = document.getElementById('detail-result');
  if (name.length < 2) return;
  out.textContent = 'Looking up…';
  const r = await fetch(`/api/my/detail?kind=${encodeURIComponent(kind)}&name=${encodeURIComponent(name)}`);
  const d = await r.json().catch(() => ({}));
  if (!r.ok) { out.textContent = d.error || d.detail || 'Lookup failed.'; return; }
  if (d.refused) { out.textContent = d.refused; return; }
  if (d.loading) { out.textContent = 'The records are still loading on the server (a few minutes after each update). Try again shortly.'; return; }
  let html = d.resolved && d.resolved.toLowerCase() !== name.toLowerCase()
    ? `<div style="margin-bottom:4px;">Matched <strong>${escHtml(d.resolved)}</strong> and its other spellings.</div>` : '';
  if (d.matched_as) html += `<div style="margin-bottom:4px;">FEC lists this candidate as <strong>${escHtml(d.matched_as)}</strong>.</div>`;
  const res = d.result;
  if (kind === 'donors') {
    const c = res.committees || [];
    html += c.length ? `<div>${c.length} committee${c.length === 1 ? '' : 's'}: ${c.slice(0, 8).map(x => escHtml(x.committee) + (x.linked ? ` (${escHtml(x.role.replace('_', ' '))}: ${escHtml(x.linked)})` : '')).join('; ')}${c.length > 8 ? '; …' : ''}</div>`
      + `<div style="margin:2px 0 6px;">Itemised donors on file: ${(res.total_donors || 0).toLocaleString()}, $${Math.round(res.total_usd || 0).toLocaleString()} in all (donors of $10K+ in a cycle, or verified public figures).</div>`
      + detailTable(res.donors) : '<div>No FEC committee found under that name.</div>';
  } else if (Array.isArray(res)) {
    html += detailTable(res);
  } else {
    for (const [k, rows] of Object.entries(res || {})) {
      if (!Array.isArray(rows) || !rows.length) continue;
      html += `<div style="margin:8px 0 2px;"><strong>${DETAIL_SECTIONS[k] || escHtml(k)}</strong> (${rows.length}${rows.length >= 25 && k !== 'people' && k !== 'roles' ? '+' : ''})</div>` + detailTable(rows);
    }
    if (!Object.values(res || {}).some(v => Array.isArray(v) && v.length)) html += '<div>Nothing found under that name.</div>';
  }
  if (d.suggestions && d.suggestions.length)
    html += '<div style="margin-top:6px;">Did you mean: ' + d.suggestions.map(s =>
      `<a href="#" onclick="document.getElementById('detail-name').value=${escHtml(JSON.stringify(s))};myDetail();return false;">${escHtml(s)}</a>`).join(' · ') + '</div>';
  mlSet(out, html);
}

// --- Ask a question (Phase 3: plain-English questions over the tools) --------
Object.assign(DETAIL_COLS, {
  name: 'Name', sci: 'SCI', connections: 'Connections', tie: 'Tie', contact: 'Your contact', tie_to: 'Tied to',
  via: 'Through', contact_tie_to_via: 'Their tie', via_tie_to_target: 'Tie onward', tie_to_a: 'Tie to first',
  tie_to_b: 'Tie to second', in_database: 'In database', visibility: 'Visibility', recorded_as: 'Recorded as',
});
const ASK_TOOLS = {
  search_names: 'Name search', entity: 'Who is', path: 'Connections', my_reach: 'Your routes to',
  my_contacts: 'Your contacts', my_contacts_near: 'Your contacts near', my_contacts_ties: "Your contacts' ties",
  common_connections: 'In common', donors_to: 'Donors to', donations_by: 'Donations by', pac_money: 'PAC money of',
  campaign_vendors: 'Campaign vendors of', leadership: 'Board & officers of', lobbying: 'Lobbying by / for',
  insider_trades: 'Insider trades of',
};
const ASK_DETAIL_TOOLS = ['donors_to', 'donations_by', 'pac_money', 'campaign_vendors', 'leadership', 'lobbying',
                          'insider_trades'];
function askExample(a) { document.getElementById('ask-q').value = a.textContent; myAsk(); return false; }
function askRoutes(routes) {
  if (!routes || !routes.length) return '<div style="color:#8b949e;">No route found.</div>';
  return routes.map(p => '<div style="margin:3px 0;">' + p.route.map((s, i) =>
    (s.name === 'You' ? '<strong>You</strong>' : escHtml(s.name))
    + (i < p.route.length - 1 ? ` <span style="color:#8b949e;">&mdash; ${escHtml(s.tie_to_next || 'link')} &rarr;</span> ` : '')).join('')
    + (p.odds ? ` <span style="color:#8b949e;">(${escHtml(p.odds)})</span>` : '') + '</div>').join('');
}
function askSections(obj) {
  let html = '';
  for (const [k, v] of Object.entries(obj || {})) {
    if (!Array.isArray(v) || !v.length) continue;
    const rows = v.filter(x => x && typeof x === 'object');
    html += `<div style="margin:6px 0 2px;"><strong>${DETAIL_SECTIONS[k] || escHtml(k.replace(/_/g, ' '))}</strong> (${v.length})</div>`
      + (rows.length ? detailTable(rows.map(r => Object.fromEntries(Object.entries(r).map(([c, x]) =>
          [c, typeof x === 'boolean' ? (x ? 'yes' : 'no') : (Array.isArray(x) ? x.join(', ') : x)])))) : escHtml(v.join(', ')));
  }
  return html || '<div style="color:#8b949e;">Nothing found.</div>';
}
function askCall(c) {
  const what = Object.values(c.input || {}).filter(Boolean).join(' / ');
  let body;
  const r = c.result || {};
  if (c.error) body = `<div style="color:#8b949e;">${escHtml(c.error)}</div>`;
  else if (ASK_DETAIL_TOOLS.includes(c.tool)) {
    if (r.refused) body = `<div>${escHtml(r.refused)}</div>`;
    else if (Array.isArray(r.result)) body = detailTable(r.result);
    else body = askSections(r.result);
  } else if (r.routes) body = askRoutes(r.routes);
  else body = askSections(r);
  return `<details style="margin:2px 0;"><summary>${escHtml(ASK_TOOLS[c.tool] || c.tool)}${what ? ': ' + escHtml(what) : ''}</summary>`
    + `<div style="margin:2px 0 6px 14px;">${body}</div></details>`;
}
function askCapabilities(d) {
  return '<div style="margin-top:6px;"><strong>What I can answer:</strong>' + (d.capabilities || []).map(([g, items]) =>
    `<div style="margin-top:4px;">${escHtml(g)}</div><ul style="margin:2px 0 0 18px;padding:0;">`
    + items.map(i => `<li>${escHtml(i)}</li>`).join('') + '</ul>').join('')
    + (d.not_available ? `<div style="margin-top:4px;color:#8b949e;">${escHtml(d.not_available)}</div>` : '') + '</div>';
}
async function myAsk() {
  const q = document.getElementById('ask-q').value.trim();
  const out = document.getElementById('ask-result');
  const btn = document.getElementById('ask-btn');
  if (q.length < 3) return;
  btn.disabled = true;
  out.textContent = 'Thinking… (usually 5–20 seconds)';
  let d = {};
  try {
    const r = await fetch('/api/my/ask', {method: 'POST', headers: {'Content-Type': 'application/json'},
                                          body: JSON.stringify({question: q})});
    d = await r.json().catch(() => ({}));
    if (!r.ok && !d.answer) d = {status: 'error', answer: d.error || d.detail || 'Something went wrong.'};
  } catch (e) { d = {status: 'error', answer: 'Network error. Please try again.'}; }
  btn.disabled = false;
  let html = `<div style="white-space:pre-wrap;margin-bottom:6px;">${escHtml(d.answer || '')}</div>`;
  const u = d.unanswerable;
  if (u && u.closest && u.closest.length)
    html += '<div>You could ask: ' + u.closest.map(s =>
      `<a href="#" onclick="return askExample(this)">${escHtml(s)}</a>`).join(' · ') + '</div>';
  if (d.capabilities && d.status !== 'limit' && d.status !== 'paused') html += askCapabilities(d);
  if (d.calls && d.calls.length)
    html += `<div style="margin-top:8px;color:#8b949e;">Records used (${d.calls.length} lookup${d.calls.length === 1 ? '' : 's'}):</div>`
      + d.calls.map(askCall).join('');
  if (d.id) html += `<div id="ask-fb" style="margin-top:8px;">Was this helpful?
      <button class="secondary-btn" onclick="askFeedback(${d.id}, true)">Yes</button>
      <button class="secondary-btn" onclick="askFeedback(${d.id}, false)">No</button></div>`;
  if (d.meta) html += `<div style="margin-top:4px;font-size:0.75rem;color:#8b949e;">admin: $${(d.meta.cost_usd ?? 0).toFixed(4)} · ${d.meta.steps} steps · ${(d.meta.ms / 1000).toFixed(1)} s · ${escHtml(d.meta.model || '')}${d.meta.flags && Object.keys(d.meta.flags).length ? ' · flags ' + escHtml(JSON.stringify(d.meta.flags)) : ''}</div>`;
  mlSet(out, html);
}
async function askFeedback(id, helpful, note) {
  const fb = document.getElementById('ask-fb');
  if (!helpful && note === undefined) {
    fb.innerHTML = 'Sorry about that. What were you hoping to find? (optional) '
      + '<input id="ask-fb-note" type="text" maxlength="1000" style="min-width:220px;"> '
      + `<button class="secondary-btn" onclick="askFeedback(${id}, false, document.getElementById('ask-fb-note').value)">Send</button>`;
    return;
  }
  await fetch(`/api/my/ask/${id}/feedback`, {method: 'POST', headers: {'Content-Type': 'application/json'},
                                             body: JSON.stringify({helpful, note: note || null})}).catch(() => {});
  fb.textContent = 'Thanks, noted.';
}

document.addEventListener('DOMContentLoaded', myLinksLoad);

async function doLinkedInImport(input) {
  const file = input.files[0];
  if (!file) return;
  const lines = (await file.text()).split(/\r?\n/).filter(l => l.trim());
  // LinkedIn's Connections.csv starts with several "Notes:" preamble lines
  // explaining the export before the real header row -- find the header by
  // its known columns rather than assuming a fixed line number, so a future
  // LinkedIn export-format tweak (extra/fewer notes lines) doesn't silently
  // break this.
  const headerIdx = lines.findIndex(l => /first\s*name/i.test(l) && /last\s*name/i.test(l));
  if (headerIdx === -1) {
    const result = document.getElementById('psi-result');
    result.style.display = 'inline-block';
    result.style.color = '#f85149';
    result.textContent = "Error: this doesn't look like a LinkedIn Connections.csv export (no First Name/Last Name header found).";
    return;
  }
  const { names, info } = contactPsiNamesAndInfo(contactPsiParseFile(lines.slice(headerIdx).join('\n')).contacts);
  input.value = '';
  await checkContacts(names, 'No connections found in file', 'linkedin', info);
}

async function pickContactsNative() {
  let contacts;
  try {
    contacts = await navigator.contacts.select(['name'], { multiple: true });
  } catch (error) {
    if (error && error.name === 'AbortError') return; // user cancelled the picker -- not an error
    const result = document.getElementById('psi-result');
    result.style.display = 'inline-block';
    result.style.color = '#f85149';
    result.textContent = 'Error: ' + error.message;
    return;
  }
  // Each contact's `name` property is itself an array (a contact can have
  // more than one name value); flatten and take every non-empty one.
  const names = contacts.flatMap(c => (c.name || []).filter(n => n && n.trim().length > 3));
  await checkContacts(names, 'No named contacts selected');
}

// "Done" on the match list: close it and show the result in My links. Nothing
// is lost -- every contact already added is saved; unanswered rows just go.
function psiDone(summary) {
  const result = document.getElementById('psi-result');
  psiCandidates = {};
  if (summary) {
    result.innerHTML = escHtml(summary)
      + ' <button class="add-me-btn" onclick="psiDone()">✕ Clear</button>';
  } else {
    result.innerHTML = '';
    result.style.display = 'none';
  }
  if (myLinksEnabled) {
    myLinksLoad();
    myLinksToggle(true);
    const sec = document.getElementById('mylinks-section');
    if (sec && sec.style.display !== 'none') sec.scrollIntoView({ behavior: 'smooth', block: 'start' });
  }
}

// A match-list row is answered once its contact is added or marked "None of
// these": its other buttons go, and when no row is left the list closes
// itself (2026-10-20: it used to stay on the page until "Done").
function psiRowAnswered(row) {
  if (row) row.querySelectorAll('button:not(.whois-btn), select').forEach(el => el.remove());
  const result = document.getElementById('psi-result');
  const open = [...result.querySelectorAll('.psi-row')].filter(r => r.querySelector('button:not(.whois-btn)')).length;
  const summary = document.getElementById('add-me-summary');
  if (open && summary)
    summary.textContent = `${addMeSubmittedCount} added so far. ${open} more to answer ("+ Add me" or "None of these"), or press Done.`;
  if (!open) {
    const n = addMeSubmittedCount;
    psiDone(`Contact check finished: ${n} contact${n === 1 ? '' : 's'} added. They're under Your links in My links.`);
  }
}

async function checkContacts(names, emptyMessage, source = 'contacts', contactInfo = {}) {
  const btn = document.getElementById('psi-btn');
  const result = document.getElementById('psi-result');
  const loading = document.getElementById('psi-loading');
  btn.disabled = true;
  result.style.display = 'inline-block';
  result.style.color = '';
  result.textContent = '';
  // This can take a while (chunked OPRF round-trips over potentially
  // thousands of contacts) -- show a visible in-progress state instead of
  // leaving the result area blank with only the disabled button as a cue.
  // Kept in a separate element from #psi-result (not just prefixed onto it)
  // so callers that key off #psi-result's emptiness as an "are we done yet"
  // signal -- e.g. webapp/tests/e2e/smoke.py's wait_for_function -- still
  // see it as empty for the whole in-progress window, not just the instant
  // before this function starts.
  loading.style.display = 'inline-block';
  loading.innerHTML = `<span class="psi-spinner"></span> Checking ${names.length} contact${names.length === 1 ? '' : 's'}…`;
  try {
    if (!names.length) throw new Error(emptyMessage);
    if (window.HC_GUEST) {
      // guests pass the bot check before the server evaluates anything
      const hs = await fetch('/api/human/status').then(r => r.json()).catch(() => ({ ok: true }));
      if (!hs.ok && !(await hcHumanCheck('psi-result'))) throw new Error('The quick check didn’t finish. Please try again.');
      loading.style.display = 'inline-block';
    }
    // contactInfo (company/position from the file) never leaves the browser:
    // it only ranks same-named people. (Until 2026-11-17 it was shadowed by
    // the manifest metadata here and silently ignored.)
    const { candidates, gaveUp: shardsGaveUp, shardsTotal } =
      await contactPsiMatch(names, contactInfo, html => { loading.innerHTML = html; });
    const tierLabel = { exact: 'Definite', phonetic: 'Likely', possible: 'Possible' };
    const matchedContacts = Object.keys(candidates);
    const rankedFor = contact => candidates[contact];
    const fromLabel = source === 'linkedin' ? 'LinkedIn' : 'Your file';
    psiCandidates = {};
    const warningHtml = shardsGaveUp > 0
      ? `<div style="color:#d29922;margin-top:6px;">Note: ${shardsGaveUp} of ${shardsTotal} lookup shard${shardsGaveUp === 1 ? '' : 's'} `
        + `couldn’t be reached after retrying — a few matches may be missing. Try again in a moment for a complete check.</div>`
      : '';
    if (!matchedContacts.length) {
      result.innerHTML = `Checked ${names.length} contact${names.length === 1 ? '' : 's'} privately — no matches found` + warningHtml;
    } else {
      let addableCount = 0;
      const rows = matchedContacts.map((contact, rowIdx) => {
        const cands = rankedFor(contact);
        psiCandidates[rowIdx] = cands;
        const top = cands[0];
        const info = contactInfo[contact] || {};
        // "Add all" only takes rows where the pick isn't a guess between namesakes
        const confident = contactPsiConfident(cands);
        if (confident) addableCount++;
        const pick = cands.length === 1
          ? `<strong>${escHtml(top.name)}</strong>`
          : `<select class="psi-pick" onchange="psiPickChanged(this)" aria-label="Which ${escHtml(contact)}?">`
            + cands.map((c, i) => `<option value="${i}">${escHtml(c.name)}${c.org >= 0.5 ? ' ★' : ''}</option>`).join('')
            + '</select>';
        // guests (2026-12-31) can't add links, only start a path from a match;
        // builders get both
        const guestOnly = window.HC_GUEST && !window.HC_BUILDER;
        const startBtn = window.HC_GUEST
          ? ` <button class="add-me-btn" onclick="psiStartFrom(this)">Start my path here</button>` : '';
        const addBtn = (top.tier === 'possible' || guestOnly) ? startBtn :
          ` <button class="add-me-btn${confident ? '' : ' psi-unsure'}" data-name="${escHtml(top.name)}" data-source="${source}" onclick="submitAddMe(this)">+ Add me</button>` + startBtn;
        const noneBtn = (myLinksEnabled && !guestOnly)
          ? ` <button class="add-me-btn psi-none-btn" data-contact="${escHtml(contact)}" data-source="${source}" onclick="psiNoneOfThese(this)">None of these</button>`
          : '';
        const whois = ` <button class="whois-btn" title="Who is this?" aria-label="Who is this?" onclick="psiWhois(this)">ⓘ</button>`;
        let note = '';
        if (info.company || info.position) {
          note = `${fromLabel}: ${escHtml([info.company, info.position].filter(Boolean).join(' — '))}`;
          if (info.company && top.org < 0.5)
            note += cands.length > 1 ? ' · none of these names mention that company — check ⓘ before adding'
                                     : ' · check ⓘ that this is the same person';
        } else if (cands.length > 1) {
          note = `${cands.length} people share this name — pick the right one (ⓘ shows who each is)`;
        }
        return `<div class="psi-row" data-row="${rowIdx}">${escHtml(contact)} → ${pick} `
          + `<span class="psi-tier" style="color:#8b949e">(${tierLabel[top.tier]})</span>${whois}${addBtn}${noneBtn}`
          + (note ? `<div class="psi-note" style="margin:0 0 4px 1.2em;">${note}</div>` : '') + '</div>';
      }).join('');
      const guestOnly = window.HC_GUEST && !window.HC_BUILDER;
      const selectAllBtn = (addableCount > 1 && !guestOnly)
        ? ` <button id="select-all-btn" class="add-me-btn" onclick="selectAllAddMe()">✓ Add all ${addableCount} clear matches</button>`
        : '';
      addMeSubmittedCount = 0;
      const doneBtn = ` <button class="add-me-btn" onclick="psiDone()" title="Close this list; your added contacts are in My links">Done</button>`;
      const howTo = guestOnly
        ? `Pick someone you know and press "Start my path here", then choose who you want to reach. `
          + `To add these people to the network for everyone, <a href="/builders">become a builder</a>.`
        : `Only use "+ Add me" for people who’d actually take your call today — not a casual or stale contact you just happen to have saved.`;
      result.innerHTML = `<strong>${matchedContacts.length} of ${names.length} contact${names.length === 1 ? '' : 's'} found:</strong>${selectAllBtn}${doneBtn}`
        + `<div class="psi-note" style="margin:6px 0;">${howTo}</div>`
        + rows + warningHtml
        + `<div style="margin-top:8px;">${doneBtn}</div>`;
    }
  } catch (error) {
    result.textContent = 'Error: ' + error.message;
    result.style.color = '#f85149';
  } finally { btn.disabled = false; loading.style.display = 'none'; }
}

// --- Homepage crawlie ticker ---
window.state = window.state || {};
window.state.crawlieFacts = [];
window.state.crawlieIdx = 0;

async function loadCrawlie() {
  try {
    const res = await fetch('/api/crawlie');
    const data = await res.json();
    window.state.crawlieFacts = data.facts || [];
    if (window.state.crawlieFacts.length) {
      renderCrawlie();
      setInterval(advanceCrawlie, 7000);
    }
  } catch (e) {
    // fail silently -- the ticker is a nice-to-have, never block the page on it
  }
}

function renderCrawlie() {
  const el = document.getElementById('crawlie-text');
  if (!el || !window.state.crawlieFacts.length) return;
  el.innerHTML = escHtml(window.state.crawlieFacts[window.state.crawlieIdx]);
}

function advanceCrawlie() {
  const el = document.getElementById('crawlie-text');
  if (!el || !window.state.crawlieFacts.length) return;
  el.classList.add('fading');
  setTimeout(() => {
    window.state.crawlieIdx = (window.state.crawlieIdx + 1) % window.state.crawlieFacts.length;
    renderCrawlie();
    el.classList.remove('fading');
  }, 400);
}

async function submitQaQuestion() {
  const input = document.getElementById('qa-ask-input');
  const emailInput = document.getElementById('qa-ask-email');
  const status = document.getElementById('qa-ask-status');
  const btn = document.getElementById('qa-ask-btn');
  const question = input.value.trim();
  status.className = '';
  if (question.length < 5) {
    status.textContent = 'Ask a real question — a few more words please.';
    status.className = 'err';
    return;
  }
  btn.disabled = true;
  try {
    const res = await fetch('/api/ask-question', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ question: question, email: emailInput.value.trim() || null })
    });
    const d = await res.json();
    if (d.success) {
      status.textContent = d.message;
      status.className = 'ok';
      input.value = '';
      emailInput.value = '';
    } else {
      status.textContent = 'Error: ' + (d.error || 'submission failed');
      status.className = 'err';
    }
  } catch (e) {
    status.textContent = 'Network error: ' + e.message;
    status.className = 'err';
  } finally {
    btn.disabled = false;
  }
}

loadCrawlie();
initContactCheckUI();
</script>
</body>
</html>
"""


# Builders (2026-12-31) manage their links through /api/builder/links/..., the
# same handlers as /api/my/links/...: Cloudflare Access still covers /api/my
# (members), and builders have no Access login. _ml_guard accepts a builder
# session on these paths only.
def _add_builder_link_routes():
    from fastapi.routing import APIRoute
    for r in list(app.routes):
        if isinstance(r, APIRoute) and r.path.startswith("/api/my/links"):
            app.add_api_route(r.path.replace("/api/my/links", "/api/builder/links", 1), r.endpoint,
                              methods=list(r.methods), include_in_schema=False)


_add_builder_link_routes()

if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=8000)
