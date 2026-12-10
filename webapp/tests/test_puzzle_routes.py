"""Daily puzzle routes (/demo/puzzle, /api/demo/puzzle*): public, answers
only revealed one guess at a time, private people never named."""
import pytest

from test_tester_api import client, pf, tester_data_dir  # noqa: F401 -- fixtures are used by name

pytestmark = pytest.mark.timeout(30)


def _step(node, relation=None):
    return {"node": node, "label": node, "relation": relation, "prob": 0.8, "cats": [relation] if relation else [],
            "deceased": None, "sci": 50}


FAKE = {"paths": [{"length": 4, "band": "Weak", "probability": 0.01, "path": [
    _step("Taylor Swift", "CREATIVE_COLLAB"), _step("Jane Q Producer", "EMPLOYMENT"),
    _step("Berkshire Hathaway Inc", "CO_DIRECTOR"), _step("Ajit Jain", "CO_EXECUTIVE"), _step("Warren Buffett")]}]}


@pytest.fixture(autouse=True)
def env(monkeypatch):
    verified = {"taylor swift", "warren buffett", "ajit jain"}
    monkeypatch.setattr(pf, "_load_demo_verified", lambda: verified)
    monkeypatch.setattr(pf, "_graph_backend_ready", lambda: True)
    monkeypatch.setattr(pf, "_path_process_pool", None)
    monkeypatch.setattr(pf, "_find_path_dispatch", lambda *a, **k: FAKE)
    monkeypatch.setattr(pf, "_puzzle_decoys", lambda prev, ans, ex: [f"{ans} decoy {i}" for i in range(5)])
    monkeypatch.setattr(pf._puzzle, "PAIRS", [("Taylor Swift", "Warren Buffett")])
    pf._puzzle_cache.clear()
    pf._demo_hits.clear()
    yield
    pf._puzzle_cache.clear()
    pf._demo_hits.clear()


def test_page_is_public(client):
    r = client.get("/demo/puzzle")
    assert r.status_code == 200 and "Daily connection puzzle" in r.text


def test_today_hides_answers_and_private_people(client):
    d = client.get("/api/demo/puzzle").json()
    assert (d["a"], d["b"], d["steps"]) == ("Taylor Swift", "Warren Buffett", 4)
    assert d["hops"][0] == {"kind": "private", "options": None, "answer": "A private individual"}
    assert "Jane Q Producer" not in str(d)
    assert d["hops"][1]["answer"] is None and "Berkshire Hathaway Inc" in d["hops"][1]["options"]


def test_guess_reveals_one_step(client):
    d = client.get("/api/demo/puzzle").json()
    r = client.get("/api/demo/puzzle/guess", params={"day": d["day"], "hop": 1, "choice": "Berkshire Hathaway Inc"}).json()
    assert r["correct"] and r["answer"] == "Berkshire Hathaway Inc"
    r = client.get("/api/demo/puzzle/guess", params={"day": d["day"], "hop": 2, "choice": "nope"}).json()
    assert not r["correct"] and r["answer"] == "Ajit Jain"
    assert client.get("/api/demo/puzzle/guess", params={"day": "2020-01-01", "hop": 1}).status_code == 410
    assert client.get("/api/demo/puzzle/guess", params={"day": d["day"], "hop": 9}).status_code == 400
    assert client.get("/api/demo/puzzle/done", params={"day": d["day"], "score": 2, "of": 2}).json() == {"ok": True}
