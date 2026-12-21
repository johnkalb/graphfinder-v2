"""Weekly refresh of US officeholders from Wikidata (2026-12-20).

After the 2026 elections: new members of Congress (sworn in 2027-01-03), new
governors and other statewide officers, and executive-branch changes as
nominees are confirmed. Earlier loads were one-off runs (June 2026,
WIKIDATA_POLITICIAN); this one reruns safely every week.

Who (any term that is current, upcoming, or ended on/after 2019-01-01):
  - US House and US Senate, from the congress-legislators files (unitedstates.github.io,
    updated when a new Congress is sworn in; they carry each member's Wikidata QID)
                                           -> MEMBER_OF_CONGRESS  -> "U.S. House of Representatives" / "U.S. Senate"
  - everything below from Wikidata P39 "position held":
  - Governor / Lieutenant Governor / Attorney General / Secretary of State of each US state
                                           -> GOVERNOR, LIEUTENANT_GOVERNOR, ATTORNEY_GENERAL, SECRETARY_OF_STATE
                                              -> the position itself, e.g. "Governor of Ohio"
  - US Cabinet posts (part of Q639738) and the senior posts in SENIOR_POSTS
                                           -> FEDERAL_OFFICIAL -> the position, e.g. "United States Secretary of Defense"
  - Governors whose terms overlap          -> FELLOW_GOVERNOR (one row per pair, as the June load wrote them)

source_data = WIKIDATA_OFFICE. Evidence keeps the QIDs, start / end dates, district or
state, and current / elect flags. Rows already in the table from any source are skipped
(unique index); WIKIDATA_OFFICE rows get their evidence refreshed when a term ends or
starts. Nothing is ever deleted.

  python officeholders_refresh.py                       # dry run: report only, no writes
  python officeholders_refresh.py --commit              # insert + refresh evidence + verified-list import
  python officeholders_refresh.py --commit --telegram   # the weekly task: also send the summary

Also adds each officeholder (QID-backed) to ~/qid_map_imports.jsonl, the extra input of the
verified-public-figure list (build_crawlie_facts.py), so new names work in /demo and the puzzle.
"""
import argparse
import collections
import datetime as dt
import json
import os
import re
import sys
import time

import requests

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, r"C:\Users\johnk\AppData\Local\hermes\scripts")   # pg_secret, pipeline_health_check

SOURCE = "WIKIDATA_OFFICE"
SINCE = "2019-01-01"
WDQS = "https://query.wikidata.org/sparql"
UA = {"User-Agent": "hooconnex-officeholders/1.0 (weekly officeholder refresh)"}
REPORT_DIR = os.path.join(os.path.expanduser("~"), "Documents", "officeholders_refresh")
QID_IMPORTS = os.environ.get("QID_IMPORTS_PATH", os.path.join(os.path.expanduser("~"), "qid_map_imports.jsonl"))

HOUSE, SENATE, CABINET = "Q13218630", "Q4416090", "Q639738"
CONGRESS_BODY = {HOUSE: "U.S. House of Representatives", SENATE: "U.S. Senate"}
STATE_ROLES = [   # (label regex, relation_type)
    (re.compile(r"^Lieutenant Governor of ", re.I), "LIEUTENANT_GOVERNOR"),
    (re.compile(r"^Governor of ", re.I), "GOVERNOR"),
    (re.compile(r"Attorney General( of |$)", re.I), "ATTORNEY_GENERAL"),
    (re.compile(r"Secretary of State( of |$)", re.I), "SECRETARY_OF_STATE"),
]
STATE_SKIP = re.compile(r"assistant|deputy|chief deputy|solicitor", re.I)
# Senior federal posts outside the Cabinet item, matched by English label each run.
SENIOR_POSTS = [
    "President of the United States", "Vice President of the United States",
    "White House Chief of Staff", "United States National Security Advisor",
    "Director of the Office of Management and Budget", "United States Trade Representative",
    "United States Ambassador to the United Nations", "Director of National Intelligence",
    "Director of the Central Intelligence Agency", "Administrator of the Environmental Protection Agency",
    "Administrator of the Small Business Administration", "Chair of the Council of Economic Advisers",
    "Director of the Federal Bureau of Investigation", "Chair of the Federal Reserve",
    "Chairman of the Joint Chiefs of Staff", "Solicitor General of the United States",
    "Deputy Secretary of State", "Deputy Secretary of Defense", "Deputy Attorney General of the United States",
    "Deputy Secretary of the Treasury", "Director of the Office of Science and Technology Policy",
    "Director of the National Economic Council", "White House Press Secretary",
    "Administrator of the National Aeronautics and Space Administration",
    "Commissioner of Food and Drugs", "Director of the Centers for Disease Control and Prevention",
    "Chair of the Securities and Exchange Commission", "Chair of the Federal Communications Commission",
    "Chair of the Federal Trade Commission", "Administrator of the Federal Emergency Management Agency",
    "Commissioner of Internal Revenue", "Director of the National Institutes of Health",
    "Administrator of the Centers for Medicare and Medicaid Services",
    "Director of the United States Office of Personnel Management", "Administrator of General Services",
    "Director of the Bureau of Alcohol, Tobacco, Firearms and Explosives",
    "Administrator of the Drug Enforcement Administration", "Director of the United States Secret Service",
    "Commissioner of U.S. Customs and Border Protection", "Director of U.S. Immigration and Customs Enforcement",
    "Commissioner of Social Security", "Director of the National Security Agency",
]


def log(msg):
    print(time.strftime("%H:%M:%S"), msg, flush=True)


def sparql(query, tries=6):
    for i in range(tries):
        try:
            r = requests.get(WDQS, params={"query": query, "format": "json"}, headers=UA, timeout=300)
            if r.status_code == 429:   # WDQS throttle: wait as long as it asks
                wait = int(r.headers.get("Retry-After", "120") or 120) + 5
                log(f"  wikidata 429: waiting {wait}s")
                time.sleep(wait)
                continue
            r.raise_for_status()
            out = []
            for b in r.json()["results"]["bindings"]:
                row = {}
                for k, v in b.items():
                    val = v["value"]
                    row[k] = val.rsplit("/", 1)[-1] if val.startswith("http://www.wikidata.org/entity/") else val
                out.append(row)
            return out
        except Exception as e:
            if i == tries - 1:
                raise
            wait = 20 * (i + 1)
            log(f"  wikidata {type(e).__name__}: retrying in {wait}s")
            time.sleep(wait)


HOLDERS = """
SELECT ?person ?personLabel ?pos ?posLabel ?start ?end ?distLabel ?partyLabel WHERE {{
  VALUES ?pos {{ {positions} }}
  ?person p:P39 ?st . ?st ps:P39 ?pos .
  OPTIONAL {{ ?st pq:P580 ?start }} OPTIONAL {{ ?st pq:P582 ?end }}
  OPTIONAL {{ ?st pq:P768 ?dist }} OPTIONAL {{ ?st pq:P4100 ?party }}
  FILTER NOT EXISTS {{ ?st wikibase:rank wikibase:DeprecatedRank }}
  FILTER(!BOUND(?end) || ?end >= "{since}T00:00:00Z"^^xsd:dateTime)
  FILTER(BOUND(?start))   # undated statements are mostly long-past holders
  ?person wdt:P31 wd:Q5 .
  SERVICE wikibase:label {{ bd:serviceParam wikibase:language "en". }}
}}"""


def positions():
    """position QID -> (label, relation_type, target node name, kind)."""
    pos = {}
    for r in sparql("""SELECT ?pos ?posLabel WHERE { ?state wdt:P31 wd:Q35657 . ?pos wdt:P1001 ?state ;
                       wdt:P31/wdt:P279* wd:Q4164871 . ?pos rdfs:label ?posLabel FILTER(lang(?posLabel)="en") }"""):
        label = r["posLabel"]
        if STATE_SKIP.search(label):
            continue
        for rx, rel in STATE_ROLES:
            if rx.search(label):
                pos[r["pos"]] = (label, rel, label, "state")
                break
    for r in sparql(f"""SELECT ?pos ?posLabel WHERE {{ ?pos wdt:P361 wd:{CABINET} .
                        ?pos rdfs:label ?posLabel FILTER(lang(?posLabel)="en") }}"""):
        pos.setdefault(r["pos"], (r["posLabel"], "FEDERAL_OFFICIAL", r["posLabel"], "federal"))
    vals = " ".join(json.dumps(x) + "@en" for x in SENIOR_POSTS)
    found = set()
    for r in sparql(f"""SELECT ?pos ?label WHERE {{ VALUES ?label {{ {vals} }} ?pos rdfs:label ?label ;
                        wdt:P31/wdt:P279* wd:Q4164871 . }}"""):
        found.add(r["label"])
        pos.setdefault(r["pos"], (r["label"], "FEDERAL_OFFICIAL", r["label"], "federal"))
    missing = sorted(set(SENIOR_POSTS) - found)
    return pos, missing


def holders(pos):
    rows = []
    qids = sorted(pos)
    for i in range(0, len(qids), 25):
        chunk = " ".join("wd:" + q for q in qids[i:i + 25])
        rows += sparql(HOLDERS.format(positions=chunk, since=SINCE))
        time.sleep(5)
    return rows


LEGISLATORS = "https://unitedstates.github.io/congress-legislators/legislators-{}.yaml"
CONGRESS_POS = {"rep": (HOUSE, "United States representative"), "sen": (SENATE, "United States senator")}


def congress_rows():
    """Rows shaped like the Wikidata holder rows, from the congress-legislators files.
    In the 'current' file the scheduled term end is not a departure, so those terms stay open."""
    import yaml
    rows = []
    for which in ("current", "historical"):
        r = requests.get(LEGISLATORS.format(which), headers=UA, timeout=300)
        r.raise_for_status()
        for m in yaml.load(r.content, Loader=getattr(yaml, "CSafeLoader", yaml.SafeLoader)):
            qid = (m.get("id") or {}).get("wikidata")
            nm = m.get("name") or {}
            name = nm.get("official_full") or " ".join(x for x in (nm.get("first"), nm.get("last")) if x)
            alt = " ".join(x for x in (nm.get("nickname"), nm.get("last")) if x) if nm.get("nickname") else ""
            if not qid or not name:
                continue
            for i, t in enumerate(m.get("terms") or []):
                end = str(t.get("end") or "")
                if end < SINCE:
                    continue
                pq, plabel = CONGRESS_POS[t["type"]]
                last = i == len(m["terms"]) - 1
                dist = t.get("state", "") + ("" if t["type"] == "sen" else f"-{t.get('district', '')}")
                rows.append({"person": qid, "personLabel": name, "altLabel": alt, "pos": pq, "posLabel": plabel,
                             "start": str(t.get("start") or ""), "end": "" if (which == "current" and last) else end,
                             "distLabel": dist, "partyLabel": t.get("party", "")})
    return rows


def terms(rows, pos, today):
    """(person QID, position QID) -> one record spanning its statements."""
    out = {}
    for r in rows:
        name = r.get("personLabel", "")
        if not name or re.fullmatch(r"Q\d+", name):
            continue
        k = (r["person"], r["pos"])
        start, end = (r.get("start") or "")[:10], (r.get("end") or "")[:10]
        t = out.setdefault(k, {"qid": r["person"], "name": name, "alt": r.get("altLabel", ""), "pos_qid": r["pos"],
                               "position": pos[r["pos"]][0],
                               "starts": [], "ends": [], "open": False, "districts": set(), "parties": set()})
        if start:
            t["starts"].append(start)
        if end:
            t["ends"].append(end)
        else:
            t["open"] = True
        if r.get("distLabel") and not re.fullmatch(r"Q\d+", r["distLabel"]):
            t["districts"].add(r["distLabel"])
        if r.get("partyLabel") and not re.fullmatch(r"Q\d+", r["partyLabel"]):
            t["parties"].add(r["partyLabel"])
    for t in out.values():
        t["start"] = min(t["starts"]) if t["starts"] else ""
        t["end"] = "" if t["open"] else max(t["ends"])
        t["elect"] = bool(t["starts"]) and min(t["starts"]) > today
        future = [s for s in t["starts"] if s > today]
        serving_now = t["open"] and any(s <= today for s in t["starts"])
        t["current"] = serving_now or (bool(t["end"]) and t["end"] >= today and t["start"] <= today)
        t["upcoming_term"] = bool(future)
    return out


def graph_names():
    """lower-case name -> the graph's own spelling (best connected), from the search index."""
    import gzip
    best = {}
    for e in json.load(gzip.open(os.path.join(HERE, "webapp", "data", "search_index.json.gz"))):
        k = e["canonical"].lower()
        if k not in best or e.get("degree", 0) > best[k][1]:
            best[k] = (e["canonical"], e.get("degree", 0))
    return {k: v[0] for k, v in best.items()}


def qid_names():
    """QID -> name from the verified-list files (written against graph names), except our own entries."""
    out = {}
    for path in (os.path.join(os.path.expanduser("~"), "qid_map.jsonl"), QID_IMPORTS):
        if not os.path.exists(path):
            continue
        with open(path, encoding="utf-8") as f:
            for line in f:
                try:
                    d = json.loads(line)
                except Exception:
                    continue
                if d.get("qid") and d.get("name") and d.get("source") != SOURCE:
                    out.setdefault(d["qid"], d["name"])
    return out


def resolve(t, names, byqid):
    """The graph's name for this person: by QID first, then the name, then the nickname form."""
    q = byqid.get(t["qid"])
    if q and q.lower() in names:
        return names[q.lower()]
    for cand in (t["name"], t.get("alt") or ""):
        if cand and cand.lower() in names:
            return names[cand.lower()]
    return None


def plan(tms, pos, names):
    rows, matched = [], set()
    node = {}
    byqid = qid_names()
    for t in tms.values():
        g = resolve(t, names, byqid)
        if g:
            matched.add(t["qid"])
        node[t["qid"]] = node.get(t["qid"]) or g or t["name"]
    for t in tms.values():
        _, rel, target, kind = pos[t["pos_qid"]]
        ev = {"source": SOURCE, "qid": t["qid"], "position_qid": t["pos_qid"], "position": t["position"],
              "start": t["start"], "end": t["end"], "current": t["current"], "elect": t["elect"]}
        if t["districts"]:
            ev["district"] = sorted(t["districts"])[-1]
        if t["parties"]:
            ev["party"] = sorted(t["parties"])
        ttype = "GOVERNMENT_BODY" if kind == "congress" else "GOVERNMENT"
        rows.append((t["qid"], node[t["qid"]], "PERSON", t["pos_qid"], target, ttype, rel, SOURCE,
                     json.dumps(ev, sort_keys=True)))
    # governors who served at the same time (overlapping terms since SINCE)
    gov = [t for t in tms.values() if pos[t["pos_qid"]][1] == "GOVERNOR" and t["start"]]
    far = "9999-12-31"
    for i, a in enumerate(gov):
        for b in gov[i + 1:]:
            if a["qid"] == b["qid"] or a["pos_qid"] == b["pos_qid"]:
                continue   # same seat = predecessor/successor, never fellows (Wikidata end dates can lag)
            # strict: a handover day (one ends the day the other starts) is not serving together
            if a["start"] < (b["end"] or far) and b["start"] < (a["end"] or far):
                x, y = sorted([a, b], key=lambda t: node[t["qid"]])
                ev = {"source": SOURCE, "qids": [x["qid"], y["qid"]], "positions": [x["position"], y["position"]],
                      "overlap_from": max(a["start"], b["start"]), "overlap_to": min(a["end"] or far, b["end"] or far)}
                rows.append((x["qid"], node[x["qid"]], "PERSON", y["qid"], node[y["qid"]], "PERSON",
                             "FELLOW_GOVERNOR", SOURCE, json.dumps(ev, sort_keys=True)))
    seen, uniq = set(), []
    for r in rows:   # one row per (source, target, relation): the unique index's key
        k = (r[1], r[4], r[6])
        if k not in seen:
            seen.add(k)
            uniq.append(r)
    return uniq, matched, node


# --- database (same helpers as load_sec_insiders.py) ---------------------------------
def connect(readonly=True):
    from load_sec_insiders import connect as c
    return c(readonly=readonly)


def existing_keys(conn, rows, batch=2000):
    """(source_name, target_name, relation_type) -> source_data, for keys already in the table."""
    found = {}
    keys = sorted({(r[1], r[4], r[6]) for r in rows})
    with conn.cursor() as cur:
        for i in range(0, len(keys), batch):
            ch = keys[i:i + batch]
            cur.execute("SELECT source_name, target_name, relation_type, source_data, evidence FROM relationships "
                        "WHERE (md5(source_name), md5(target_name), relation_type) IN "
                        "(SELECT md5(a), md5(b), c FROM unnest(%s::text[], %s::text[], %s::text[]) AS t(a, b, c))",
                        ([k[0] for k in ch], [k[1] for k in ch], [k[2] for k in ch]))
            for s, t, rel, src, ev in cur.fetchall():
                found[(s, t, rel)] = (src or "", ev)
    return found


def insert(conn, rows):
    from psycopg2.extras import execute_values
    with conn.cursor() as cur:
        execute_values(cur, "INSERT INTO relationships (source_id, source_name, source_type, target_id, target_name, "
                            "target_type, relation_type, source_data, evidence) VALUES %s ON CONFLICT DO NOTHING",
                       rows, page_size=max(1, len(rows)))
        n = cur.rowcount
    conn.commit()
    return n


def update_evidence(conn, rows):
    with conn.cursor() as cur:
        n = 0
        for r in rows:
            cur.execute("UPDATE relationships SET evidence = %s WHERE md5(source_name) = md5(%s) AND "
                        "md5(target_name) = md5(%s) AND relation_type = %s AND source_data = %s",
                        (r[8], r[1], r[4], r[6], SOURCE))
            n += cur.rowcount
    conn.commit()
    return n


def rename_own(conn, rows, apply=False):
    """Move this job's rows whose names changed (better graph match found later) onto the new
    names, matched by the QIDs in source_id / target_id. If the renamed row already exists, the
    old one is removed instead. Returns (renamed, removed)."""
    want = {(r[0], r[3], r[6]): (r[1], r[4]) for r in rows}
    renamed = removed = 0
    with conn.cursor() as cur:
        cur.execute("SELECT id, source_id, target_id, relation_type, source_name, target_name FROM relationships "
                    "WHERE source_data = %s", (SOURCE,))
        for rid, sid, tid, rel, sname, tname in cur.fetchall():
            w = want.get((sid, tid, rel))
            if not w or w == (sname, tname):
                continue
            cur.execute("SELECT 1 FROM relationships WHERE md5(source_name) = md5(%s) AND md5(target_name) = md5(%s) "
                        "AND relation_type = %s LIMIT 1", (w[0], w[1], rel))
            clash = cur.fetchone() is not None
            if apply:
                if clash:
                    cur.execute("DELETE FROM relationships WHERE id = %s AND source_data = %s", (rid, SOURCE))
                else:
                    cur.execute("UPDATE relationships SET source_name = %s, target_name = %s WHERE id = %s", (w[0], w[1], rid))
            removed += clash
            renamed += not clash
    if apply:
        conn.commit()
    return renamed, removed


def fix_verified_names(node):
    """Rewrite this job's own verified-list lines whose name changed."""
    if not os.path.exists(QID_IMPORTS):
        return 0
    lines, n = [], 0
    with open(QID_IMPORTS, encoding="utf-8") as f:
        for line in f:
            try:
                d = json.loads(line)
            except Exception:
                lines.append(line)
                continue
            if d.get("source") == SOURCE and d.get("qid") in node and node[d["qid"]] != d.get("name"):
                d["name"] = node[d["qid"]]
                n += 1
                line = json.dumps(d) + "\n"
            lines.append(line)
    if n:
        tmp = QID_IMPORTS + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.writelines(lines)
        os.replace(tmp, QID_IMPORTS)
    return n


def add_verified(tms, node):
    """Append QID-backed officeholders to the verified-list import file (dedup by QID)."""
    have = set()
    if os.path.exists(QID_IMPORTS):
        with open(QID_IMPORTS, encoding="utf-8") as f:
            for line in f:
                try:
                    have.add(json.loads(line)["qid"])
                except Exception:
                    pass
    new = {}
    for t in tms.values():
        if t["qid"] not in have and (t["current"] or t["elect"] or t["upcoming_term"]):
            new[t["qid"]] = node[t["qid"]]
    if new:
        with open(QID_IMPORTS, "a", encoding="utf-8") as f:
            for q, n in sorted(new.items(), key=lambda x: x[1]):
                f.write(json.dumps({"name": n, "qid": q, "source": SOURCE}) + "\n")
    return len(new)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--commit", action="store_true", help="write to the pipeline DB and the verified-list import")
    ap.add_argument("--telegram", action="store_true", help="send the summary to Telegram")
    a = ap.parse_args()
    today = dt.date.today().isoformat()
    try:
        log("positions")
        pos, missing_posts = positions()
        kinds = collections.Counter(v[3] for v in pos.values())
        log(f"  {len(pos)} positions: {dict(kinds)}; senior posts not found by label: {len(missing_posts)}")
        log("congress (congress-legislators)")
        crow = congress_rows()
        log(f"  {len(crow):,} House/Senate terms since {SINCE}")
        for q, (_, plabel) in ((HOUSE, CONGRESS_POS["rep"]), (SENATE, CONGRESS_POS["sen"])):
            pos[q] = (plabel, "MEMBER_OF_CONGRESS", CONGRESS_BODY[q], "congress")
        log("holders (wikidata)")
        tms = terms(holders({k: v for k, v in pos.items() if v[3] != "congress"}) + crow, pos, today)
        log(f"  {len(tms):,} person-position terms, {len({t['qid'] for t in tms.values()}):,} people")
        names = graph_names()
        rows, matched, node = plan(tms, pos, names)
        conn = connect()
        found = existing_keys(conn, rows)
        conn.close()
        new = [r for r in rows if (r[1], r[4], r[6]) not in found]
        stale = [r for r in rows if found.get((r[1], r[4], r[6]), ("", None))[0] == SOURCE
                 and found[(r[1], r[4], r[6])][1] != r[8]]
        report = summarize(tms, pos, rows, new, stale, matched, missing_posts, today, a.commit)
        if a.commit:
            conn = connect(readonly=False)
            n_ren, n_rm = rename_own(conn, rows, apply=True)
            found = existing_keys(conn, rows)
            new = [r for r in rows if (r[1], r[4], r[6]) not in found]
            n_ins = insert(conn, new) if new else 0
            n_upd = update_evidence(conn, stale) if stale else 0
            conn.close()
            n_fix = fix_verified_names(node)
            n_ver = add_verified(tms, node)
            report += (f"\nWritten: {n_ins:,} new links, {n_upd:,} refreshed, {n_ren:,} renamed to the graph's spelling"
                       f" ({n_rm:,} duplicates removed), {n_ver:,} names added to the verified list ({n_fix:,} renamed).")
        else:
            conn = connect()
            n_ren, n_rm = rename_own(conn, rows)
            conn.close()
            report += f"\nWould rename {n_ren:,} of this job's links to the graph's spelling ({n_rm:,} duplicates to remove)."
            report += "\nDry run: nothing written."
        os.makedirs(REPORT_DIR, exist_ok=True)
        path = os.path.join(REPORT_DIR, f"{today}{'' if a.commit else '_dryrun'}.txt")
        with open(path, "w", encoding="utf-8") as f:
            f.write(report + "\n\n" + detail(tms, pos, new, node))
        print(report)
        log(f"report: {path}")
        if a.telegram:
            from pipeline_health_check import send_telegram
            print("SENT" if send_telegram(report[:3800]) else "NOT_SENT")
    except Exception as e:
        if a.telegram:
            from pipeline_health_check import send_telegram
            send_telegram(f"officeholders refresh failed: {type(e).__name__}: {str(e)[:200]}")
        raise


def summarize(tms, pos, rows, new, stale, matched, missing_posts, today, commit):
    by_rel = collections.Counter(r[6] for r in new)
    people = {t["qid"] for t in tms.values()}
    elect = sorted({(pos[t["pos_qid"]][1], t["name"]) for t in tms.values() if t["elect"]})
    recent = sorted({(t["start"], t["name"], t["position"]) for t in tms.values()
                     if t["start"] and t["start"] >= (dt.date.today() - dt.timedelta(days=60)).isoformat()
                     and t["start"] <= today})
    left = sorted({(t["end"], t["name"], t["position"]) for t in tms.values()
                   if t["end"] and (dt.date.today() - dt.timedelta(days=60)).isoformat() <= t["end"] <= today})
    lines = [f"Officeholders refresh {today} ({'commit' if commit else 'dry run'})",
             f"{len(people):,} people in {len(pos)} offices; {len(matched):,} already in the graph by name, "
             f"{len(people) - len(matched):,} new names.",
             f"Links: {len(rows):,} planned, {len(new):,} new " + (f"({', '.join(f'{k} {v}' for k, v in by_rel.most_common())})" if new else "") +
             f", {len(stale):,} with changed dates/status."]
    if elect:
        c = collections.Counter(r for r, _ in elect)
        lines.append(f"Elected, not yet sworn in: {len(elect)} ({', '.join(f'{k} {v}' for k, v in c.most_common())})")
    if recent:
        lines.append(f"Started in the last 60 days: {len(recent)}: " + "; ".join(f"{n} ({p})" for _, n, p in recent[:12])
                     + (" ..." if len(recent) > 12 else ""))
    if left:
        lines.append(f"Left office in the last 60 days: {len(left)}: " + "; ".join(f"{n} ({p})" for _, n, p in left[:12])
                     + (" ..." if len(left) > 12 else ""))
    if missing_posts:
        lines.append(f"Senior posts with no Wikidata label match ({len(missing_posts)}): " + ", ".join(missing_posts))
    return "\n".join(lines)


def detail(tms, pos, new, node):
    out = ["NEW LINKS (person | relation | target | start-end)"]
    ev = {(r[1], r[4], r[6]): json.loads(r[8]) for r in new}
    for (s, t, rel), e in sorted(ev.items(), key=lambda x: (x[0][2], x[0][1], x[0][0])):
        span = f"{e.get('start', e.get('overlap_from', ''))}-{e.get('end', e.get('overlap_to', ''))}"
        out.append(f"{s} | {rel} | {t} | {span}" + (" | ELECT" if e.get("elect") else ""))
    return "\n".join(out)


if __name__ == "__main__":
    main()
