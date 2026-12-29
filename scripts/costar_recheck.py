#!/usr/bin/env python3
"""Re-check GDELT_HAIKU CO_STAR links for actor-vs-role mistakes (2026-12-28).

The Oct 12-13 Haiku pass (gdelt_haiku_classify.py) labelled pairs CO_STAR when
an article named an actor and the CHARACTER they play -- e.g. "starred Al
Pacino as Roy Cohn ... The cast also included Meryl Streep" became a Meryl
Streep -- Roy Cohn creative link, and Jeremy Strong got linked to Roy Cohn
and Lee Harvey Oswald. This asks Haiku, for every promoted CO_STAR pair,
what role each name plays in the supporting passage, and demotes the pair
when either name is a character (fictional, or a real person portrayed).

  python scripts/costar_recheck.py check            # API calls -> logs/costar_recheck.jsonl
  python scripts/costar_recheck.py report           # counts + samples
  python scripts/costar_recheck.py apply            # dry run
  python scripts/costar_recheck.py apply --commit   # back up + delete relationships rows,
                                                    # mark gdelt_haiku_review verdict='role_not_costar'

Undo: logs/costar_recheck_backup_<ts>.jsonl holds every deleted row; re-insert
those and set verdict back to 'promoted'.
"""
import argparse
import concurrent.futures as cf
import json
import os
import re
import sys
import time

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, r"C:\Users\johnk\AppData\Local\hermes\scripts")
from pg_secret import load_secret  # noqa: E402
import psycopg2  # noqa: E402

MODEL = "claude-haiku-5-5"
OUT = os.path.join(HERE, "logs", "costar_recheck.jsonl")
PRICE_IN, PRICE_OUT = 1.0 / 1e6, 5.0 / 1e6  # conservative accounting only
CAP_USD = 10.0

SYSTEM = """You check credits in news passages. Given a passage and two names, say what each name refers to IN THIS PASSAGE:
performer - a real person who acted, sang, hosted, voiced or otherwise performed in the production described
creator - a real person who directed, wrote, or produced it
character - a role in the production: a fictional character, OR a real person being portrayed by an actor (e.g. in "Al Pacino as Roy Cohn", Roy Cohn is a character)
other - anything else (subject of the article, unrelated person, unclear)
Then say whether the passage shows the two names WORKED ON THE SAME production together (both as performers or creators). Record with the record_check tool."""

TOOL = {
    "name": "record_check",
    "description": "Record what each name is in the passage.",
    "input_schema": {
        "type": "object",
        "properties": {
            "a_is": {"type": "string", "enum": ["performer", "creator", "character", "other"]},
            "b_is": {"type": "string", "enum": ["performer", "creator", "character", "other"]},
            "same_production": {"type": "boolean"},
        },
        "required": ["a_is", "b_is", "same_production"],
    },
}

_WS = re.compile(r"\s+")


def norm(s):
    s = (s or "").replace("\u2019", "'").replace("\u2018", "'").replace("\u201c", '"').replace("\u201d", '"')
    return _WS.sub(" ", s).strip()


def context(excerpts, quote, pad=700):
    ex, q = norm(excerpts), norm(quote)
    i = ex.lower().find(q.lower())
    if i < 0:
        return q
    return ex[max(0, i - pad): i + len(q) + pad]


def connect():
    return psycopg2.connect(load_secret("DATABASE_URL"))


def load_pairs():
    db = connect()
    cur = db.cursor()
    cur.execute("SELECT pair_hash, name_a, name_b, quote, excerpts FROM gdelt_haiku_review "
                "WHERE verdict='promoted' AND label='CO_STAR' ORDER BY pair_hash")
    rows = cur.fetchall()
    db.close()
    return rows


def done_hashes():
    if not os.path.exists(OUT):
        return {}
    out = {}
    for line in open(OUT, encoding="utf-8"):
        r = json.loads(line)
        out[r["pair_hash"]] = r
    return out


def check(args):
    import anthropic
    client = anthropic.Anthropic(api_key=load_secret("ANTHROPIC_API_KEY"))
    rows = load_pairs()
    done = done_hashes()
    todo = [r for r in rows if r[0] not in done][: args.limit or None]
    spent = sum(d.get("cost", 0) for d in done.values())
    print(f"{len(rows)} CO_STAR pairs, {len(done)} already checked, {len(todo)} to do, ${spent:.2f} spent", flush=True)

    def one(r):
        h, a, b, quote, ex = r
        passage = context(ex, quote)
        for attempt in range(5):
            try:
                msg = client.messages.create(
                    model=MODEL, max_tokens=200, system=SYSTEM, tools=[TOOL],
                    tool_choice={"type": "tool", "name": "record_check"},
                    messages=[{"role": "user", "content": f"Name A: {a}\nName B: {b}\n\nPassage:\n{passage}"}])
                break
            except Exception as e:  # rate limits / overload: back off
                if attempt == 4:
                    return {"pair_hash": h, "error": str(e)[:200]}
                time.sleep(5 * (attempt + 1))
        ti = next((c.input for c in msg.content if getattr(c, "type", "") == "tool_use"), {}) or {}
        cost = msg.usage.input_tokens * PRICE_IN + msg.usage.output_tokens * PRICE_OUT
        keep = (ti.get("a_is") in ("performer", "creator") and ti.get("b_is") in ("performer", "creator")
                and bool(ti.get("same_production")))
        return {"pair_hash": h, "name_a": a, "name_b": b, "quote": quote, **ti, "keep": keep, "cost": cost}

    n = 0
    with open(OUT, "a", encoding="utf-8") as f, cf.ThreadPoolExecutor(8) as pool:
        for res in pool.map(one, todo):
            if "error" in res:
                print("error", res, flush=True)
                continue
            f.write(json.dumps(res) + "\n")
            f.flush()
            spent += res["cost"]
            n += 1
            if n % 200 == 0:
                print(f"  {n}/{len(todo)} ${spent:.2f}", flush=True)
            if spent > CAP_USD:
                print("spend cap reached", flush=True)
                break
    print(f"checked {n}; total spent ${spent:.2f}")


VERIFY_MODEL = "claude-sonnet-5-5"
VERIFY_OUT = os.path.join(HERE, "logs", "costar_recheck_verify.jsonl")
VERIFY_SYSTEM = """Decide whether a name in a news passage is used as a ROLE: a character (fictional, or a real person) that SOMEONE ELSE in the production plays, portrays, or voices. Examples: in "Al Pacino as Roy Cohn", Roy Cohn is a role and Al Pacino is not. In "Tom Hanks plays astronaut Jim Lovell", Jim Lovell is a role. In "the cast includes Tom Selleck and Len Cariou", neither is a role -- they are actors. An actor named in a cast list, or credited for playing someone, is NOT a role. Record with the record_role tool."""
VERIFY_TOOL = {"name": "record_role", "description": "Record whether each name is a role played by someone else.",
               "input_schema": {"type": "object", "properties": {
                   "a_is_role": {"type": "boolean"}, "b_is_role": {"type": "boolean"}},
                   "required": ["a_is_role", "b_is_role"]}}


def load_verify():
    if not os.path.exists(VERIFY_OUT):
        return {}
    return {json.loads(l)["pair_hash"]: json.loads(l) for l in open(VERIFY_OUT, encoding="utf-8")}


def verify(args):
    """Second opinion (Sonnet) on Haiku's 'character' flags: in the full run
    Haiku also called real actors 'characters' (Selleck, Crowe, Eisenberg)."""
    import anthropic
    client = anthropic.Anthropic(api_key=load_secret("ANTHROPIC_API_KEY"))
    flagged = [r for r in done_hashes().values() if "character" in (r.get("a_is"), r.get("b_is"))]
    have = load_verify()
    excerpts = {h: ex for h, _, _, _, ex in load_pairs()}
    todo = [r for r in flagged if r["pair_hash"] not in have]
    print(f"{len(flagged)} flagged, {len(todo)} to verify", flush=True)

    def one(r):
        passage = context(excerpts.get(r["pair_hash"], ""), r["quote"])
        for attempt in range(5):
            try:
                msg = client.messages.create(
                    # Sonnet 5.5 rejects forced tool_choice ("tool"/"any"), so auto + instruction
                    model=VERIFY_MODEL, max_tokens=1000, system=VERIFY_SYSTEM, tools=[VERIFY_TOOL],
                    tool_choice={"type": "auto"},
                    messages=[{"role": "user", "content": f"Name A: {r['name_a']}\nName B: {r['name_b']}\n\nPassage:\n{passage}"}])
                break
            except Exception as e:
                if attempt == 4 or "invalid_request_error" in str(e):
                    return {"pair_hash": r["pair_hash"], "error": str(e)[:300]}
                time.sleep(5 * (attempt + 1))
        ti = next((c.input for c in msg.content if getattr(c, "type", "") == "tool_use"), None)
        if not isinstance(ti, dict):
            return {"pair_hash": r["pair_hash"], "error": "no tool call"}
        return {"pair_hash": r["pair_hash"], **ti}

    with open(VERIFY_OUT, "a", encoding="utf-8") as f, cf.ThreadPoolExecutor(6) as pool:
        for res in pool.map(one, todo):
            if "error" in res:
                print("error", res, flush=True)
                continue
            f.write(json.dumps(res) + "\n")
    print("verified", len(load_verify()))


_VERIFIED = None
# Hand-reviewed false flags (real co-stars both models called "characters").
KEEP_PAIRS = {frozenset(("Richard Dreyfuss", "Robert Shaw"))}  # Jaws, 1975


def is_drop(r):
    """Demote only when a name is a role (fictional or a portrayed real
    person) by BOTH Haiku and the Sonnet verify pass. same_production=False
    alone also flagged true co-stars in the pilot (Kudrow/Selleck, Friends),
    so it is recorded but not acted on."""
    global _VERIFIED
    if _VERIFIED is None:
        _VERIFIED = load_verify()
    if "character" not in (r.get("a_is"), r.get("b_is")):
        return False
    if frozenset((r["name_a"], r["name_b"])) in KEEP_PAIRS:
        return False
    v = _VERIFIED.get(r["pair_hash"])
    return bool(v and (v.get("a_is_role") or v.get("b_is_role")))


def report(args):
    d = list(done_hashes().values())
    drop = [r for r in d if is_drop(r)]
    print(f"{len(d)} checked; keep {len(d) - len(drop)}; demote {len(drop)}; ${sum(r['cost'] for r in d):.2f}")
    from collections import Counter
    print(Counter((r.get("a_is"), r.get("b_is"), r.get("same_production")) for r in drop).most_common(10))
    for r in drop[: args.n]:
        print(f" - {r['name_a']} [{r.get('a_is')}] | {r['name_b']} [{r.get('b_is')}] :: {r['quote'][:140]}")


def apply(args):
    drop = [r for r in done_hashes().values() if is_drop(r)]
    db = connect()
    cur = db.cursor()
    pairs = [(r["name_a"], r["name_b"]) for r in drop]
    found = []
    for a, b in pairs:
        cur.execute("SELECT * FROM relationships WHERE source_data='GDELT_HAIKU' AND relation_type='CO_STAR' "
                    "AND ((source_name=%s AND target_name=%s) OR (source_name=%s AND target_name=%s))", (a, b, b, a))
        cols = [c[0] for c in cur.description]
        found += [dict(zip(cols, row)) for row in cur.fetchall()]
    print(f"{len(drop)} pairs to demote; {len(found)} relationships rows match")
    if not args.commit:
        print("dry run -- pass --commit to delete")
        return
    ts = time.strftime("%Y%m%d_%H%M%S")
    bpath = os.path.join(HERE, "logs", f"costar_recheck_backup_{ts}.jsonl")
    with open(bpath, "w", encoding="utf-8") as f:
        for row in found:
            f.write(json.dumps(row, default=str) + "\n")
    for a, b in pairs:
        cur.execute("DELETE FROM relationships WHERE source_data='GDELT_HAIKU' AND relation_type='CO_STAR' "
                    "AND ((source_name=%s AND target_name=%s) OR (source_name=%s AND target_name=%s))", (a, b, b, a))
    cur.execute("UPDATE gdelt_haiku_review SET verdict='role_not_costar', updated_at=now() "
                "WHERE pair_hash = ANY(%s) AND verdict='promoted'", ([r["pair_hash"] for r in drop],))
    print(f"review rows marked: {cur.rowcount}")
    db.commit()
    db.close()
    print(f"deleted {len(found)} rows; backup {bpath}")


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("cmd", choices=["check", "verify", "report", "apply"])
    p.add_argument("--limit", type=int)
    p.add_argument("--commit", action="store_true")
    p.add_argument("-n", type=int, default=40)
    a = p.parse_args()
    {"check": check, "verify": verify, "report": report, "apply": apply}[a.cmd](a)
