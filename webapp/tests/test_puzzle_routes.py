"""Daily puzzle routes (/demo/puzzle, /api/demo/puzzle*), build-your-own-chain
version (2026-12-15): public, the answer only at the end, private people
never named or pickable."""
import igraph as ig
import numpy as np
import pytest

from test_tester_api import client, pf, tester_data_dir  # noqa: F401 -- fixtures are used by name

pytestmark = pytest.mark.timeout(30)

RHF_ERA = "Robin Hood Foundation (in 2016–2019)"
NODES = ["Serena Williams", "Alexis Ohanian", RHF_ERA, "John Overdeck", "Jeff Bezos", "Amazon", "Pat Q Private",
         "Robin Hood Foundation"]
VOCAB = ["FAMILY", "CO_DIRECTOR", "EMPLOYMENT"]
EDGES = [("Serena Williams", "Alexis Ohanian", "FAMILY"), ("Alexis Ohanian", RHF_ERA, "CO_DIRECTOR"),
         (RHF_ERA, "John Overdeck", "CO_DIRECTOR"), ("John Overdeck", "Jeff Bezos", "EMPLOYMENT"),
         ("Amazon", "Jeff Bezos", "EMPLOYMENT"), ("Serena Williams", "Pat Q Private", "FAMILY")]


def _step(node, relation=None):
    return {"node": node, "label": node, "relation": relation, "prob": 0.8, "cats": [relation] if relation else [],
            "deceased": None, "sci": 50}


def fake_paths(a, b, *args, **kw):
    if a == "Amazon":
        return {"paths": [{"length": 1, "path": [_step("Amazon", "EMPLOYMENT"), _step("Jeff Bezos")]}]}
    return {"paths": [{"length": 4, "band": "Weak", "probability": 0.01, "path": [
        _step("Serena Williams", "FAMILY"), _step("Alexis Ohanian", "CO_DIRECTOR"), _step(RHF_ERA, "CO_DIRECTOR"),
        _step("John Overdeck", "EMPLOYMENT"), _step("Jeff Bezos")]}]}


@pytest.fixture(autouse=True)
def env(monkeypatch):
    g = ig.Graph(n=len(NODES))
    idx = {n: i for i, n in enumerate(NODES)}
    g.add_edges([(idx[a], idx[b]) for a, b, _ in EDGES])
    monkeypatch.setattr(pf, "_igraph_graph", g)
    monkeypatch.setattr(pf, "_igraph_nodes", NODES)
    monkeypatch.setattr(pf, "_igraph_name_to_idx", idx)
    monkeypatch.setattr(pf, "_igraph_prob", np.full(len(EDGES), 0.8))
    monkeypatch.setattr(pf, "_igraph_cats_mask", np.array([1 << VOCAB.index(r) for *_, r in EDGES], dtype=np.uint32))
    monkeypatch.setattr(pf, "_igraph_cats_vocab", VOCAB)
    monkeypatch.setattr(pf, "_puzzle_period_index", (None, {}))
    verified = {"serena williams", "alexis ohanian", "john overdeck", "jeff bezos"}
    monkeypatch.setattr(pf, "_load_demo_verified", lambda: verified)
    monkeypatch.setattr(pf, "_load_evidence", lambda: {
        "serena williams|alexis ohanian|FAMILY": [{"source": "Wikidata", "snippet": "spouse", "url": "https://w.example"}]})
    monkeypatch.setattr(pf, "_graph_backend_ready", lambda: True)
    monkeypatch.setattr(pf, "_path_process_pool", None)
    monkeypatch.setattr(pf, "_find_path_dispatch", fake_paths)
    monkeypatch.setattr(pf, "_puzzle_political", lambda node: False)
    monkeypatch.setattr(pf, "_find_entry", lambda q: [{"canonical": n} for n in NODES])     # every node matches
    monkeypatch.setattr(pf._puzzle, "PAIRS", [("Serena Williams", "Jeff Bezos")])
    monkeypatch.setattr(pf._puzzle, "THEMES", [("Test Sunday", [("Serena Williams", "Jeff Bezos")])])
    pf._puzzle_cache.clear()
    pf._demo_hits.clear()
    yield
    pf._puzzle_cache.clear()
    pf._demo_hits.clear()


def test_page_is_public(client):
    r = client.get("/demo/puzzle")
    assert r.status_code == 200 and "Daily connection puzzle" in r.text and "/api/demo/puzzle/step" in r.text
    assert "/api/puzzle/suggest" in r.text and "from=puzzle-link" in r.text     # "know better?" after a missed link


def test_today_shows_ends_and_par_not_the_answer(client):
    d = client.get("/api/demo/puzzle").json()
    assert (d["a"], d["b"], d["par"]) == ("Serena Williams", "Jeff Bezos", 4)
    assert "Alexis Ohanian" not in str(d) and "Overdeck" not in str(d)


def test_search_offers_public_figures_and_orgs_only(client):
    names = [r["label"] for r in client.get("/api/demo/puzzle/search", params={"q": "ro"}).json()]
    assert client.get("/api/demo/puzzle/search", params={"q": "r"}).json() == []
    assert "Robin Hood Foundation" in names and "Amazon" in names and "Alexis Ohanian" in names
    assert "Pat Q Private" not in names and RHF_ERA not in names
    assert names.count("Robin Hood Foundation") == 1


def test_steps_follow_graph_links(client):
    day = client.get("/api/demo/puzzle").json()["day"]

    def step(frm, pick):
        return client.get("/api/demo/puzzle/step", params={"day": day, "from": frm, "pick": pick}).json()
    r = step("Serena Williams", "Alexis Ohanian")
    assert r["ok"] and r["relation"] == "FAMILY" and r["backstory"]["snippet"] == "spouse" and not r["done"]
    r = step("Alexis Ohanian", "Robin Hood Foundation")          # the org stands for its period nodes
    assert r["ok"] and r["years"] == "2016–2019" and r["label"] == "Robin Hood Foundation"
    assert step("Serena Williams", "Jeff Bezos") == {"ok": False, "reason": "no_link"}
    assert step("Serena Williams", "Pat Q Private") == {"ok": False, "reason": "not_pickable"}
    assert step("John Overdeck", "Jeff Bezos")["done"] is True
    assert client.get("/api/demo/puzzle/step", params={"day": day, "from": "Pat Q Private",
                                                       "pick": "Serena Williams"}).status_code == 400
    assert client.get("/api/demo/puzzle/step", params={"day": "2020-01-01", "from": "a", "pick": "b"}).status_code == 410


def test_hints_escalate_and_follow_the_player(client):
    day = client.get("/api/demo/puzzle").json()["day"]

    def hint(frm, level):
        return client.get("/api/demo/puzzle/hint", params={"day": day, "from": frm, "level": level}).json()
    assert hint("Serena Williams", 1) == {"level": 1, "kind": "relation", "relation": "FAMILY"}
    assert hint("Serena Williams", 2)["text"] == "a well-known person"
    assert hint("Serena Williams", 3)["text"] == "Alexis Ohanian"
    assert hint("Alexis Ohanian", 2)["text"] == "a foundation or charity"
    assert hint("Amazon", 3)["text"] == "Jeff Bezos"               # off the known chain: a fresh search


def test_answer_and_done(client):
    day = client.get("/api/demo/puzzle").json()["day"]
    a = client.get("/api/demo/puzzle/answer", params={"day": day}).json()
    assert [s["label"] for s in a["path"]] == ["Serena Williams", "Alexis Ohanian", "Robin Hood Foundation",
                                               "John Overdeck", "Jeff Bezos"]
    assert client.get("/api/demo/puzzle/done", params={"day": day, "solved": 1, "links": 4, "par": 4,
                                                       "points": 100}).json() == {"ok": True}


def test_no_record_explains_the_link_type_and_search_hides_raw_filing_names(client, monkeypatch):
    day = client.get("/api/demo/puzzle").json()["day"]
    r = client.get("/api/demo/puzzle/step", params={"day": day, "from": "John Overdeck", "pick": "Jeff Bezos"}).json()
    assert r["relations"] == ["EMPLOYMENT"] and r["backstory"]["source"] == ""
    assert r["backstory"]["why"] == "Worked for, or at, the same organization."
    monkeypatch.setattr(pf, "_find_entry", lambda q: [{"canonical": "DREAMWORKS ANIMATION LLC"},
                                                      {"canonical": "DreamWorks Animation SKG, Inc."}])
    names = [x["label"] for x in client.get("/api/demo/puzzle/search", params={"q": "dream"}).json()]
    assert names == ["DreamWorks Animation SKG, Inc."]
    monkeypatch.setattr(pf, "_find_entry", lambda q: [{"canonical": "Joe Franco (Dreamwear Inc)"},
                                                      {"canonical": "Steven Spielberg (Dreamworks Skg)"},
                                                      {"canonical": "DreamWorks Animation SKG, Inc."}])
    names = [x["label"] for x in client.get("/api/demo/puzzle/search", params={"q": "dream"}).json()]
    assert names == ["DreamWorks Animation SKG, Inc."]          # employer-tagged people are people
    red = pf._demo_redact_paths([{"path": [{"node": "Joe Franco (Dreamwear Inc)"}, {"node": RHF_ERA}]}], set())
    assert red[0]["path"][0]["label"] == "A private individual" and red[0]["path"][1]["label"] == RHF_ERA
    monkeypatch.setattr(pf, "_find_entry", lambda q: [{"canonical": "DREAMWELL, LTD."}])
    assert [x["label"] for x in client.get("/api/demo/puzzle/search", params={"q": "dreamwell"}).json()] == ["Dreamwell, Ltd."]


def test_choices_offer_the_next_step_and_names_that_dont_link(client):
    day = client.get("/api/demo/puzzle").json()["day"]

    def choices(frm):
        return client.get("/api/demo/puzzle/choices", params={"day": day, "from": frm}).json()
    d = choices("Serena Williams")
    names = {c["name"] for c in d["choices"]}
    # the next step, plus names around it that don't link; never the private person, the end, or
    # anything linked to the end (Overdeck, Amazon: they'd look like the obvious answer)
    assert d["stuck"] is False and names == {"Alexis Ohanian", "Robin Hood Foundation"}
    assert choices("Serena Williams") == d                            # same list on reload
    # going back isn't progress: with the next step already in the chain, there's no right answer here
    pf._puzzle_cache.clear()
    day = client.get("/api/demo/puzzle").json()["day"]
    back = client.get("/api/demo/puzzle/choices", params={"day": day, "from": "Alexis Ohanian",
                                                          "chain": "Robin Hood Foundation|Alexis Ohanian"}).json()
    assert back["stuck"] is True and "Robin Hood Foundation" not in {c["name"] for c in back["choices"]}
    fwd = client.get("/api/demo/puzzle/choices", params={"day": day, "from": "Alexis Ohanian", "chain": "Alexis Ohanian"}).json()
    assert fwd["stuck"] is False and "Robin Hood Foundation" in {c["name"] for c in fwd["choices"]}
    assert "Jeff Bezos" in {c["name"] for c in choices("John Overdeck")["choices"]}   # the end, once it links
    assert choices("Jeff Bezos") == {"choices": [], "stuck": False, "done": True}      # at the end: not "stuck"
    assert client.get("/api/demo/puzzle/choices", params={"day": day, "from": "Pat Q Private"}).status_code == 400


def test_pick_choices_keeps_correct_caps_real_links_and_fills_with_wrong_ones():
    import random
    P = pf._puzzle
    mk = lambda *ns: [{"name": n} for n in ns]
    out = P.pick_choices(random.Random(1), mk("right"), mk("l1", "l2", "l3", "l4"), mk(*"abcdefghijkl"), n=10, max_linked=3)
    names = [o["name"] for o in out]
    assert len(names) == 10 and "right" in names and sum(n.startswith("l") for n in names) == 2
    assert P.score(True, 4, 4, 0, 0, expert=True) == 150 and P.board_name("Mary Ann Smith") == "Mary S."
    assert P.board_name("") == "A player"


def test_leaderboard_takes_signed_in_players_first_checked_game(client):
    day = client.get("/api/demo/puzzle").json()["day"]
    me = {"Cf-Access-Authenticated-User-Email": "pat.player@example.com"}
    assert client.get("/api/puzzle/me").status_code == 401
    assert client.get("/api/puzzle/me", headers=me).json() == {"signed_in": True, "name": "Pat P."}
    chain = ["Alexis Ohanian", "Robin Hood Foundation", "John Overdeck", "Jeff Bezos"]
    body = {"day": day, "chain": chain, "hints": 1, "wrong": 0, "mode": "classic"}
    assert client.post("/api/puzzle/score", json=body).status_code == 401
    assert client.post("/api/puzzle/score", json={**body, "chain": ["Jeff Bezos"]}, headers=me).status_code == 400
    assert client.post("/api/puzzle/score", json=body, headers=me).json() == {"ok": True, "points": 85, "recorded": True}
    again = client.post("/api/puzzle/score", json={**body, "hints": 0}, headers=me).json()
    assert again["recorded"] is False                                   # only the first game of the day counts
    b = client.get("/api/demo/puzzle/leaderboard").json()
    assert {"name": "Pat P.", "points": 85, "links": 4, "par": 4, "mode": "classic"} in b["today"]
    assert any(r["name"] == "Pat P." and r["points"] == 85 for r in b["all_time"])
    assert "pat.player" not in str(b)


def test_suggestions_are_checked_and_only_unsure_ones_wait_for_a_person(client, monkeypatch):
    me = {"Cf-Access-Authenticated-User-Email": "sam.suggester@example.com"}
    outcome = {}
    monkeypatch.setattr(pf._link_check, "check", lambda *a, **kw: dict(outcome))
    monkeypatch.setattr(pf, "_link_check_client", lambda: None)
    alerts = []
    monkeypatch.setattr(pf, "_notify_operator_of_new_submission", lambda *a: alerts.append(a))
    body = {"a": "Serena Williams", "b": "John Overdeck", "kind": "friends or partners", "source_name": "News",
            "source_url": "https://news.example/story", "snippet": "They are old friends."}
    assert client.post("/api/puzzle/suggest", json=body).status_code == 401
    assert client.post("/api/puzzle/suggest", json={**body, "b": "Pat Q Private"}, headers=me).status_code == 400

    day = client.get("/api/demo/puzzle").json()["day"]
    assert client.get("/api/demo/puzzle/step", params={"day": day, "from": "Serena Williams",
                                                       "pick": "John Overdeck"}).json()["reason"] == "no_link"
    outcome.update(status="approved", relation="FRIEND", quote="Serena Williams and John Overdeck are old friends.",
                   reason="They are friends.", detail="{}")
    d = client.post("/api/puzzle/suggest", json={**body, "day": day}, headers=me).json()
    assert d["status"] == "approved" and d["relation_text"] == "friends or romantic partners"
    # the proved pick joins the chain now, with its source as the backstory, and counts for everyone
    assert d["step"]["ok"] and d["step"]["node"] == "John Overdeck" and d["step"]["relation"] == "FRIEND"
    assert d["step"]["backstory"]["url"] == "https://news.example/story" and d["step"]["backstory"]["added_by_player"]
    s = client.get("/api/demo/puzzle/step", params={"day": day, "from": "John Overdeck", "pick": "Serena Williams"}).json()
    assert s["ok"] and s["backstory"]["snippet"] == "Serena Williams and John Overdeck are old friends."
    pf._puzzle_proved = (None, {})                                       # a restart: reloaded from user_links
    assert client.get("/api/demo/puzzle/step", params={"day": day, "from": "Serena Williams",
                                                       "pick": "John Overdeck"}).json()["ok"]
    conn = pf.db.connect(pf._ml_db())
    link = conn.execute("SELECT * FROM user_links WHERE submitter_email = 'sam.suggester@example.com'").fetchone()
    items = conn.execute("SELECT status, reviewed_by FROM service_items WHERE submitter_email = 'sam.suggester@example.com' "
                         "ORDER BY id").fetchall()
    conn.close()
    assert (link["subject"], link["object"], link["predicate"], link["object_type"]) == \
        ("Serena Williams", "John Overdeck", "FRIEND", "PERSON")
    assert [tuple(i) if not hasattr(i, "keys") else (i["status"], i["reviewed_by"]) for i in items] == [("approved", "auto-check")]
    assert alerts == []                                                 # nothing for the admin to do

    outcome.update(status="unsure", relation=None, quote=None, reason="We couldn't read that source automatically.",
                   detail="http_403")
    d = client.post("/api/puzzle/suggest", json={**body, "b": "Jeff Bezos"}, headers=me).json()
    assert d["status"] == "unsure" and len(alerts) == 1                # only unsure ones reach the admin
    conn = pf.db.connect(pf._ml_db())
    row = conn.execute("SELECT status, metadata FROM service_items WHERE submitter_email = 'sam.suggester@example.com' "
                       "ORDER BY id DESC LIMIT 1").fetchone()
    conn.close()
    meta = pf.json.loads(row["metadata"])
    assert row["status"] == "new" and meta["predicate"] == "FRIEND" and meta["auto_check"]["detail"] == "http_403"


def test_a_pair_is_not_repeated_on_the_next_day(client, monkeypatch):
    from datetime import date
    pairs = [("Serena Williams", "Jeff Bezos"), ("Alexis Ohanian", "Jeff Bezos")]
    monkeypatch.setattr(pf._puzzle, "PAIRS", pairs)
    monkeypatch.setattr(pf._puzzle, "pair_order", lambda day, p=None: list(pairs))   # the same order every day
    d1, d2 = date(2031, 3, 4), date(2031, 3, 5)
    assert pf._puzzle_for(d1)["a"] == "Serena Williams"
    assert pf._puzzle_for(d2)["a"] == "Alexis Ohanian"               # yesterday's pair was used
    pf._puzzle_cache.clear()
    assert pf._puzzle_for(d1)["a"] == "Serena Williams"               # a restart rebuilds the recorded pair


def test_restart_mid_game_rebuilds_todays_puzzle(client):
    day = client.get("/api/demo/puzzle").json()["day"]
    pf._puzzle_cache.clear()
    r = client.get("/api/demo/puzzle/step", params={"day": day, "from": "Serena Williams", "pick": "Alexis Ohanian"})
    assert r.status_code == 200 and r.json()["ok"]
