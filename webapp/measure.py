"""Measuring whether the first payoff lands (gamification Phase 1a item 6;
plan ~/.claude/plans/peppy-imagining-lynx.md).

The question: what share of users get no path, only weak paths, or a strong
path once they've added a few links or places? Plus how the public pages are
used (demo searches typed vs the automatic example, puzzle plays and scores).

Events go to anonymous_events. Users appear only as a salted hash tag (to
count people, not queries) -- no names, emails or search targets.
"""
import hashlib
import json
import os

_SALT = os.environ.get("MEASURE_SALT", "hooconnex-measure-v1")

# A route good enough to ask for an introduction ("usable", decision in the
# plan) vs one that only shows distance.
STRONG_BANDS = {"Strong", "Plausible"}
OUTCOMES = ("none", "weak", "strong")


def user_tag(email):
    return hashlib.sha256((_SALT + "|" + (email or "").strip().lower()).encode()).hexdigest()[:12]


def outcome(bands):
    """'strong' / 'weak' / 'none' from the bands of the paths found."""
    bands = [b for b in bands if b]
    if any(b in STRONG_BANDS for b in bands):
        return "strong"
    return "weak" if bands else "none"


def start_event(email, summary, affs):
    """Metadata for one 'You are N steps from' summary (no names)."""
    degs = summary.get("degrees") or []
    found = [d for d in degs if d.get("steps") is not None]
    return {"u": user_tag(email), "links": summary.get("n_links", 0), "places": len(affs),
            "places_years": sum(1 for a in affs if a.get("start_year") or a.get("end_year")),
            "best": outcome([d.get("band") for d in found]),
            "reached": len(found), "of": len(degs),
            "min_steps": min((d["steps"] for d in found), default=None),
            "world_people": sum(w.get("count", 0) for w in summary.get("world") or [])}


def reach_event(email, res, n_links):
    paths = res.get("paths") or []
    return {"u": user_tag(email), "links": n_links, "best": outcome([p.get("band") for p in paths]),
            "steps": min((p.get("length") for p in paths), default=None)}


def _pct(part, whole):
    return round(100.0 * part / whole) if whole else None


def summarize(rows):
    """rows: [{"event_type", "metadata" (JSON text or dict), "timestamp"}],
    oldest first. Returns the report dict."""
    def meta(r):
        m = r.get("metadata")
        if isinstance(m, dict):
            return m
        try:
            return json.loads(m) if m else {}
        except (ValueError, TypeError):
            return {}

    first_start, last_start, reach_best = {}, {}, {}
    rank = {o: i for i, o in enumerate(OUTCOMES)}
    reach_q = {o: 0 for o in OUTCOMES}
    demo = {"typed": 0, "auto": 0, "typed_found": 0}
    puzzle = {"views": 0, "done": 0, "score": 0, "of": 0, "perfect": 0, "by_ref": {}}
    for r in rows:
        et, m = r.get("event_type"), meta(r)
        if et == "contrib_start" and m.get("u"):
            first_start.setdefault(m["u"], m)
            last_start[m["u"]] = m
        elif et == "my_reach" and m.get("u"):
            b = m.get("best", "none")
            reach_q[b] = reach_q.get(b, 0) + 1
            if rank.get(b, 0) >= rank.get(reach_best.get(m["u"], "none"), 0):
                reach_best[m["u"]] = b
        elif et == "demo_path":
            k = "auto" if m.get("auto") else "typed"
            demo[k] += 1
            if k == "typed" and m.get("found"):
                demo["typed_found"] += 1
        elif et == "puzzle_view":
            puzzle["views"] += 1
            ref = (m.get("ref") or "(none)")[:20]
            puzzle["by_ref"][ref] = puzzle["by_ref"].get(ref, 0) + 1
        elif et == "puzzle_done":
            puzzle["done"] += 1
            if "solved" in m:              # build-your-own-chain puzzle (2026-12-15)
                v2 = puzzle.setdefault("v2", {"games": 0, "solved": 0, "points": 0, "at_or_under_par": 0,
                                              "hints": 0, "wrong": 0})
                v2["games"] += 1
                v2["hints"] += int(m.get("hints") or 0)
                v2["wrong"] += int(m.get("wrong") or 0)
                if m.get("solved"):
                    v2["solved"] += 1
                    v2["points"] += int(m.get("points") or 0)
                    if int(m.get("links") or 99) <= int(m.get("par") or 0):
                        v2["at_or_under_par"] += 1
                continue
            puzzle["score"] += int(m.get("score") or 0)
            puzzle["of"] += int(m.get("of") or 0)
            if m.get("of") and m.get("score") == m.get("of"):
                puzzle["perfect"] += 1

    def dist(by_user):
        n = len(by_user)
        counts = {o: sum(1 for v in by_user.values() if (v if isinstance(v, str) else v.get("best")) == o)
                  for o in OUTCOMES}
        return {"users": n, **{o: counts[o] for o in OUTCOMES}, **{o + "_pct": _pct(counts[o], n) for o in OUTCOMES}}

    return {
        "n_steps_from": {"first_visit": dist(first_start), "latest": dist(last_start),
                         "median_places": _median([m.get("places", 0) for m in last_start.values()]),
                         "median_links": _median([m.get("links", 0) for m in last_start.values()])},
        "how_do_i_reach": {"by_user_best": dist(reach_best), "queries": reach_q},
        "demo": {**demo, "typed_found_pct": _pct(demo["typed_found"], demo["typed"])},
        "puzzle": {"views": puzzle["views"], "done": puzzle["done"],
                   "finish_pct": _pct(puzzle["done"], puzzle["views"]),
                   "avg_right_pct": _pct(puzzle["score"], puzzle["of"]), "perfect": puzzle["perfect"],
                   "views_by_ref": dict(sorted(puzzle["by_ref"].items(), key=lambda kv: -kv[1])[:10]),
                   **({"chain_games": {**puzzle["v2"],
                                       "solve_pct": _pct(puzzle["v2"]["solved"], puzzle["v2"]["games"]),
                                       "avg_points": round(puzzle["v2"]["points"] / puzzle["v2"]["solved"])
                                       if puzzle["v2"]["solved"] else 0}} if "v2" in puzzle else {})},
    }


def _median(xs):
    xs = sorted(x for x in xs if x is not None)
    if not xs:
        return None
    mid = len(xs) // 2
    return xs[mid] if len(xs) % 2 else (xs[mid - 1] + xs[mid]) / 2
