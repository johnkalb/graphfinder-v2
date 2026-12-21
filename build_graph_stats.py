"""Nightly network and dataset statistics for crawlie facts (2026-09-28).

Runs in rebuild_and_deploy.py after build_search_from_scored.py (cwd = the
build dir, like the other build steps) and writes webapp/data/graph_stats.json,
which build_crawlie_facts.py turns into sentences. Nothing here is served by
the webapp.

  separation  BFS from a uniform random sample of ALL people in the connected
              network (not gated on any trait -- the selection-bias trap that
              sank the per-school reach stats, see memory "education backfill").
              "Steps" = person-to-person steps (2026-10-30): two people who
              share a board, employer, school or film are 1 step apart, and an
              organization-to-organization link counts as a step of its own.
              Counting every link in the path (company = a step) made almost
              no pairs "within 3 steps" and misled readers.
  scale       nodes / edges / people in the scored graph
  charities   the IRS Business Master File candidates ($10M+ assets) and how
              many of them the harvester has processed so far
  law_firms   AMLAW_ROSTER attorneys per firm (only the firms we harvest)
  nonprofits  501(c)(3) charities, their board members, and the communities
              their shared board members form (nonprofit_stats)
  advisers    owners/control persons of SEC-registered investment advisers
              (SEC_ADV_OWNERS): count, most connected, highest PageRank
  establishment  the "establishment" community (Leiden over people only,
              see person_graph.py): size, median person-steps, top
              bridges/hubs, the organizations it centres on, subcommunities

The DB-backed parts are optional: DATABASE_URL from the environment, or the
gitignored secrets file via pg_secret; they're skipped if neither works.
"""
import gzip
import json
import os
import random
import statistics
import sys
import time
from datetime import datetime, timezone

import igraph as ig
from collections import defaultdict
import numpy as np

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from build_crawlie_facts import is_clean_label, load_verified_people, looks_like_person  # noqa: E402
import person_graph  # noqa: E402

SCORED = "webapp/data/graph_scored.json.gz"
OUT = "webapp/data/graph_stats.json"
PERSON_NODES = "webapp/data/person_nodes.json.gz"   # build_person_nodes.py
CANDIDATES = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "irs990_asset_candidates.json")
SAMPLE_SOURCES = 120   # ~3.75 s per person-step BFS; the rebuild gives this script 20 min
REACH_SHARE = 0.90


def log(msg):
    print(f"{time.strftime('%H:%M:%S')} {msg}", flush=True)


def db_connect():
    url = os.environ.get("DATABASE_URL")
    if not url:
        try:
            sys.path.insert(0, r"C:\Users\johnk\AppData\Local\hermes\scripts")
            import pg_secret
            url = pg_secret.load_secret("DATABASE_URL")
        except Exception:
            url = None
    if not url:
        return None
    try:
        import psycopg2
        conn = psycopg2.connect(url)
        conn.cursor().execute("SET statement_timeout = '120s'")
        return conn
    except Exception as e:
        log(f"DB unavailable, skipping DB-backed stats: {e}")
        return None


def person_step_graph(G, people_mask):
    """G with every person-person and org-org link split by a midpoint node,
    so each hop is half a person-step: person-org-person = 2 hops = 1 step.
    Same distances as weighting person-org links 0.5 and the rest 1, but a
    plain BFS (Dijkstra took ~7 s per source on the full graph). Vertices
    0..n-1 are G's; halve a hop count between two people to get steps."""
    el = np.array(G.get_edgelist(), dtype=np.int64).reshape(-1, 2)
    pm = np.asarray(people_mask, dtype=bool)
    mixed = pm[el[:, 0]] != pm[el[:, 1]]
    same = el[~mixed]
    mids = np.arange(G.vcount(), G.vcount() + len(same))
    edges = np.concatenate([el[mixed], np.c_[same[:, 0], mids], np.c_[mids, same[:, 1]]])
    return ig.Graph(n=G.vcount() + len(same), edges=edges.tolist(), directed=False)


def separation_stats(G, people_mask):
    comps = G.connected_components()
    giant = max(comps, key=len)
    in_giant = set(giant)
    people = [v for v in range(G.vcount()) if people_mask[v]]
    giant_people = [v for v in people if v in in_giant]
    rng = random.Random(datetime.now(timezone.utc).strftime("%Y%m%d"))
    sources = rng.sample(giant_people, min(SAMPLE_SOURCES, len(giant_people)))
    targets = np.array(giant_people)
    H = person_step_graph(G, people_mask)
    hist = np.zeros(1, dtype=np.int64)
    reach90 = []
    longest = 0
    t = time.time()
    for s in sources:
        d = np.asarray(H.distances(source=[s])[0], dtype=np.float64)[targets]
        d = d[d > 0].astype(np.int64) // 2       # drop the source itself; hops -> person-steps
        counts = np.bincount(d)
        if len(counts) > len(hist):
            hist = np.pad(hist, (0, len(counts) - len(hist)))
        hist[:len(counts)] += counts
        k = int(REACH_SHARE * (len(d) - 1))
        reach90.append(int(np.partition(d, k)[k]))
        longest = max(longest, int(d.max()))
    log(f"  {len(sources)} BFS in {time.time() - t:.0f}s")
    total = int(hist.sum())
    cum, within = 0, {}
    for dist, n in enumerate(hist.tolist()):
        if n:
            cum += n
            within[dist] = cum / total
    median = next(d for d in sorted(within) if within[d] >= 0.5)
    typical_reach = int(statistics.median(reach90))
    return {
        "people": len(people),
        "people_in_network": len(giant_people),
        "network_share": len(giant_people) / len(people),
        "sample_sources": len(sources),
        "median_steps": median,
        "within": {str(k): round(v, 4) for k, v in within.items() if k <= 8},
        "reach90_median_steps": typical_reach,
        "reach90_share_within_typical": round(sum(1 for r in reach90 if r <= typical_reach) / len(reach90), 3),
        "longest_seen": longest,
    }


def adviser_stats(conn, nodes, edges, people_mask):
    """Owners and control persons of SEC-registered investment advisers, from
    load_sec_adv_owners.py (source_data SEC_ADV_OWNERS: Form ADV owners with
    the parser's junk removed, each a "Name (Firm)" node): how many, and who
    among them has the most connections and the highest PageRank. Ranks are
    among all people, by the site's PageRank."""
    cur = conn.cursor()
    cur.execute("SELECT count(DISTINCT evidence::json->>'crd'), count(DISTINCT target_name), "
                "count(DISTINCT source_name) FROM relationships WHERE source_data = 'SEC_ADV_OWNERS'")
    firms_crd, firms_named, owners = cur.fetchone()
    if not owners:
        return None
    cur.execute("SELECT DISTINCT source_name FROM relationships WHERE source_data = 'SEC_ADV_OWNERS'")
    exact = {n: i for i, n in enumerate(nodes)}
    idx = {exact[n] for (n,) in cur.fetchall() if n in exact and people_mask[exact[n]]}

    # the site's PageRank (build_search_from_scored.py: networkx Graph, so one
    # edge per pair with the last weight seen, then pagerank_util's exact solver)
    w = {}
    for e in edges:
        a, b = (e[0], e[1]) if e[0] <= e[1] else (e[1], e[0])
        w[(a, b)] = float(e[2])
    G = ig.Graph(n=len(nodes), edges=list(w), directed=False)
    pr = np.array(G.pagerank(weights=list(w.values()), damping=0.85))
    deg = np.array(G.degree())
    people_pr = np.sort(pr[np.array(people_mask, dtype=bool)])[::-1]
    rank = lambda i: int(np.searchsorted(-people_pr, -pr[i], side="left")) + 1   # noqa: E731

    def entry(i):
        return {"name": nodes[i], "degree": int(deg[i]), "rank": rank(i)}
    return {"firms": firms_crd or firms_named, "owners": owners, "in_graph": len(idx),
            "people_ranked": len(people_pr),
            "median_degree": int(np.median(deg[list(idx)])) if idx else 0,
            "top_degree": [entry(i) for i in sorted(idx, key=lambda i: -deg[i])[:25]],
            "top_pagerank": [entry(i) for i in sorted(idx, key=lambda i: -pr[i])[:25]]}


def charity_stats(conn):
    with open(CANDIDATES, encoding="utf-8") as f:
        orgs = json.load(f)
    assets = sorted((o.get("asset_amt") or 0 for o in orgs), reverse=True)
    total = sum(assets)
    top1 = max(1, len(assets) // 100)
    largest = max(orgs, key=lambda o: o.get("asset_amt") or 0)
    out = {"count": len(orgs), "total_assets": total, "top1pct_count": top1,
           "top1pct_share": round(sum(assets[:top1]) / total, 4),
           "largest_name": largest["name"], "largest_assets": largest["asset_amt"]}
    if conn:
        cur = conn.cursor()
        cur.execute("SELECT cursor_value FROM harvest_cursors WHERE source = 'irs990_by_assets'")
        row = cur.fetchone()
        if row:
            out["processed"] = int(row[0])
    return out


def law_firm_stats(conn):
    cur = conn.cursor()
    cur.execute("SELECT target_name, count(DISTINCT source_name) FROM relationships "
                "WHERE source_data = 'AMLAW_ROSTER' GROUP BY 1 ORDER BY 2 DESC")
    rows = cur.fetchall()
    if not rows:
        return None
    return {"firms": len(rows), "attorneys": sum(n for _, n in rows),
            "largest_firm": rows[0][0], "largest_attorneys": rows[0][1]}


def investor_stats(conn, nodes, edges, people_mask):
    """Startup investors named in PR Newswire funding announcements
    (angel_news_extract.py, source_data PRNEWSWIRE_FUNDING): angels (people
    investing personally) and firms, the most active of each, the startups
    with the most named backers, and the best-connected angel in the graph."""
    cur = conn.cursor()
    cur.execute("""SELECT count(DISTINCT evidence::jsonb->>'url'), count(DISTINCT target_name),
                          min(evidence::jsonb->>'month'), max(evidence::jsonb->>'month'),
                          count(DISTINCT source_name) FILTER (WHERE source_type = 'PERSON'),
                          count(DISTINCT source_name) FILTER (WHERE source_type = 'ORG')
                   FROM relationships WHERE source_data = 'PRNEWSWIRE_FUNDING'""")
    releases, companies, first, last, angels, firms = cur.fetchone()
    if not releases:
        return None

    def ranked(sql):
        cur.execute(sql)
        return [{"name": n, "count": c, "examples": ex[:3]} for n, c, ex in cur.fetchall()]
    top_angels = ranked("""SELECT source_name, count(DISTINCT target_name),
                                  array_agg(DISTINCT target_name)
                           FROM relationships WHERE source_data = 'PRNEWSWIRE_FUNDING' AND source_type = 'PERSON'
                           GROUP BY 1 ORDER BY 2 DESC, 1 LIMIT 40""")
    top_firms = ranked("""SELECT source_name, count(DISTINCT target_name), array_agg(DISTINCT target_name)
                          FROM relationships WHERE source_data = 'PRNEWSWIRE_FUNDING' AND source_type = 'ORG'
                          GROUP BY 1 ORDER BY 2 DESC, 1 LIMIT 25""")
    top_leads = ranked("""SELECT source_name, count(DISTINCT target_name), array_agg(DISTINCT target_name)
                          FROM relationships WHERE source_data = 'PRNEWSWIRE_FUNDING' AND source_type = 'ORG'
                            AND evidence::jsonb->>'role' = 'lead'
                          GROUP BY 1 ORDER BY 2 DESC, 1 LIMIT 25""")
    most_backed = ranked("""SELECT target_name, count(DISTINCT source_name), array_agg(DISTINCT source_name)
                            FROM relationships WHERE source_data = 'PRNEWSWIRE_FUNDING'
                            GROUP BY 1 ORDER BY 2 DESC, 1 LIMIT 10""")
    out = {"releases": releases, "companies": companies, "angels": angels, "firms": firms,
           "first_month": first, "last_month": last, "top_angels": top_angels, "top_firms": top_firms,
           "top_leads": top_leads, "most_backed": most_backed}

    # best-connected angels among the graph's people, by the site's PageRank
    cur.execute("SELECT DISTINCT source_name FROM relationships "
                "WHERE source_data = 'PRNEWSWIRE_FUNDING' AND source_type = 'PERSON'")
    exact = {n: i for i, n in enumerate(nodes)}
    idx = [exact[n] for (n,) in cur.fetchall() if n in exact and people_mask[exact[n]]]
    if idx:
        w = {}
        for e in edges:
            a, b = (e[0], e[1]) if e[0] <= e[1] else (e[1], e[0])
            w[(a, b)] = float(e[2])
        G = ig.Graph(n=len(nodes), edges=list(w), directed=False)
        pr = np.array(G.pagerank(weights=list(w.values()), damping=0.85))
        deg = np.array(G.degree())
        people_pr = np.sort(pr[np.array(people_mask, dtype=bool)])[::-1]
        rank = lambda i: int(np.searchsorted(-people_pr, -pr[i], side="left")) + 1   # noqa: E731
        out["in_graph"] = len(idx)
        out["people_ranked"] = len(people_pr)
        out["top_pagerank"] = [{"name": nodes[i], "degree": int(deg[i]), "rank": rank(i)}
                               for i in sorted(idx, key=lambda i: -pr[i])[:25]]
    return out


C3_BOARD_CATS = {"CO_DIRECTOR", "CO_EXECUTIVE", "ADVISORY"}   # board/officer seats, not alumni or staff
C3_CLUSTERS = 12
C3_BRIDGE_SOURCES = 1000
C3_FIGURE_BOARDS = 3   # a community's named figure sits on 3+ of its charities (fewer let namesakes in)
NAMESAKE_MAX = 0.3   # expected same-name people (first-name x surname frequency) above this = too common to name


def _norm_org(s):
    s = s.lower().replace("&", " and ")
    return " ".join("".join(ch for ch in s if ch.isalnum() or ch == " ").replace(" the ", " ").split())


def _name_tokens(name):
    t = [w.strip(".,").lower() for w in name.split("(")[0].split()]
    t = [w for w in t if w and w not in {"jr", "sr", "ii", "iii", "iv", "dr", "mr", "ms", "mrs"} and len(w) > 1]
    return (t[0], t[-1]) if len(t) >= 2 else None


def nonprofit_stats(conn, nodes, edges, people_mask, verified=None):
    """501(c)(3) charities and the people on their boards (2026-11-14). A
    charity is a graph organization whose name matches an org_exempt_status
    row with subsection 03 (the IRS Business Master File, $1M+ assets); a
    board member is a person tied to it by a director/officer/adviser link.

    The community question: people on two or more charity boards join those
    boards into one web (an "interlock"). Leiden on that web (charities +
    multi-board people) finds its communities; each is named by its
    best-connected charities and its well-known members. Bridges = sampled
    betweenness. Only distinctive names are listed as people: "Michael Smith"
    on 90 boards is many people sharing a node, so any name whose first-name x
    surname frequency predicts more than NAMESAKE_MAX namesakes is left out."""
    cur = conn.cursor()
    cur.execute("SELECT name, subsection, asset_amt FROM org_exempt_status")
    sub = {}
    for n, s, a in cur.fetchall():
        k = _norm_org(n)
        if k not in sub or (a or 0) > (sub[k][1] or 0):
            sub[k] = (s, a)
    known_c3 = sum(1 for s, _a in sub.values() if s == "03")
    people = np.asarray(people_mask, bool)
    c3 = np.zeros(len(nodes), bool)
    for i, n in enumerate(nodes):
        if not people[i] and sub.get(_norm_org(n), ("",))[0] == "03":
            c3[i] = True
    boards = {}
    for e in edges:
        if len(e) < 4 or not (set(e[3]) & C3_BOARD_CATS):
            continue
        a, b = e[0], e[1]
        if c3[a] and people[b]:
            boards.setdefault(b, set()).add(a)
        elif c3[b] and people[a]:
            boards.setdefault(a, set()).add(b)
    if not boards:
        return None
    orgs_with_board = {o for s in boards.values() for o in s}

    # how common each first name and surname is among the graph's people
    first, last = {}, {}
    n_people = 0
    for i in np.flatnonzero(people).tolist():
        t = _name_tokens(nodes[i])
        if t:
            n_people += 1
            first[t[0]] = first.get(t[0], 0) + 1
            last[t[1]] = last.get(t[1], 0) + 1

    def distinctive(name):
        t = _name_tokens(name)
        return bool(t) and first.get(t[0], 0) * last.get(t[1], 0) / max(1, n_people) <= NAMESAKE_MAX
    verified = verified or set()
    nameable = lambda n: n.lower() in verified and is_clean_label(n) and distinctive(n)   # noqa: E731

    multi = {p: s for p, s in boards.items() if len(s) >= 2}
    orgs = sorted({o for s in multi.values() for o in s})
    oi = {o: k for k, o in enumerate(orgs)}
    pl = sorted(multi)
    B = ig.Graph(n=len(orgs) + len(pl),
                 edges=[(len(orgs) + j, oi[o]) for j, p in enumerate(pl) for o in multi[p]])
    comps = B.connected_components()
    gv = max(comps, key=len)
    H = B.induced_subgraph(gv)
    node_of = lambda k: orgs[gv[k]] if gv[k] < len(orgs) else pl[gv[k] - len(orgs)]   # noqa: E731
    is_person = np.array([gv[k] >= len(orgs) for k in range(H.vcount())])
    rng = random.Random(42)
    t = time.time()
    btw = np.array(H.betweenness(sources=rng.sample(range(H.vcount()), min(C3_BRIDGE_SOURCES, H.vcount()))))
    log(f"  charity interlock: {H.vcount():,} nodes, betweenness {time.time() - t:.0f}s")
    deg = np.array(H.degree())

    def examples(org_ids):
        """the person's best-known charities: clean labels first, then the largest by assets"""
        return [nodes[o] for o in sorted(org_ids, key=lambda o: (not is_clean_label(nodes[o]),
                                                                  -(sub[_norm_org(nodes[o])][1] or 0)))][:3]

    def person_entry(k):
        p = node_of(k)
        return {"name": nodes[p], "boards": len(boards[p]), "examples": examples(boards[p])}
    ppl = np.flatnonzero(is_person)
    top_bridges = [person_entry(k) for k in ppl[np.argsort(-btw[ppl], kind="stable")]
                   if nameable(nodes[node_of(k)])][:25]
    most_boards = [{"name": nodes[p], "boards": len(s), "examples": examples(s)}
                   for p, s in sorted(boards.items(), key=lambda kv: -len(kv[1])) if nameable(nodes[p])][:25]
    org_k = np.flatnonzero(~is_person)
    hub_charities = [{"name": nodes[node_of(k)], "shared": int(deg[k])}
                     for k in org_k[np.argsort(-deg[org_k], kind="stable")] if is_clean_label(nodes[node_of(k)])][:15]

    random.seed(42)
    L = H.community_leiden(objective_function="modularity", n_iterations=4)
    memb = np.array(L.membership)
    sizes = np.bincount(memb)
    clusters = []
    for c in np.argsort(-sizes, kind="stable")[:C3_CLUSTERS].tolist():
        ks = np.flatnonzero(memb == c)
        ok = ks[~is_person[ks]]
        pk = ks[is_person[ks]]
        hub = [nodes[node_of(k)] for k in ok[np.argsort(-deg[ok], kind="stable")]][:8]
        # a named member must sit on C3_FIGURE_BOARDS+ of this community's charities
        inside = set(node_of(k) for k in ok)
        figures = [nodes[node_of(k)] for k in pk[np.argsort(-btw[pk], kind="stable")]
                   if nameable(nodes[node_of(k)]) and len(boards[node_of(k)] & inside) >= C3_FIGURE_BOARDS][:10]
        clusters.append({"charities": int(len(ok)), "people": int(len(pk)), "hub_charities": hub,
                         "figures": figures})
    return {"known_c3": known_c3, "c3_in_graph": int(c3.sum()), "c3_with_board": len(orgs_with_board),
            "board_people": len(boards), "multi_board_people": len(multi),
            "interlocked_charities": len(orgs), "giant_charities": int((~is_person).sum()),
            "giant_people": int(is_person.sum()), "modularity": round(L.modularity, 3),
            "communities": len(L), "top_bridges": top_bridges, "most_boards": most_boards,
            "hub_charities": hub_charities, "clusters": clusters}


def inventor_stats(conn):
    """Patent co-inventor network (source_data=PATENT_COINVENTOR): inventors,
    co-inventor ties, the largest connected co-inventor group, the most
    connected inventor, and the organizations employing the most inventors.
    Names are compared lowercased -- the source mixes "SCOTT STEPHENS" and
    "Scott Stephens" styles."""
    cur = conn.cursor()
    cur.execute("SELECT source_name, target_name FROM relationships "
                "WHERE source_data = 'PATENT_COINVENTOR' AND relation_type = 'CO_INVENTOR_WITH'")
    idx, display, pairs = {}, {}, set()
    for s, t in cur.fetchall():
        if not s or not t:
            continue
        a, b = s.strip().lower(), t.strip().lower()
        if a == b:
            continue
        for key, raw in ((a, s), (b, t)):
            if key not in idx:
                idx[key] = len(idx)
                display[idx[key]] = raw.strip()
        pairs.add((min(idx[a], idx[b]), max(idx[a], idx[b])))
    g = ig.Graph(n=len(idx), edges=list(pairs), directed=False)
    comps = g.connected_components()
    degs = g.degree()
    top = max(range(g.vcount()), key=degs.__getitem__)
    top_name = display[top]
    if top_name.isupper():
        top_name = top_name.title()
    cur.execute("SELECT count(DISTINCT lower(source_name)) FROM relationships "
                "WHERE source_data = 'PATENT_COINVENTOR' AND relation_type IN ('INVENTOR_AT', 'IDENTITY')")
    inventors = max(cur.fetchone()[0], len(idx))
    cur.execute("SELECT target_name, count(DISTINCT lower(source_name)) FROM relationships "
                "WHERE source_data = 'PATENT_COINVENTOR' AND relation_type = 'INVENTOR_AT' "
                "GROUP BY 1 ORDER BY 2 DESC LIMIT 5")
    top_orgs = cur.fetchall()
    return {"inventors": inventors, "coinventor_ties": len(pairs),
            "largest_group": max(len(c) for c in comps), "groups": len(comps),
            "top_inventor": top_name, "top_inventor_coinventors": degs[top],
            "top_orgs": [[n, c] for n, c in top_orgs]}


FDIC_API = "https://banks.data.fdic.gov/api"


# --- communities (2026-10-01; people only since 2026-10-30) -----------------
# Leiden (modularity, seeded) over person_graph's ties between PEOPLE -- a
# direct link, or a shared organization weighted by its size -- so every
# community member is a person (operator's rule, 2026-10-30; until then
# organizations were members too). Same tie graph and seed as
# build_community_hierarchy.py. Then a closer look at the "establishment"
# community -- found by anchors, not by id, since ids change as the graph
# grows. Names are reported raw; build_crawlie_facts.py publishes only
# verified public figures.
ESTABLISHMENT_ANCHORS = ("Lawrence Summers", "David Rubenstein", "Henry Kissinger")
# subcommunities held together mainly by alumni ties mix unrelated people
# (Einstein with Farrah Fawcett) -- not reported
MAX_EDUCATION_SHARE = 0.40
BRIDGE_SOURCES = 300     # sampled betweenness inside the establishment


def community_stats(G, nodes, edges, people_mask):
    # Edges whose only link is a political donation are left out (2026-10-03).
    # With donations in, the graph forms one political-donor blob around the
    # DNC and RNC; without them, the elite core of officeholders, universities
    # and corporate leadership separates from unions, lobbying, R&D etc.
    edges = [e for e in edges if not (len(e) > 3 and set(e[3]) <= {"DONATION"})]
    A = np.array([e[0] for e in edges], np.int64)
    B = np.array([e[1] for e in edges], np.int64)
    W = np.array([max(float(e[2]), 1e-6) for e in edges])
    M, cat_names = person_graph.category_masks([tuple(e[3]) if len(e) > 3 else () for e in edges])
    del edges
    t = time.time()
    P = person_graph.build(len(nodes), people_mask, A, B, W, M)
    del A, B, W, M
    pid, ta, tb = P["pid"], P["ta"], P["tb"]
    PG = ig.Graph(n=len(pid), edges=np.column_stack([ta, tb]), directed=False)
    PG.es["w"] = P["tw"].tolist()
    PG.es["m"] = P["tm"].tolist()
    log(f"  people-only graph {len(pid):,} people, {len(ta):,} ties ({time.time() - t:.0f}s)")
    random.seed(42)          # igraph draws from Python's RNG
    t = time.time()
    memb = np.array(PG.community_leiden(objective_function="modularity", weights="w", n_iterations=4).membership)
    log(f"  leiden {time.time() - t:.0f}s")
    idx = {nodes[v]: i for i, v in enumerate(pid)}
    homes = [memb[idx[a]] for a in ESTABLISHMENT_ANCHORS if a in idx]
    if len(homes) < 2 or len(set(homes)) != 1:
        log(f"  establishment anchors split or missing ({homes}) -- skipped")
        return None
    est = homes[0]

    mem = np.flatnonzero(memb == est)
    S = PG.induced_subgraph(mem.tolist())
    name = lambda k: nodes[pid[mem[k]]]
    inside = (memb[ta] == est) & (memb[tb] == est)
    edges_out = int(((memb[ta] == est) != (memb[tb] == est)).sum())
    tm_in = P["tm"][inside]
    inside_cats = {c: int(((tm_in >> bit) & 1).sum()) for bit, c in enumerate(cat_names)}
    inside_cats = {c: v for c, v in inside_cats.items() if v}
    tot_cats = sum(inside_cats.values()) or 1
    # members' links to organizations: (member's position in S, org node id)
    pos = -np.ones(len(nodes), np.int64)
    pos[pid[mem]] = np.arange(len(mem))
    lk = pos[P["link_person"]]
    sel = lk >= 0
    link_k, link_org = lk[sel], P["link_org"][sel]
    org_people = np.bincount(P["link_org"], minlength=len(nodes))
    del P

    def top_orgs(members, k, by_share=False):
        """The k organizations most of these members (positions in S) link to;
        by_share: ranked by members linked x share of the org's people who are
        among them (by count alone the big unions top every subcommunity)."""
        m = np.isin(link_k, members)
        orgs, cnt = np.unique(link_org[m], return_counts=True)
        score = cnt * cnt / org_people[orgs] if by_share else cnt
        return [[nodes[orgs[i]], int(cnt[i])] for i in np.argsort(-score, kind="stable")[:k]]

    rng = random.Random(42)
    P_all = list(range(S.vcount()))
    hist = {}
    for s in rng.sample(P_all, min(200, len(P_all))):
        d = np.asarray(S.distances(source=[s])[0], dtype=np.float64)   # one tie = one person-step
        d = d[(d > 0) & np.isfinite(d)].astype(np.int64)
        for dist, n in enumerate(np.bincount(d).tolist()):
            if n:
                hist[dist] = hist.get(dist, 0) + n
    total = sum(hist.values())
    cum, median_hops = 0, None
    for dist in sorted(hist):
        cum += hist[dist]
        if median_hops is None and cum >= total / 2:
            median_hops = dist

    deg = S.degree()
    src = rng.sample(P_all, min(BRIDGE_SOURCES, len(P_all)))
    t = time.time()
    btw = S.betweenness(sources=src)
    log(f"  establishment betweenness {time.time() - t:.0f}s")
    top_bridges = [name(k) for k in sorted(P_all, key=lambda k: -btw[k])[:40]]
    top_connected = [[name(k), deg[k]] for k in sorted(P_all, key=lambda k: -deg[k])[:40]]
    hub_orgs = top_orgs(np.arange(len(mem)), 10)

    sub = np.array(S.community_leiden(objective_function="modularity", weights="w", n_iterations=4).membership)
    edu_bit = cat_names.index("EDUCATION") if "EDUCATION" in cat_names else None
    el = np.array(S.get_edgelist(), np.int64).reshape(-1, 2)
    sa, sb = el[:, 0], el[:, 1]
    sm = np.array(S.es["m"], np.int64)
    same = sub[sa] == sub[sb]
    sub_all = np.bincount(sub[sa][same], weights=sum((sm[same] >> bit) & 1 for bit in range(len(cat_names))),
                          minlength=sub.max() + 1)
    sub_edu = (np.bincount(sub[sa][same], weights=(sm[same] >> edu_bit) & 1, minlength=sub.max() + 1)
               if edu_bit is not None else np.zeros(sub.max() + 1))
    sub_people = np.bincount(sub)
    subs = []
    for c in np.argsort(-sub_people, kind="stable")[:15].tolist():
        if sub_edu[c] / max(1, sub_all[c]) > MAX_EDUCATION_SHARE:
            continue
        ks = np.flatnonzero(sub == c)
        orgs_k = top_orgs(ks, 8, by_share=True)
        org_set = {o for o, _n in orgs_k}
        # each hub person with the hub orgs they link to DIRECTLY -- a fact may
        # only pair a person with an organization they're actually tied to
        # (clustering alone put Jair Bolsonaro "in" a BlackRock subcommunity)
        hubs = sorted(ks.tolist(), key=lambda k: -deg[k])[:150]
        hub_links = {}
        hm = np.isin(link_k, hubs)
        for k, o in zip(link_k[hm].tolist(), link_org[hm].tolist()):
            if nodes[o] in org_set:
                hub_links.setdefault(k, []).append(nodes[o])
        subs.append({"people": int(sub_people[c]), "hub_orgs": [o for o, _n in orgs_k],
                     "hub_people": [[name(k), hub_links.get(k, [])] for k in hubs]})

    return {"graph": "people", "people": len(mem), "ties_inside": S.ecount(), "ties_out": edges_out,
            "glue": [[c, round(v / tot_cats, 3)] for c, v in sorted(inside_cats.items(), key=lambda kv: -kv[1])[:5]],
            "median_hops": median_hops, "top_bridges": top_bridges, "top_connected": top_connected,
            "hub_orgs": hub_orgs, "subcommunities": subs}


def bank_stats():
    """FDIC BankFind (public, no key): active FDIC-insured institutions, how
    concentrated their assets/deposits are, and how many there were at the
    historical peak. ASSET/DEP are reported in thousands of dollars."""
    import requests
    try:
        import pip_system_certs.wrapt_requests  # noqa: F401 -- Norton TLS interception on this machine
    except Exception:
        pass
    banks, offset = [], 0
    while True:
        r = requests.get(f"{FDIC_API}/institutions", timeout=60, params={
            "filters": "ACTIVE:1", "fields": "NAME,ASSET,DEP,REPDTE", "sort_by": "ASSET",
            "sort_order": "DESC", "limit": 10000, "offset": offset})
        r.raise_for_status()
        page = [d["data"] for d in r.json()["data"]]
        banks += page
        if len(page) < 10000:
            break
        offset += 10000
    assets = [b.get("ASSET") or 0 for b in banks]
    deposits = [b.get("DEP") or 0 for b in banks]
    total_a, total_d = sum(assets), sum(deposits)
    top = banks[0]
    out = {"count": len(banks), "as_of": top.get("REPDTE"),
           "total_assets": total_a * 1000, "total_deposits": total_d * 1000,
           "top10_asset_share": round(sum(assets[:10]) / total_a, 4),
           "top10_deposit_share": round(sum(sorted(deposits, reverse=True)[:10]) / total_d, 4),
           "largest_name": top["NAME"], "largest_deposit_share": round((top.get("DEP") or 0) / total_d, 4),
           "under_1b_count": sum(1 for a in assets if a < 1_000_000)}
    # Historical commercial-bank counts. The summary has a row per state PLUS
    # national-total rows ("All States and Territories", "U.S. States and
    # DC"), so read only the all-inclusive total -- summing every row tripled
    # the 1984 count to 43,488. Savings-institution rows don't populate BANKS,
    # so this compares commercial banks with commercial banks.
    r = requests.get(f"{FDIC_API}/summary", timeout=60, params={
        "filters": 'CB_SI:CB AND STNAME:"All States and Territories"', "fields": "YEAR,BANKS", "limit": 1000})
    r.raise_for_status()
    per_year = {int(d["data"]["YEAR"]): d["data"].get("BANKS") or 0 for d in r.json()["data"]}
    if per_year:
        peak_year = max(per_year, key=per_year.get)
        latest_year = max(per_year)
        out.update({"cb_peak_year": peak_year, "cb_peak_count": per_year[peak_year],
                    "cb_latest_year": latest_year, "cb_latest_count": per_year[latest_year]})
    return out


# Counterparty nodes the 10-K matcher sent to the wrong same-name node
# (tenk_customers.py, 2026-12-21): "Wal-Mart Stores, Inc" landed on the UK arm.
_SUPPLY_SAME = {"Wal-Mart Stores (uk) Limited": "Walmart Inc.", "Shell Trading Company": "Shell"}
_COMMON_SURNAMES = {"smith", "johnson", "williams", "brown", "jones", "garcia", "miller", "davis", "rodriguez",
                    "martinez", "hernandez", "lopez", "wilson", "anderson", "thomas", "taylor", "moore",
                    "jackson", "martin", "lee", "thompson", "white", "harris", "clark", "lewis", "robinson",
                    "walker", "young", "allen", "king", "wright", "scott", "hill", "green", "adams", "baker",
                    "nelson", "carter", "mitchell", "roberts", "campbell", "evans", "turner", "collins",
                    "kelly", "murphy", "cook", "rogers", "morgan", "cooper", "peterson", "reed", "bell"}


def supply_stats(conn):
    """Customer/supplier links from 10-K filings (tenk_customers.py,
    SEC_10K_CUSTOMERS: supplier -SUPPLIES-> customer), 2026-12-21:
    totals, the most-named customers, the most-named suppliers (named by
    their customers), the heaviest single-customer dependences of listed
    companies, and supplier/customer pairs with an insider in common."""
    cur = conn.cursor()
    cur.execute("""select source_name, target_name, evidence from relationships
                   where source_data = 'SEC_10K_CUSTOMERS'""")
    rows = []
    for sup, cus, ev in cur.fetchall():
        ev = json.loads(ev) if isinstance(ev, str) else (ev or {})
        rows.append((sup, _SUPPLY_SAME.get(cus, cus), ev))
    if not rows:
        return {}
    pairs = {(s, c) for s, c, _ in rows}
    years = sorted(int(e["fiscal_year"]) for _, _, e in rows if str(e.get("fiscal_year") or "").isdigit())
    filings = {e.get("accession") for _, _, e in rows if e.get("accession")}
    told = defaultdict(set)          # (supplier, customer) -> who disclosed it: "supplier"/"customer"
    for s, c, e in rows:
        told[(s, c)].add(e.get("disclosed_by"))
    named_by = defaultdict(set)      # customer -> suppliers that name it
    sup_of = defaultdict(set)        # supplier named by its customers -> those customers
    for s, c, e in rows:
        named_by[c].add(s)
        if e.get("disclosed_by") == "customer":
            sup_of[s].add(c)
    top_customers = [{"name": c, "suppliers": len(v)} for c, v in
                     sorted(named_by.items(), key=lambda kv: -len(kv[1]))[:15]]
    links_of = defaultdict(int)      # a company's links either way: how known it is here
    for s, c in pairs:
        links_of[s] += 1
        links_of[c] += 1
    top_suppliers = [{"name": s, "customers": len(v),
                      "examples": sorted(v, key=lambda x: (-links_of[x], x))[:10]} for s, v in
                     sorted(sup_of.items(), key=lambda kv: -len(kv[1]))[:5]]
    wal, amz = named_by.get("Walmart Inc.", set()), named_by.get("AMAZON COM INC", set())

    # listed companies: an issuer with 5+ directors in Forms 3/4/5
    cur.execute("""select target_name from relationships where source_data = 'SEC_FORM_345'
                   and relation_type = 'DIRECTOR' group by 1 having count(distinct source_name) >= 5""")
    listed = {r[0] for r in cur.fetchall()}
    big_customers = {c["name"] for c in top_customers[:25]} | {
        c for c, v in named_by.items() if len(v) >= 10}
    # one share per (supplier, customer): the latest fiscal year whose quote
    # states that percentage and gives no other customer in the filing the same
    # share (a combined "Walmart and Amazon together" figure)
    by_acc = defaultdict(list)
    for s, c, e in rows:
        by_acc[e.get("accession")].append((c, e.get("share_pct")))
    dep = {}
    for s, c, e in rows:
        p, fy = e.get("share_pct"), str(e.get("fiscal_year") or "")
        if (e.get("share_of") != "revenue" or not isinstance(p, (int, float)) or p < 40 or p > 99
                or not fy.isdigit() or int(fy) < 2020 or s not in listed or c not in big_customers):
            continue
        if f"{p:g}%" not in (e.get("quote") or "") and f"{p:g} %" not in (e.get("quote") or ""):
            continue
        if any(c2 != c and p2 == p for c2, p2 in by_acc[e.get("accession")]):
            continue
        if (s, c) not in dep or fy > dep[(s, c)]["year"]:
            dep[(s, c)] = {"supplier": s, "customer": c, "share": p, "year": fy, "url": e.get("url")}
    dependent = sorted(dep.values(), key=lambda d: -d["share"])[:20]

    # supplier/customer pairs where one person has been a director or officer
    # of both; 3+ people in common marks an affiliate (spin-off, sponsor), not
    # two companies that merely trade
    cur.execute("""select source_name, target_name from relationships where source_data = 'SEC_FORM_345'
                   and (relation_type = 'DIRECTOR' or relation_type like 'OFFICER%%')""")
    insiders = defaultdict(set)
    for p, org in cur.fetchall():
        insiders[org].add(p)
    verified = load_verified_people()

    def public_form(p):
        """the person's name as a verified public figure: as filed, or without
        middle initials/suffixes ("L John Doerr" -> "John Doerr") unless the
        surname is so common the match could be a namesake"""
        if p.lower() in verified:
            return p
        w = [x for x in p.replace(".", "").replace(",", "").split()
             if len(x) > 1 and x.lower() not in ("jr", "sr", "ii", "iii", "iv")]
        if len(w) >= 2 and " ".join(w).lower() in verified and w[-1].lower() not in _COMMON_SURNAMES:
            return " ".join(x.title() if x.isupper() else x for x in w)
        return None

    shared = []
    for s, c in pairs:
        if s.split()[0].lower() == c.split()[0].lower():
            continue
        both = insiders.get(s, set()) & insiders.get(c, set())
        if both:
            shared.append({"supplier": s, "customer": c, "people": sorted(both),
                           "disclosed_by": sorted(told[(s, c)] - {None}),
                           "public": sorted({public_form(p) for p in both} - {None})})
    return {"links": len(pairs), "suppliers": len({s for s, _ in pairs}),
            "customers": len({c for _, c in pairs}), "filings": len(filings),
            "first_year": years[0] if years else None, "last_year": years[-1] if years else None,
            "top_customers": top_customers, "top_suppliers": top_suppliers,
            "walmart_and_amazon": len(wal & amz), "dependent": dependent,
            "shared_pairs": len(shared),
            "interlocks": sorted((x for x in shared if len(x["people"]) <= 2),
                                 key=lambda x: (x["supplier"], x["customer"]))}


def main():
    t0 = time.time()
    with gzip.open(SCORED, "rt", encoding="utf-8") as f:
        g = json.load(f)
    nodes = g["nodes"]
    G = ig.Graph(n=len(nodes), edges=[(e[0], e[1]) for e in g["edges"]], directed=False)
    # Same person rule as the PageRank ladder (build_search_from_scored.py), so
    # the "N people" totals in different crawlie facts agree.
    try:
        with gzip.open(PERSON_NODES, "rt", encoding="utf-8") as f:
            person_idx = set(json.load(f))
        people_mask = [i in person_idx for i in range(len(nodes))]
    except FileNotFoundError:
        log("WARNING: person_nodes.json.gz missing -- falling back to the name heuristic")
        people_mask = [looks_like_person(n) and is_clean_label(n) for n in nodes]
    log(f"graph: {G.vcount():,} nodes, {G.ecount():,} edges ({time.time() - t0:.0f}s)")

    stats = {"generated_at": datetime.now(timezone.utc).isoformat(),
             "scale": {"nodes": G.vcount(), "edges": G.ecount(), "people": sum(people_mask)}}
    deg = sorted(G.degree())
    stats["scale"].update(median_degree=deg[len(deg) // 2], max_degree=deg[-1])
    stats["separation"] = separation_stats(G, people_mask)
    log(f"separation: {stats['separation']}")

    try:
        stats["establishment"] = community_stats(G, nodes, g["edges"], people_mask)
        log(f"establishment: {json.dumps(stats['establishment'])[:300]}")
    except Exception as e:
        log(f"community stats skipped: {e}")

    conn = db_connect()
    try:
        stats["charities"] = charity_stats(conn)
        log(f"charities: {stats['charities']}")
    except Exception as e:
        log(f"charity stats skipped: {e}")
    if conn:
        try:
            stats["law_firms"] = law_firm_stats(conn)
            log(f"law firms: {stats['law_firms']}")
        except Exception as e:
            log(f"law firm stats skipped: {e}")
        try:
            stats["inventors"] = inventor_stats(conn)
            log(f"inventors: {stats['inventors']}")
        except Exception as e:
            log(f"inventor stats skipped: {e}")
        try:
            stats["advisers"] = adviser_stats(conn, nodes, g["edges"], people_mask) or {}
            log(f"advisers: {json.dumps(stats['advisers'])[:400]}")
        except Exception as e:
            log(f"adviser stats skipped: {e}")
        try:
            stats["investors"] = investor_stats(conn, nodes, g["edges"], people_mask) or {}
            log(f"investors: {json.dumps(stats['investors'])[:400]}")
        except Exception as e:
            log(f"investor stats skipped: {e}")
        try:
            stats["nonprofits"] = nonprofit_stats(conn, nodes, g["edges"], people_mask,
                                                  load_verified_people()) or {}
            log(f"nonprofits: {json.dumps(stats['nonprofits'])[:400]}")
        except Exception as e:
            log(f"nonprofit stats skipped: {e}")
        try:
            stats["supply"] = supply_stats(conn) or {}
            log(f"supply: {json.dumps(stats['supply'])[:400]}")
        except Exception as e:
            conn.rollback()
            log(f"supply stats skipped: {e}")
        conn.close()

    try:
        stats["banks"] = bank_stats()
        log(f"banks: {stats['banks']}")
    except Exception as e:
        log(f"bank stats skipped: {e}")

    with open(OUT, "w", encoding="utf-8") as f:
        json.dump(stats, f, indent=1, ensure_ascii=False)
    log(f"wrote {OUT} in {time.time() - t0:.0f}s")


if __name__ == "__main__":
    main()
