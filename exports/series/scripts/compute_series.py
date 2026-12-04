"""Series data on the Nov 30 graph (sha 084d6c...), same scores as the frontier post."""
import gzip, json, random, collections, time
import numpy as np, igraph as ig
t0 = time.time()
def log(*a): print(f"[{time.time()-t0:5.0f}s]", *a, flush=True)
SC4 = "../sc4/"
d = json.load(gzip.open("graph_nov30.json.gz", "rt", encoding="utf-8"))
nodes = d["nodes"]; n = len(nodes)
E = np.array([(u, v) for u, v, p, c in d["edges"]], dtype=np.int64)
don_only = np.array([bool(c) and all(x == "DONATION" for x in c) for u, v, p, c in d["edges"]])
cj_edges = [(u, v, p, c) for u, v, p, c in d["edges"] if u == 562497 or v == 562497]
del d
world = np.load(SC4 + "world.npy")
m = np.load(SC4 + "measures.npz", allow_pickle=True); ex = np.load(SC4 + "expected_namesakes.npy")
names = m["names"]; cand = m["cand"].astype(np.int64)

# --- the Nov 30 frontier scores (same formula as fbimg.py) ---
keep = (ex < 0.5) & (m["deg"] >= 50) & (names != "Amit Shah")
ld = np.log(m["deg"][keep]); lpr = np.log(m["pr"][keep]); y = np.log(m["ncom"][keep])
X = np.column_stack([np.ones(len(ld)), ld]); c, *_ = np.linalg.lstsq(X, y, rcond=None); sp = y - X @ c
pm = ((ld - ld.mean()) / ld.std() + (lpr - lpr.mean()) / lpr.std()) / 2; sp = (sp - sp.mean()) / sp.std()
rn = list(names[keep]); k = rn.index("Jon Callaghan")
score = {"reference_figures": int(keep.sum()), "central_z": round(float(pm[k]), 3), "spanning_z": round(float(sp[k]), 3),
         "central_pct": round(float((pm < pm[k]).mean() * 100), 1), "spanning_pct": round(float((sp < sp[k]).mean() * 100), 1),
         "links": int(m["deg"][names.tolist().index("Jon Callaghan")]), "fine_communities_reached": 22}
log("score", score)

# --- his worlds, each labelled by its best-known member (highest PageRank verified person, low namesake risk) ---
good = (ex < 0.5)
wc, prc, nmc = world[cand[good]], m["pr"][good], names[good]
best = {}
for w, p, nm in zip(wc, prc, nmc):
    if w >= 0 and nm != "Jon Callaghan" and (w not in best or p > best[w][0]):
        best[w] = (p, nm)
size = collections.Counter(world[world >= 0].tolist())
via = collections.defaultdict(list); donations = []
for u, v, p, cats in cj_edges:
    o = v if u == 562497 else u
    via[int(world[o])].append((nodes[o], cats))
rows = []
for w, lst in via.items():
    orgs = sorted({nm for nm, cats in lst})
    rows.append({"world": w, "best_known": best.get(w, (0, None))[1], "nodes_in_world": size[w],
                 "via": orgs, "kinds": sorted({x for _, cats in lst for x in cats})})
rows.sort(key=lambda r: -len(r["via"]))
for r in rows: log(r["world"], r["best_known"], r["nodes_in_world"], r["via"][:4])

# --- six degrees: hops between verified public figures ---
vset = cand[good]
G = ig.Graph(n=n, edges=E.tolist(), directed=False); G.simplify()
Gnd = ig.Graph(n=n, edges=E[~don_only].tolist(), directed=False); Gnd.simplify()
log("graphs", G.ecount(), Gnd.ecount())
random.seed(2026)
src = random.sample(vset.tolist(), 1000)
tg = vset.tolist()
def hops(g):
    hist = collections.Counter(); unreach = 0
    for j in range(0, len(src), 25):
        D = np.array(g.distances(source=src[j:j+25], target=tg), dtype=float)
        for a, s in enumerate(src[j:j+25]):
            row = D[a][np.array(tg) != s]
            unreach += int(np.isinf(row).sum())
            hist.update(row[np.isfinite(row)].astype(int).tolist())
    tot = sum(hist.values()); vals = np.repeat(list(hist.keys()), list(hist.values()))
    return {"pairs_sampled": tot + unreach, "connected_share": round(tot / (tot + unreach), 4),
            "mean_steps": round(float(vals.mean()), 2), "median_steps": int(np.median(vals)),
            "share_within_6": round(sum(c for h, c in hist.items() if h <= 6) / tot, 4),
            "max_steps": int(vals.max()), "histogram": {int(h): int(c) for h, c in sorted(hist.items())}}
six = {"verified_figures": int(len(vset)), "sources_sampled": len(src),
       "all_links": hops(G), "without_donation_only_links": hops(Gnd)}
log("six", {k: {kk: vv for kk, vv in v.items() if kk != "histogram"} if isinstance(v, dict) else v for k, v in six.items()})
json.dump({"score": score, "worlds": rows, "six_degrees": six, "graph_sha256": "084d6ca8f19c83c32a979a583d7e6a31903882f1c76f8d230847a80ba7d8e901"},
          open("series_data.json", "w", encoding="utf-8"), indent=1, ensure_ascii=False)
log("saved")
