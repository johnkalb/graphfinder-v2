"""Open hooconnex (2026-12-30, Builders program step 0): guests search and find
paths without an account. Public figures and organizations by name, other
people anonymous, a bot check before paths, rate limits, and every other
route members-only (default-deny). sixdegrees.net is unchanged."""
import time

import pytest

from test_tester_api import client, pf, tester_data_dir  # noqa: F401 -- fixtures are used by name

pytestmark = pytest.mark.timeout(30)
HOO = {"host": "hooconnex.com"}
USER = {"Cf-Access-Authenticated-User-Email": "beta.user@example.com"}
VERIFIED = {"meryl streep", "chuck schumer"}


def _step(node, relation=None):
    return {"node": node, "label": node, "relation": relation, "prob": 0.8, "cats": [relation] if relation else [],
            "deceased": None, "sci": 50, "org": False, "team_members": ["x"]}


FAKE_RESULT = {"paths": [{"length": 3, "band": "Plausible", "probability": 0.2, "prob_label": "1 in 5",
                          "guided_probability": 0.4, "path": [
    _step("Meryl Streep", "DONATION"),
    _step("Jane Q Donor", "DONATION"),            # private person
    _step("Democratic Senatorial Campaign Committee", "PUBLIC_OFFICE"),
    _step("Chuck Schumer"),
]}], "src_found": True, "tgt_found": True, "narrative": "Jane Q Donor gave to ...", "secret_extra": 1}


@pytest.fixture(autouse=True)
def guest_env(monkeypatch):
    monkeypatch.setattr(pf, "_load_demo_verified", lambda: VERIFIED)
    monkeypatch.setattr(pf, "_graph_backend_ready", lambda: True)
    monkeypatch.setattr(pf, "_path_process_pool", None)
    monkeypatch.setattr(pf, "_find_path_dispatch", lambda *a, **k: FAKE_RESULT)
    monkeypatch.setattr(pf, "_get_cached_narrative", lambda p: None)
    monkeypatch.setattr(pf, "_find_entry", lambda q: [
        {"canonical": "Meryl Streep", "degree": 300, "aliases": []},
        {"canonical": "Meryl Smith", "degree": 4, "aliases": []},
        {"canonical": "Merrill Lynch", "degree": 900, "aliases": []},
        {"canonical": "Mary Ann Smith Jones", "degree": 2, "aliases": []}])
    monkeypatch.delenv("TURNSTILE_SECRET_KEY", raising=False)
    pf._demo_hits.clear()
    pf._demo_global_hits.clear()
    yield
    pf._demo_hits.clear()
    pf._demo_global_hits.clear()


# --- the gate -------------------------------------------------------------------

def test_guest_gets_the_main_page_with_a_guest_bar(client):
    r = client.get("/", headers=HOO)
    assert r.status_code == 200
    assert 'id="guest-bar"' in r.text and "window.HC_GUEST = true" in r.text
    assert '<a href="/signin">Sign in</a>' in r.text


def test_signed_in_user_gets_the_normal_page(client):
    r = client.get("/", headers={**HOO, **USER})
    assert 'id="guest-bar"' not in r.text and "HC_GUEST" not in r.text.split("<body>")[0]


def test_guest_signin_link_on_home_redirects(client):
    r = client.get("/", params={"signin": "1"}, headers=HOO, follow_redirects=False)
    assert r.status_code == 302 and r.headers["location"] == "/signin"


@pytest.mark.parametrize("path", ["/api/my/links", "/api/my/reach", "/api/ws", "/api/lookup/status",
                                  "/api/narrative", "/api/path/fallback", "/api/suggest-link", "/debug",
                                  "/meminfo", "/api/admin/timings", "/api/puzzle/me", "/api/contacts/quota"])
def test_members_only_routes_refuse_guests(client, path):
    r = client.get(path, headers=HOO, follow_redirects=False)
    assert r.status_code == 401 and r.json() == {"error": "sign_in_required"}


def test_guest_browser_is_sent_to_signin(client):
    r = client.get("/admin", headers={**HOO, "accept": "text/html"}, follow_redirects=False)
    assert r.status_code == 302 and r.headers["location"] == "/signin?next=/admin"


def test_members_pass_the_gate(client):
    assert client.get("/api/my/links", headers={**HOO, **USER}).status_code != 401


def test_sixdegrees_has_no_gate(client):
    # Cloudflare Access covers all of sixdegrees.net; the app gate is hooconnex-only
    assert client.get("/api/lookup/status").json() != {"error": "sign_in_required"}
    r = client.get("/api/search", params={"q": "mer"})
    assert [e["canonical"] for e in r.json()] == ["Meryl Streep", "Meryl Smith", "Merrill Lynch",
                                                   "Mary Ann Smith Jones"]


def test_public_pages_stay_open(client):
    for path in ("/welcome", "/demo", "/request-access", "/terms", "/faq", "/api/methodology"):
        assert client.get(path, headers=HOO, follow_redirects=False).status_code != 401, path


# --- guest search, paths, cards ---------------------------------------------------

def test_guest_search_lists_public_figures_and_orgs_only(client):
    # "Merrill Lynch" reads like a person's name: hidden until the org list says otherwise
    r = client.get("/api/search", params={"q": "mer"}, headers=HOO)
    assert [e["canonical"] for e in r.json()] == ["Meryl Streep"]


def test_guest_search_uses_the_org_list(client, monkeypatch):
    monkeypatch.setattr(pf, "_load_guest_orgs", lambda: {"merrill lynch"})
    r = client.get("/api/search", params={"q": "mer"}, headers=HOO)
    assert [e["canonical"] for e in r.json()] == ["Meryl Streep", "Merrill Lynch"]


def test_guest_path_redacts_private_people(client):
    r = client.get("/api/path", params={"src_name": "Meryl Streep", "tgt_name": "Chuck Schumer"}, headers=HOO)
    assert r.status_code == 200
    d = r.json()
    steps = d["paths"][0]["path"]
    assert [s["label"] for s in steps] == ["Meryl Streep", "A private individual",
                                           "Democratic Senatorial Campaign Committee", "Chuck Schumer"]
    assert steps[1]["private"] is True and steps[1]["node"] == "" and steps[1]["sci"] is None
    assert "Jane Q Donor" not in r.text
    assert "narrative" not in d and "secret_extra" not in d and "team_members" not in r.text
    assert d["paths"][0]["probability"] == 0.2 and d["paths"][0]["guided_probability"] == 0.4


def test_member_path_is_not_redacted(client):
    r = client.get("/api/path", params={"src_name": "Meryl Streep", "tgt_name": "Chuck Schumer"},
                   headers={**HOO, **USER})
    assert "Jane Q Donor" in r.text


def test_guest_path_needs_public_end_points(client):
    r = client.get("/api/path", params={"src_name": "Meryl Streep", "tgt_name": "Jane Q Donor"}, headers=HOO)
    assert "public figures and organizations" in r.json()["error"]
    assert "paths" not in r.json()


def test_guest_path_rate_limited(client, monkeypatch):
    monkeypatch.setitem(pf._DEMO_LIMITS, "guest_path", (1, 3600))
    p = {"src_name": "Meryl Streep", "tgt_name": "Chuck Schumer"}
    h = {**HOO, "CF-Connecting-IP": "203.0.113.20"}
    assert client.get("/api/path", params=p, headers=h).status_code == 200
    assert client.get("/api/path", params=p, headers=h).status_code == 429


def test_guest_entity_card_hides_private_connections(client, monkeypatch):
    monkeypatch.setattr(pf, "_entity_info", lambda name, limit=12: {
        "found": True, "name": "Meryl Streep", "node": "Meryl Streep", "aliases": ["Jane Q Donor"],
        "connections": [{"name": "Jane Q Donor", "label": "Jane Q Donor"},
                        {"name": "Chuck Schumer", "label": "Chuck Schumer"}], "total_connections": 2})
    d = client.get("/api/entity", params={"name": "Meryl Streep"}, headers=HOO).json()
    assert [c["name"] for c in d["connections"]] == ["Chuck Schumer"] and d["aliases"] == []
    assert client.get("/api/entity", params={"name": "Jane Q Donor"}, headers=HOO).json() == {"found": False}


def test_guest_evidence_only_between_public_names(client):
    r = client.get("/api/evidence", params={"src": "Meryl Streep", "tgt": "Jane Q Donor", "rel": "DONATION"},
                   headers=HOO)
    assert r.json() == {"evidence": []}


# --- bot check -----------------------------------------------------------------

def test_guest_path_needs_the_human_cookie_when_turnstile_is_on(client, monkeypatch):
    monkeypatch.setenv("TURNSTILE_SECRET_KEY", "test-secret")
    p = {"src_name": "Meryl Streep", "tgt_name": "Chuck Schumer"}
    h = {**HOO, "CF-Connecting-IP": "203.0.113.30"}
    client.cookies.clear()
    r = client.get("/api/path", params=p, headers=h)
    assert r.status_code == 403 and r.json() == {"error": "human_check"}

    monkeypatch.setattr(pf, "_turnstile_ok", lambda token, ip: token == "good")
    assert client.post("/api/human", json={"token": "bad"}, headers=h).status_code == 403
    key = pf._human_key()
    exp = int(time.time()) + 600
    client.cookies.set(pf._HUMAN_COOKIE, f"{exp}.{pf._human_sig(key, exp, '203.0.113.30')}")
    assert client.get("/api/path", params=p, headers=h).status_code == 200
    # the cookie is tied to the IP it was issued to
    assert client.get("/api/path", params=p, headers={**HOO, "CF-Connecting-IP": "198.51.100.1"}).status_code == 403
    client.cookies.clear()


def test_human_endpoint_sets_cookie(client, monkeypatch):
    monkeypatch.setenv("TURNSTILE_SECRET_KEY", "test-secret")
    monkeypatch.setattr(pf, "_turnstile_ok", lambda token, ip: token == "good")
    r = client.post("/api/human", json={"token": "good"}, headers={**HOO, "CF-Connecting-IP": "203.0.113.31"})
    assert r.status_code == 200 and pf._HUMAN_COOKIE in r.headers.get("set-cookie", "")
    client.cookies.clear()


def test_expired_human_cookie_refused(client, monkeypatch):
    monkeypatch.setenv("TURNSTILE_SECRET_KEY", "test-secret")
    key = pf._human_key()
    exp = int(time.time()) - 1
    client.cookies.set(pf._HUMAN_COOKIE, f"{exp}.{pf._human_sig(key, exp, '203.0.113.32')}")
    r = client.get("/api/path", params={"src_name": "Meryl Streep", "tgt_name": "Chuck Schumer"},
                   headers={**HOO, "CF-Connecting-IP": "203.0.113.32"})
    assert r.status_code == 403
    client.cookies.clear()


# --- sign-in ---------------------------------------------------------------------

@pytest.mark.parametrize("nxt,dest", [("/admin", "/admin"), ("//evil.example", "/"), ("/\\evil", "/"),
                                      ("https://evil.example", "/"), ("/", "/")])
def test_signin_redirects_only_to_local_paths(client, nxt, dest):
    r = client.get("/signin", params={"next": nxt}, headers={**HOO, **USER}, follow_redirects=False)
    assert r.status_code == 302 and r.headers["location"] == dest


def test_signin_without_session_explains(client):
    r = client.get("/signin", headers=HOO, follow_redirects=False)
    assert r.status_code == 200 and "/request-access" in r.text


def test_access_cookie_counts_as_signed_in(client, monkeypatch):
    monkeypatch.setattr(pf, "_verify_cf_access_jwt_email", lambda tok: "cookie.user@example.com" if tok == "a.b.c" else None)
    monkeypatch.delenv("CF_ACCESS_TRUST_EMAIL_HEADER", raising=False)
    client.cookies.set("CF_Authorization", "a.b.c")
    assert client.get("/api/my/links", headers=HOO).status_code != 401
    client.cookies.set("CF_Authorization", "x.y.z")
    assert client.get("/api/my/links", headers=HOO).status_code == 401
    client.cookies.clear()
