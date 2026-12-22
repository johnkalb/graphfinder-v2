"""Paths to members of Congress (/demo/hill, /api/demo/hill/*, 2026-12-22): members by
state with new ones first, starting points are places or public figures only, private
people stay anonymous, and weak ties rank below working ties."""
import gzip
import json

import igraph as ig
import numpy as np
import pytest

from test_tester_api import client, pf, tester_data_dir  # noqa: F401 -- fixtures are used by name

pytestmark = pytest.mark.timeout(30)

NODES = ["Ohio State University", "Acme Corporation", "Pat Q Private", "Jane Senator", "Bob Rep",
         "Tom Hanks", "Unmapped Person", "Barack Obama", "Amazon", "ACME CORP PAC"]
EDGES = [("Ohio State University", "Pat Q Private"), ("Pat Q Private", "Jane Senator"),
         ("Acme Corporation", "Amazon"), ("Amazon", "Jane Senator"), ("Tom Hanks", "Jane Senator"),
         ("Barack Obama", "Bob Rep"), ("ACME CORP PAC", "Acme Corporation")]
CALLS = []
MEMBERS = {
    "built": "2026-12-22", "congress_start": "2025-01-03", "states": {"OH": "Ohio", "WY": "Wyoming"},
    "members": [
        {"name": "Jane Senator", "names": ["Jane Senator"], "chamber": "Senate", "state": "OH", "district": None,
         "party": "Democrat", "new": True, "since": "2025-01", "url": "https://senator.senate.gov", "bioguide": "S1"},
        {"name": "Robert Rep", "names": ["Robert Rep", "Bob Rep"], "chamber": "House", "state": "OH", "district": 3,
         "party": "Republican", "new": False, "since": "2013-01", "url": "https://rep.house.gov", "bioguide": "R1"},
        {"name": "Unmapped Person", "names": ["Unmapped Person"], "chamber": "House", "state": "OH", "district": 4,
         "party": "Republican", "new": False, "since": "2019-01", "url": "", "bioguide": "U1"},
        {"name": "Wy Member", "names": ["Wy Member"], "chamber": "House", "state": "WY", "district": 0,
         "party": "Republican", "new": False, "since": "2023-01", "url": "", "bioguide": "W1"},
    ]}


def _step(node, relation=None):
    return {"node": node, "label": node, "relation": relation, "prob": 0.8, "cats": [], "deceased": None, "sci": 50}


def fake_paths(a, b, *args, exclude=None, **kw):
    CALLS.append((a, b, tuple(exclude or ())))
    if a == "Ohio State University" and b == "Jane Senator":
        return {"paths": [{"length": 2, "path": [_step(a, "MEMBERSHIP"), _step("Pat Q Private", "FRIEND"), _step(b)]}]}
    if a == "Acme Corporation" and b == "Jane Senator":   # shorter by nothing, but via a donation: ranks second
        return {"paths": [{"length": 2, "path": [_step(a, "DONATION"), _step("Amazon", "DONATION"), _step(b)]}]}
    if a == "Tom Hanks" and b == "Jane Senator":
        return {"paths": [{"length": 1, "path": [_step(a, "CREATIVE_COLLAB"), _step(b)]}]}
    return {"paths": []}


@pytest.fixture(autouse=True)
def env(monkeypatch, tmp_path):
    g = ig.Graph(n=len(NODES))
    idx = {n: i for i, n in enumerate(NODES)}
    g.add_edges([(idx[a], idx[b]) for a, b in EDGES])
    p = tmp_path / "hill_members.json.gz"
    with gzip.open(p, "wt", encoding="utf-8") as f:
        json.dump(MEMBERS, f)
    monkeypatch.setattr(pf, "_HILL_PATH", p)
    monkeypatch.setattr(pf, "_hill_state", {"mtime": None, "data": None, "nodes": {}})
    monkeypatch.setattr(pf, "_igraph_graph", g)
    monkeypatch.setattr(pf, "_igraph_nodes", NODES)
    monkeypatch.setattr(pf, "_igraph_name_to_idx", idx)
    monkeypatch.setattr(pf, "_igraph_prob", np.full(len(EDGES), 0.8))
    monkeypatch.setattr(pf, "_puzzle_period_index", (None, {}))
    monkeypatch.setattr(pf, "_load_demo_verified",
                        lambda: {"jane senator", "bob rep", "tom hanks", "barack obama", "wy member"})
    monkeypatch.setattr(pf, "_graph_backend_ready", lambda: True)
    monkeypatch.setattr(pf, "_path_process_pool", None)
    monkeypatch.setattr(pf, "_find_path_dispatch", fake_paths)
    monkeypatch.setattr(pf, "_map_exclude_nodes", None)
    pf._map_cache.clear()
    pf._demo_hits.clear()
    CALLS.clear()
    yield
    pf._map_cache.clear()
    pf._demo_hits.clear()


def test_page_is_public_and_lists_states(client):
    r = client.get("/demo/hill", params={"ref": "fb-hill", "state": "OH"})
    assert r.status_code == 200
    assert "Want to work for a member of Congress?" in r.text
    assert '["OH", "Ohio"]' in r.text and '["WY", "Wyoming"]' in r.text
    assert "__STATES__" not in r.text and "__NODES__" not in r.text and "__TURNSTILE" not in r.text
    assert "/request-access/submit" in r.text and "isn't affiliated with any member of Congress" in r.text


def test_members_new_first_and_unmapped_flagged(client):
    d = client.get("/api/demo/hill/members", params={"state": "oh"}).json()
    assert d["state"] == "Ohio"
    ms = d["members"]
    assert [m["id"] for m in ms] == ["S1", "R1", "U1"]           # file order: new, senators, House
    assert ms[0]["new"] and ms[0]["title"] == "Senator"
    assert ms[1]["available"] and ms[1]["title"] == "Representative"   # found by its other name, "Bob Rep"
    assert not ms[2]["available"]                                  # not a verified public figure in the graph
    assert client.get("/api/demo/hill/members", params={"state": "ZZ"}).status_code == 400


def test_route_from_a_place_keeps_private_people_anonymous(client):
    d = client.get("/api/demo/hill/route", params={"to": "S1", "place": "Ohio State University"}).json()
    r = d["routes"][0]
    assert d["to"]["name"] == "Jane Senator" and d["to"]["url"] == "https://senator.senate.gov"
    assert r["kind"] == "place" and r["steps"] == 3
    assert [s["label"] for s in r["path"]] == ["Ohio State University", "A private individual", "Jane Senator"]
    assert "Pat Q Private" not in json.dumps(d)


def test_working_ties_rank_above_donations(client):
    d = client.get("/api/demo/hill/route",
                   params=[("to", "S1"), ("place", "Acme Corporation"), ("place", "Ohio State University")]).json()
    assert [r["from"] for r in d["routes"]][0] in ("Ohio State University", "Acme Corporation")
    acme = next(r for r in d["routes"] if r["from"] == "Acme Corporation")
    assert acme["path"][0]["weak"] and acme["path"][1]["weak"]


def test_route_from_a_public_figure(client):
    d = client.get("/api/demo/hill/route", params={"to": "S1", "person": "Tom Hanks"}).json()
    r = d["routes"][0]
    assert r["kind"] == "person" and r["steps"] == 2 and r["path"][-1]["label"] == "Jane Senator"


def test_private_people_cant_be_a_starting_point(client):
    for who in ("Pat Q Private", "Nobody Atall", "Jane Senator"):   # private, unknown, the target itself
        r = client.get("/api/demo/hill/route", params={"to": "S1", "person": who})
        assert r.status_code == 400 and r.json()["error"] == "person_not_in_network"
    assert not CALLS


def test_route_refuses_bad_input(client):
    assert client.get("/api/demo/hill/route", params={"to": "XX", "place": "Amazon"}).json()["error"] == "unknown_member"
    assert client.get("/api/demo/hill/route", params={"to": "U1", "place": "Amazon"}).json()["error"] == "member_not_in_graph"
    assert client.get("/api/demo/hill/route", params={"to": "S1", "place": "ACME CORP PAC"}).json()["error"] == "pick_from_list"
    assert client.get("/api/demo/hill/route", params={"to": "S1"}).json()["error"] == "no_start"
    assert not CALLS


def test_no_path_returns_empty_route(client):
    d = client.get("/api/demo/hill/route", params={"to": "R1", "place": "Amazon"}).json()
    assert d["routes"] == [{"from": "Amazon", "kind": "place", "steps": None, "path": []}]


def test_up_to_six_sources(client):
    places = ["Ohio State University", "Acme Corporation", "Amazon"]
    client.get("/api/demo/hill/route", params=[("to", "S1")] + [("place", p) for p in places] + [("person", "Tom Hanks")])
    assert {c[0] for c in CALLS} == set(places) | {"Tom Hanks"}


def test_target_is_never_excluded(client):
    client.get("/api/demo/hill/route", params={"to": "R1", "place": "Amazon"})
    assert all("Bob Rep" not in c[2] for c in CALLS)


def test_hill_events(client):
    for e in ("hill_state", "hill_try", "hill_nopath", "hill_history", "hill_signup_sent"):
        assert client.get("/api/demo/map/event", params={"e": e, "ref": "fb-hill"}).json() == {"ok": True}
