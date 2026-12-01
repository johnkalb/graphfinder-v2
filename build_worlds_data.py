"""Data for "Which worlds do your links reach?" (My links).

A world is a level-1 community from build_community_hierarchy.py: a group of
people the network falls into on its own (linked more to each other than to
anyone else). The panel tells a user which worlds their own links land in and
names each world by its organizations and best-known people. It does NOT
compare users with public figures: tried 2026-11-30 and every user came out
on top, because public figures' record-based links cluster while users'
contacts scatter (and common-name contacts land on arbitrary namesakes).

Output webapp/data/worlds_data.json.gz (JSON, for rebuild_and_deploy.py's
parse check):
  world   int16 per node, base64, in graph_scored node order (the site's
          igraph vertex order), -1 = none. People get their level-1
          community; organizations get the world most of their linked
          people belong to.
  worlds  [{id, people, orgs, names}] indexed by that int16.
The site never builds a per-node Python list from it (project_demo_oom_fix).

Runs in rebuild_and_deploy.py after build_community_hierarchy.py, cwd =
BUILD_DIR. Best-effort. ~2 min.
"""
import base64
import datetime
import gzip
import json
import re
import time

import numpy as np

SCORED = "webapp/data/graph_scored.json.gz"
COMMS = "webapp/data/communities.json.gz"
MEMBERS = "webapp/data/community_members.tsv.gz"
OUT = "webapp/data/worlds_data.json.gz"
N_ORGS = 4
N_NAMES = 4


ERA = re.compile(r"\s*\(in \d{4}[–-]\d{4}\)$")   # "Acme (in 2016-2019)" period nodes
SMALL = {"of", "and", "the", "for", "in", "on", "at", "to", "a", "an", "&"}
ACRONYMS = {"IBEW", "AFL", "CIO", "US", "USA", "UK", "IBM", "BOE", "SEIU", "UAW", "NEA", "AFT", "AFGE",
            "UFCW", "IUOE", "IATSE", "NAACP", "YMCA", "YWCA", "UCLA", "USC", "MIT", "NYU", "SUNY", "CUNY"}


def tidy_org(name):
    """'INTERNATIONAL BUSINESS MACHINES CORPORATION (in 2020-2023)' ->
    'International Business Machines Corporation'. Short all-caps tokens
    (IBEW, AFL-CIO, LLC) stay as they are."""
    name = " ".join(ERA.sub("", name).split())
    if not name.isupper():
        return name
    out = []
    for k, w in enumerate(name.split()):
        core = w.strip(",.()&")
        if (core in ACRONYMS or ("-" in core and len(core) <= 10)
                or (core and not any(ch in "AEIOUY" for ch in core))):   # LLC, NY, PLLC
            out.append(w)
        elif k and w.lower() in SMALL:
            out.append(w.lower())
        else:
            out.append(w.capitalize())
    return " ".join(out)


def world_orgs(c):
    seen, out = set(), []
    for o, _ in c.get("top_orgs", []):
        t = tidy_org(o)
        if t.lower() not in seen:
            seen.add(t.lower())
            out.append(t)
        if len(out) >= N_ORGS:
            break
    return out


def main():
    t0 = time.time()

    def log(*a):
        print(f"[worlds {time.time() - t0:5.0f}s]", *a, flush=True)

    with gzip.open(COMMS, "rt", encoding="utf-8") as f:
        comms = json.load(f)["communities"]
    level1 = sorted((c for c in comms.values() if c["level"] == 1), key=lambda c: -c["people"])
    widx = {c["id"]: k for k, c in enumerate(level1)}
    assert len(level1) < 32000

    with gzip.open(SCORED, "rt", encoding="utf-8") as f:
        d = json.load(f)
    # The site's igraph (pathfinder._load_igraph) gives a repeated name ONE
    # vertex, at its first appearance; match that order exactly (51 repeats
    # on 2026-11-30), or the site rejects the file as from another build.
    name_idx, remap, nodes = {}, np.empty(len(d["nodes"]), dtype=np.int64), []
    for k, s in enumerate(d["nodes"]):
        i = name_idx.get(s)
        if i is None:
            i = name_idx[s] = len(nodes)
            nodes.append(s)
        remap[k] = i
    n = len(nodes)
    world = np.full(n, -1, dtype=np.int16)
    placed = 0
    with gzip.open(MEMBERS, "rt", encoding="utf-8") as f:
        for line in f:
            name, _, chain = line.rstrip("\n").partition("\t")
            i = name_idx.get(name)
            w = widx.get(chain.split(",", 1)[0])
            if i is not None and w is not None:
                world[i] = w
                placed += 1
    del name_idx
    log("people placed", placed, "of", n, "nodes;", len(level1), "worlds")

    # organizations (and anyone unplaced): the world most of their placed neighbours are in
    e = remap[np.array([(u, v) for u, v, p, c in d["edges"]], dtype=np.int64)]
    del d, remap
    a, b = np.concatenate([e[:, 0], e[:, 1]]), np.concatenate([e[:, 1], e[:, 0]])
    del e
    keep = (world[a] < 0) & (world[b] >= 0)
    a, wb = a[keep], world[b[keep]].astype(np.int64)
    key, cnt = np.unique(a * 32768 + wb, return_counts=True)
    who, w = key // 32768, key % 32768
    order = np.lexsort((-cnt, who))          # per node, biggest count first
    who, w = who[order], w[order]
    first = np.ones(len(who), dtype=bool)
    first[1:] = who[1:] != who[:-1]
    world[who[first]] = w[first].astype(np.int16)
    log("others placed by neighbours", int(first.sum()))

    out = {"version": 1, "generated": datetime.date.today().isoformat(),
           "n_nodes": n, "first_node": nodes[0], "last_node": nodes[-1],
           "world": base64.b64encode(world.tobytes()).decode("ascii"),
           "worlds": [{"id": c["id"], "people": c["people"],
                       "orgs": world_orgs(c),
                       "names": [p for p, _ in c.get("nameable_people", [])[:N_NAMES]]}
                      for c in level1]}
    with gzip.open(OUT + ".tmp", "wt", encoding="utf-8") as f:
        json.dump(out, f, separators=(",", ":"))
    import os
    os.replace(OUT + ".tmp", OUT)
    log("wrote", OUT, os.path.getsize(OUT), "bytes")


if __name__ == "__main__":
    main()
