"""'Which worlds do your links reach?' (webapp/worlds.py)."""
import base64
import gzip
import json
import sys
from pathlib import Path

import numpy as np
import pytest

WEBAPP_DIR = Path(__file__).resolve().parent.parent
if str(WEBAPP_DIR) not in sys.path:
    sys.path.insert(0, str(WEBAPP_DIR))

import worlds  # noqa: E402


def _obj(n=10):
    w = np.array([0, 0, 1, 1, 2, -1, 0, 2, 1, 0], dtype=np.int16)[:n]
    return {"version": 1, "generated": "2026-11-30", "n_nodes": n, "first_node": "n0", "last_node": f"n{n - 1}",
            "world": base64.b64encode(w.tobytes()).decode("ascii"),
            "worlds": [{"id": "C1", "people": 1000, "orgs": ["Acme"], "names": ["A"]},
                       {"id": "C2", "people": 500, "orgs": ["Beta U"], "names": []},
                       {"id": "C3", "people": 200, "orgs": [], "names": ["Z"]}]}


def test_groups_links_by_world_most_links_first():
    d = worlds.WorldsData(_obj())
    out = worlds.summarize(d, {0: "Ann", 1: "Bob", 2: "Cy", 4: "Di", 5: "Ed", 6: "Fay"})
    assert out["links"] == 6 and out["outside"] == 1
    assert [r["id"] for r in out["worlds"]] == ["C1", "C2", "C3"]
    assert out["worlds"][0]["links"] == 3 and out["worlds"][0]["via"] == ["Ann", "Bob", "Fay"]
    assert out["worlds"][0]["orgs"] == ["Acme"] and out["total_worlds"] == 3


def test_ties_break_by_world_size():
    d = worlds.WorldsData(_obj())
    out = worlds.summarize(d, {4: "x", 2: "y"})      # one link each in C3 and C2
    assert [r["id"] for r in out["worlds"]] == ["C2", "C3"]


def test_via_is_capped():
    d = worlds.WorldsData(_obj())
    out = worlds.summarize(d, {i: f"p{i}" for i in (0, 1, 6, 9)})
    assert out["worlds"][0]["links"] == 4
    assert len(out["worlds"][0]["via"]) <= worlds.SHOW_LINKS


def test_empty_and_out_of_range():
    d = worlds.WorldsData(_obj())
    assert worlds.summarize(d, {})["worlds"] == []
    assert worlds.summarize(d, {99: "x"})["outside"] == 1


def test_load_matches_and_bad_length(tmp_path):
    p = tmp_path / "worlds_data.json.gz"
    with gzip.open(p, "wt", encoding="utf-8") as f:
        json.dump(_obj(), f)
    d = worlds.WorldsData.load(p)
    assert d.matches([f"n{i}" for i in range(10)])
    assert not d.matches([f"n{i}" for i in range(11)])
    bad = _obj()
    bad["n_nodes"] = 11
    with pytest.raises(ValueError):
        worlds.WorldsData(bad)
