"""Meet-a-connector image + labelled world list for Jon Callaghan (Nov 30 graph, same scores as frontier.png)."""
import json, re, sys, math, importlib.util
import numpy as np, matplotlib
matplotlib.use("Agg"); import matplotlib.pyplot as plt
sp = importlib.util.spec_from_file_location("bw", r"C:\Users\johnk\Desktop\sixdegrees\build_worlds_data.py")
bw = importlib.util.module_from_spec(sp); sp.loader.exec_module(bw)

m = np.load("../sc4/measures.npz", allow_pickle=True); ex = np.load("../sc4/expected_namesakes.npy"); world = np.load("../sc4/world.npy")
names, cand, pr, deg = m["names"], m["cand"], m["pr"], m["deg"]
d = json.load(open("series_data.json", encoding="utf-8"))
# surnames so common that one node is often several people (the namesake score is built on mostly American names)
COMMON = set("""zhang wang li liu chen yang huang zhao wu zhou xu sun ma zhu hu guo he lin gao luo zheng liang xie song tang
han feng deng cao peng zeng cheng yu lu jiang wei kim lee park choi nguyen tran le pham shah patel kumar singh sharma gupta
agrawal agarwal rodriguez garcia martinez hernandez lopez gonzalez perez sanchez smith johnson williams brown jones""".split())

def best_known(w):
    ok = (ex < 0.5) & (deg >= 20) & (world[cand] == w) & (names != "Jon Callaghan")
    ok &= np.array([nm.split()[-1].lower().strip(".,") not in COMMON for nm in names])
    sel = np.where(ok)[0]
    if not len(sel): return None, None
    i = sel[np.argmax(pr[sel])]
    return str(names[i]), ("high" if deg[i] >= 50 and ex[i] < 0.2 else "low")

def tidy(o):
    t = bw.tidy_org(o)
    if t.startswith("True Ventures"): return "True Ventures funds"
    return re.sub(r",? (Inc|LLC|L\.L\.C|L\.P|Corporation)\.?$", "", t.replace(", Inc.", "").replace(" Inc.", "").replace(" INC.", "")).strip(" ,")
DON = {"Biden Victory Fund", "HARRIS VICTORY FUND"}
for r in d["worlds"]:
    r["best_known"], r["label_confidence"] = best_known(r["world"])
    orgs = []
    for o in r["via"]:
        if o in DON: continue
        t = tidy(o)
        if t not in orgs: orgs.append(t)
    r["via_companies"] = orgs
    r["via_donations"] = sorted(o for o in r["via"] if o in DON)
json.dump(d, open("series_data.json", "w", encoding="utf-8"), indent=1, ensure_ascii=False)
for r in d["worlds"]: print(r["world"], r["best_known"], r["label_confidence"], r["nodes_in_world"], r["via_companies"])

# --- image: 1080x1080, frontier.png style ---
FIRST = ["True Ventures funds", "Fitbit", "Peloton", "Madison Reed", "Ginger.io", "BrightRoll", "GigaOm", "Wild Salmon Center"]
REN = {"Peloton Interactive": "Peloton", "Giga Omni Media": "GigaOm"}
for r in d["worlds"]:
    v = [REN.get(o, o) for o in r["via_companies"]]
    r["via_companies"] = sorted(v, key=lambda o: (FIRST.index(o) if o in FIRST else 99, o))
json.dump(d, open("series_data.json", "w", encoding="utf-8"), indent=1, ensure_ascii=False)
plt.rcParams.update({"font.family": "Segoe UI"})
fig = plt.figure(figsize=(7.2, 7.2), dpi=150)
ax = fig.add_axes([0.0, 0.06, 1.0, 0.76]); ax.set_xlim(-1.75, 1.75); ax.set_ylim(-1.32, 1.32); ax.axis("off")
W = d["worlds"]; nW = len(W)
smax = max(math.log10(r["nodes_in_world"]) for r in W)
for j, r in enumerate(W):
    a = math.pi / 2 - 2 * math.pi * j / nW
    x, y = 0.80 * math.cos(a), 0.95 * math.sin(a)
    ax.plot([0, x], [0, y], color="#c2410c", lw=0.8 + 0.3 * len(r["via_companies"]), alpha=0.5, zorder=1)
    s = 70 + 330 * (math.log10(r["nodes_in_world"]) / smax) ** 3
    ax.scatter([x], [y], s=s, color="#9aa5b1", edgecolor="white", linewidth=1.5, zorder=2)
    via = r["via_companies"]
    vtxt = "via " + ", ".join(via[:2]) + (f" +{len(via) - 2} more" if len(via) > 2 else "")
    if j == 0:
        ax.text(x, y + 0.11, r["best_known"], ha="center", va="bottom", fontsize=10.5, fontweight="bold", color="#1f2933")
        ax.text(x, y + 0.11, vtxt, ha="center", va="top", fontsize=8.6, color="#52606d")
        continue
    ha = "left" if x > 0 else "right"; dx = 0.09 if x > 0 else -0.09
    ax.text(x + dx, y + 0.035, r["best_known"], ha=ha, va="bottom", fontsize=10.5, fontweight="bold", color="#1f2933")
    ax.text(x + dx, y + 0.02, vtxt, ha=ha, va="top", fontsize=8.6, color="#52606d")
ax.scatter([0], [0], s=1500, color="#c2410c", edgecolor="white", linewidth=3, zorder=4)
box = dict(boxstyle="round,pad=0.25", fc="white", ec="none", alpha=0.92)
ax.text(0, -0.19, "Jon Callaghan", ha="center", va="top", fontsize=14, fontweight="bold", color="#111", zorder=5, bbox=box)
ax.text(0, -0.34, "VC, True Ventures", ha="center", va="top", fontsize=10, color="#52606d", zorder=5, bbox=box)
sc = d["score"]
fig.text(0.05, 0.94, "Meet a connector", fontsize=21, fontweight="bold", color="#111")
fig.text(0.05, 0.875, f"Jon Callaghan's {sc['links']} public-record links reach {nW} separate worlds\n"
         "of the network. Each world is named for its best-known member.", fontsize=12, color="#52606d", va="top")
fig.text(0.05, 0.02, "hooconnex.com · public records, Nov 2026", fontsize=9, color="#52606d")
fig.savefig("callaghan_worlds.png"); print("ok")
