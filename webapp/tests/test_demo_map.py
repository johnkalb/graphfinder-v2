""""Find your map" (/demo/map, /api/demo/map*, 2026-12-19): public, places are
organizations or schools only, private people stay anonymous, and the first
link reads "people at <place>"."""
import igraph as ig
import numpy as np
import pytest

from test_tester_api import client, pf, tester_data_dir  # noqa: F401 -- fixtures are used by name

pytestmark = pytest.mark.timeout(30)

NODES = ["Ohio State University", "Acme Corporation", "ACME CORP PAC", "Pat Q Private", "Jeff Bezos", "Amazon",
         "Acme Corporation (in 2016–2019)", "Barack Obama", "Smith for Congress"]
EDGES = [("Ohio State University", "Pat Q Private"), ("Pat Q Private", "Jeff Bezos"), ("Amazon", "Jeff Bezos"),
         ("Acme Corporation", "Amazon"), ("ACME CORP PAC", "Acme Corporation"),
         ("Acme Corporation (in 2016–2019)", "Acme Corporation"), ("Barack Obama", "Jeff Bezos"),
         ("Smith for Congress", "Amazon")]
CALLS = []


def _step(node, relation=None):
    return {"node": node, "label": node, "relation": relation, "prob": 0.8, "cats": [], "deceased": None, "sci": 50}


def fake_paths(a, b, *args, exclude=None, **kw):
    CALLS.append((a, b, tuple(exclude or ())))
    if a == "Ohio State University":
        return {"paths": [{"length": 2, "path": [_step(a, "MEMBERSHIP"), _step("Pat Q Private", "FRIEND"), _step(b)]}]}
    if a == "Acme Corporation":
        return {"paths": [{"length": 2, "path": [_step(a, "FINANCIAL"), _step("Amazon", "EMPLOYMENT"), _step(b)]}]}
    return {"paths": []}


@pytest.fixture(autouse=True)
def env(monkeypatch):
    g = ig.Graph(n=len(NODES))
    idx = {n: i for i, n in enumerate(NODES)}
    g.add_edges([(idx[a], idx[b]) for a, b in EDGES])
    monkeypatch.setattr(pf, "_igraph_graph", g)
    monkeypatch.setattr(pf, "_igraph_nodes", NODES)
    monkeypatch.setattr(pf, "_igraph_name_to_idx", idx)
    monkeypatch.setattr(pf, "_igraph_prob", np.full(len(EDGES), 0.8))
    monkeypatch.setattr(pf, "_puzzle_period_index", (None, {}))
    monkeypatch.setattr(pf, "_load_demo_verified", lambda: {"jeff bezos", "barack obama"})
    monkeypatch.setattr(pf, "_graph_backend_ready", lambda: True)
    monkeypatch.setattr(pf, "_path_process_pool", None)
    monkeypatch.setattr(pf, "_find_path_dispatch", fake_paths)
    monkeypatch.setattr(pf, "_puzzle_political", lambda node: False)
    monkeypatch.setattr(pf, "_find_entry", lambda q: [{"canonical": n} for n in NODES])     # every node matches
    monkeypatch.setattr(pf, "_search_canon_keys", [])
    monkeypatch.setattr(pf, "_MAP_TARGETS", ["Jeff Bezos"])
    monkeypatch.setattr(pf, "_MAP_MIN_DEGREE", 1)
    monkeypatch.setattr(pf, "_map_exclude_nodes", None)
    pf._map_cache.clear()
    pf._demo_hits.clear()
    CALLS.clear()
    yield
    pf._map_cache.clear()
    pf._demo_hits.clear()


def test_page_is_public_and_filled_in(client):
    r = client.get("/demo/map")
    assert r.status_code == 200
    assert "How many steps are you from" in r.text and "Jeff Bezos" in r.text
    assert "__TARGETS__" not in r.text and "__NODES__" not in r.text and "__TURNSTILE" not in r.text
    assert "/api/demo/map/places" in r.text and "/request-access/submit" in r.text and "/request-access/updates" in r.text


def test_place_search_offers_organizations_and_schools_only(client):
    names = [x["name"] for x in client.get("/api/demo/map/places", params={"q": "ac"}).json()]
    assert "Acme Corporation" in names and "Ohio State University" in names and "Amazon" in names
    assert "Pat Q Private" not in names and "Jeff Bezos" not in names and "Barack Obama" not in names  # people
    assert "ACME CORP PAC" not in names and "Smith for Congress" not in names                          # politics
    assert "Acme Corporation (in 2016–2019)" not in names                                              # period nodes
    assert client.get("/api/demo/map/places", params={"q": "a"}).json() == []


def test_map_keeps_private_people_anonymous(client):
    d = client.get("/api/demo/map", params={"place": "Ohio State University"}).json()
    m = d["maps"][0]
    assert d["places"] == ["Ohio State University"] and m["target"] == "Jeff Bezos" and m["steps"] == 3
    assert [s["label"] for s in m["path"]] == ["Ohio State University", "A private individual", "Jeff Bezos"]
    assert "Pat Q Private" not in str(d)


def test_map_takes_the_shorter_of_two_places_and_skips_hubs(client):
    d = client.get("/api/demo/map", params=[("place", "Ohio State University"), ("place", "Acme Corporation")]).json()
    assert d["maps"][0]["steps"] == 3
    assert {c[0] for c in CALLS} == {"Ohio State University", "Acme Corporation"}
    assert all("Barack Obama" in c[2] for c in CALLS)       # the political hubs are excluded from every search


def test_map_refuses_people_and_unknown_places(client):
    for bad in ("Pat Q Private", "Jeff Bezos", "ACME CORP PAC", "Nowhere Inc"):
        r = client.get("/api/demo/map", params={"place": bad})
        assert r.status_code == 400 and r.json()["error"] == "pick_from_list"
    assert client.get("/api/demo/map").status_code == 400
    assert not CALLS


def test_map_results_are_cached(client):
    client.get("/api/demo/map", params={"place": "Ohio State University"})
    client.get("/api/demo/map", params={"place": "Ohio State University"})
    assert len(CALLS) == 1


def test_funnel_events(client):
    assert client.get("/api/demo/map/event", params={"e": "map_shown", "ref": "fb-x"}).json() == {"ok": True}
    assert client.get("/api/demo/map/event", params={"e": "drop_tables"}).status_code == 400


# --- a newly elected official as the target (?to=, 2026-12-20) ------------------------------
@pytest.fixture
def officials(monkeypatch):
    monkeypatch.setattr(pf, "_MAP_OFFICIALS", {"Jeff Bezos": ("Governor-elect of Ohio", "Ohio State University")})


def test_official_page_names_the_official_and_example(client, officials):
    r = client.get("/demo/map", params={"to": "jeff bezos", "ref": "fb-x"})
    assert r.status_code == 200
    assert "How many steps are you from Governor-elect Jeff Bezos?" in r.text
    assert '"to": "Jeff Bezos"' in r.text and '"example": "Ohio State University"' in r.text
    assert "__MAP_TO__" not in r.text


def test_unlisted_to_falls_back_to_the_usual_page(client, officials):
    r = client.get("/demo/map", params={"to": "Barack Obama"})
    assert "const MAP_TO = null" in r.text
    assert client.get("/demo/map").text.count("const MAP_TO = null") == 1


def test_official_map_targets_only_that_official(client, officials, monkeypatch):
    monkeypatch.setattr(pf, "_MAP_TARGETS", ["Barack Obama"])
    d = client.get("/api/demo/map", params={"place": "Ohio State University", "to": "Jeff Bezos"}).json()
    assert [m["target"] for m in d["maps"]] == ["Jeff Bezos"] and d["maps"][0]["steps"] == 3


def test_map_refuses_an_unlisted_target(client, officials):
    r = client.get("/api/demo/map", params={"place": "Ohio State University", "to": "Barack Obama"})
    assert r.status_code == 400 and r.json()["error"] == "unknown_target"


def test_example_event_is_accepted(client):
    assert client.get("/api/demo/map/event", params={"e": "example_shown", "ref": "t"}).json() == {"ok": True}
