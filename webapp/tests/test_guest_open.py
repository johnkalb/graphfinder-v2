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
                                  "/meminfo", "/api/admin/timings", "/api/puzzle/me", "/api/builder/links",
                                  "/api/my/worlds"])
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


def test_guest_path_needs_one_public_end_point(client):
    # since 2026-12-31 one end may be private (a matched contact); never both
    r = client.get("/api/path", params={"src_name": "Jane Q Donor", "tgt_name": "John Q Public"}, headers=HOO)
    assert "public figure or organization" in r.json()["error"]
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


# --- builders page, anonymous contacts, builder accounts (2026-12-31) -------------

import re as _re

BUILDER_ENV = {"BUILDER_SESSION_SECRET": "test-builder-secret", "TWILIO_ACCOUNT_SID": "ACtest",
               "TWILIO_AUTH_TOKEN": "tok", "TWILIO_VERIFY_SID": "VAtest"}


@pytest.fixture
def builders_on(monkeypatch):
    for k, v in BUILDER_ENV.items():
        monkeypatch.setenv(k, v)
    sent, texts = [], {}
    monkeypatch.setattr(pf, "send_email", lambda to, subject, html_body, text: sent.append((to, text)) or {"success": True})

    def fake_twilio(action, phone, code=None):
        if action == "send":
            texts[phone] = "424242"
            return True, "201"
        return texts.get(phone) == code, "200"
    monkeypatch.setattr(pf, "_twilio_verify", fake_twilio)
    monkeypatch.setattr(pf, "_notify_telegram", lambda text: None)
    pf._builder_ok_cache.clear()
    pf._builder_sms_hits.clear()
    client_cookies = []
    yield sent
    pf._builder_ok_cache.clear()


def _cookie_value(resp, name):
    m = _re.search(name + r"=([^;]+)", resp.headers.get("set-cookie", ""))
    return m.group(1) if m else None


def _sign_up(client, sent, email="new.builder@example.com", ip="203.0.113.60", phone="(212) 555-0142"):
    h = {**HOO, "CF-Connecting-IP": ip}
    r = client.post("/builders/start", json={"name": "Pat Builder", "email": email, "agree": True}, headers=h)
    assert r.status_code == 200, r.text
    code = _re.search(r"\b(\d{6})\b", sent[-1][1]).group(1)
    r = client.post("/builders/verify-email", json={"email": email, "code": code}, headers=h)
    assert r.status_code == 200 and r.json()["phone_verified"] is False
    client.cookies.set(pf._BUILDER_COOKIE, _cookie_value(r, pf._BUILDER_COOKIE))
    assert client.post("/builders/phone/start", json={"phone": phone}, headers=h).status_code == 200
    r = client.post("/builders/phone/check", json={"phone": phone, "code": "424242"}, headers=h)
    assert r.status_code == 200, r.text
    return h


def test_builders_page_is_open(client):
    r = client.get("/builders", headers=HOO)
    assert r.status_code == 200 and "Not finding the path you want?" in r.text and "/?contacts=1" in r.text


def test_builder_signup_off_without_settings(client):
    assert client.get("/builders/me", headers=HOO).json()["enabled"] is False
    r = client.post("/builders/start", json={"name": "Pat Builder", "email": "a.b@example.com", "agree": True}, headers=HOO)
    assert r.status_code == 503 and r.json()["waitlist"] is True


def test_builder_waitlist_stores(client, monkeypatch):
    monkeypatch.setattr(pf, "_notify_telegram", lambda text: None)
    r = client.post("/builders/waitlist", json={"email": "wait.list@example.com", "source": "post-movers"}, headers=HOO)
    assert r.status_code == 200 and r.json()["success"]
    assert pf._updates_signup_count("builder_waitlist") >= 1


def test_builder_full_signup_then_adds_links(client, builders_on):
    h = _sign_up(client, builders_on)
    assert client.get("/builders/me", headers=h).json()["stage"] == "done"
    r = client.get("/api/builder/links", headers=h)
    assert r.status_code == 200 and r.json()["agreement_accepted"] is True
    # still not a member: the member routes stay closed, and paths are redacted
    assert client.get("/api/my/worlds", headers=h).status_code == 401
    assert client.get("/api/lookup/status", headers=h).status_code == 401
    r = client.get("/api/path", params={"src_name": "Meryl Streep", "tgt_name": "Chuck Schumer"}, headers=h)
    assert "Jane Q Donor" not in r.text
    page = client.get("/", headers=h).text
    assert "window.HC_BUILDER = true" in page and "Pat Builder" in page
    assert pf._display_name_for_email("new.builder@example.com") == "Pat Builder"
    client.cookies.clear()


def test_builder_needs_phone_before_adding(client, builders_on):
    h = {**HOO, "CF-Connecting-IP": "203.0.113.61"}
    client.post("/builders/start", json={"name": "Half Done", "email": "half.done@example.com", "agree": True}, headers=h)
    code = _re.search(r"\b(\d{6})\b", builders_on[-1][1]).group(1)
    r = client.post("/builders/verify-email", json={"email": "half.done@example.com", "code": code}, headers=h)
    client.cookies.set(pf._BUILDER_COOKIE, _cookie_value(r, pf._BUILDER_COOKIE))
    assert client.get("/builders/me", headers=h).json()["stage"] == "phone"
    assert client.get("/api/builder/links", headers=h).status_code == 401
    client.cookies.clear()


def test_builder_wrong_email_code_and_lockout(client, builders_on):
    h = {**HOO, "CF-Connecting-IP": "203.0.113.62"}
    client.post("/builders/start", json={"name": "Lock Out", "email": "lock.out@example.com", "agree": True}, headers=h)
    for _ in range(5):
        assert client.post("/builders/verify-email", json={"email": "lock.out@example.com", "code": "000000"},
                           headers=h).status_code == 400
    code = _re.search(r"\b(\d{6})\b", builders_on[-1][1]).group(1)
    r = client.post("/builders/verify-email", json={"email": "lock.out@example.com", "code": code}, headers=h)
    assert r.status_code == 400 and "expired" in r.json()["error"]


def test_builder_signup_requires_agreement_and_full_name(client, builders_on):
    h = {**HOO, "CF-Connecting-IP": "203.0.113.63"}
    assert client.post("/builders/start", json={"name": "Pat Builder", "email": "x.y@example.com"}, headers=h).status_code == 400
    assert client.post("/builders/start", json={"name": "Pat", "email": "x.y@example.com", "agree": True}, headers=h).status_code == 400


def test_one_phone_per_builder(client, builders_on):
    _sign_up(client, builders_on, email="first.one@example.com", ip="203.0.113.64", phone="(312) 555-0177")
    client.cookies.clear()
    h = {**HOO, "CF-Connecting-IP": "203.0.113.65"}
    client.post("/builders/start", json={"name": "Second One", "email": "second.one@example.com", "agree": True}, headers=h)
    code = _re.search(r"\b(\d{6})\b", builders_on[-1][1]).group(1)
    r = client.post("/builders/verify-email", json={"email": "second.one@example.com", "code": code}, headers=h)
    client.cookies.set(pf._BUILDER_COOKIE, _cookie_value(r, pf._BUILDER_COOKIE))
    r = client.post("/builders/phone/start", json={"phone": "312-555-0177"}, headers=h)
    assert r.status_code == 409
    client.cookies.clear()


@pytest.mark.parametrize("raw,ok", [("(212) 555-0142", "+12125550142"), ("+1 212 555 0142", "+12125550142"),
                                    ("112 555 0142", None), ("+44 20 7946 0958", None), ("555-0142", None)])
def test_us_canada_phones_only(raw, ok):
    assert pf._normalize_us_phone(raw) == ok


def test_forged_builder_cookie_refused(client, builders_on):
    client.cookies.set(pf._BUILDER_COOKIE, "bmV3LmJ1aWxkZXJAZXhhbXBsZS5jb20.9999999999.deadbeef")
    assert client.get("/api/builder/links", headers=HOO).status_code == 401
    client.cookies.clear()


def test_guest_path_from_a_private_contact(client):
    r = client.get("/api/path", params={"src_name": "Jane Q Donor", "tgt_name": "Chuck Schumer"}, headers=HOO)
    d = r.json()
    assert "paths" in d and "Jane Q Donor" not in r.text


def test_guest_path_both_private_refused(client):
    r = client.get("/api/path", params={"src_name": "Jane Q Donor", "tgt_name": "John Q Public"}, headers=HOO)
    assert r.json().get("build_cta") is True and "paths" not in r.json()


def test_guest_private_path_has_its_own_limit(client, monkeypatch):
    monkeypatch.setitem(pf._DEMO_LIMITS, "guest_private_path", (1, 3600))
    h = {**HOO, "CF-Connecting-IP": "203.0.113.70"}
    p = {"src_name": "Jane Q Donor", "tgt_name": "Chuck Schumer"}
    assert client.get("/api/path", params=p, headers=h).status_code == 200
    assert client.get("/api/path", params=p, headers=h).status_code == 429
    # public-to-public still works
    assert client.get("/api/path", params={"src_name": "Meryl Streep", "tgt_name": "Chuck Schumer"},
                      headers=h).status_code == 200


def test_guest_contact_quota_and_bot_check(client, monkeypatch):
    h = {**HOO, "CF-Connecting-IP": "203.0.113.80"}
    q = client.get("/api/contacts/quota", headers=h).json()
    assert q["guest"] is True and q["daily_contacts"] == pf.GUEST_PSI_DAILY_CONTACTS and q["bulk_contacts"] == 0
    monkeypatch.setenv("TURNSTILE_SECRET_KEY", "test-secret")
    client.cookies.clear()
    r = client.post("/api/contacts/oprf-eval", json={"key_version": 1, "points": []}, headers=h)
    assert r.status_code in (403, 409)       # bot check first (409 only if the key version differs)
    assert client.get("/api/human/status", headers=h).json() == {"ok": False}


def test_guest_contact_budget(monkeypatch):
    pf._guest_psi_used.clear()
    budget = pf._guest_psi_budget()
    assert pf._guest_psi_take("198.51.100.9", budget)
    assert not pf._guest_psi_take("198.51.100.9", 1)
    assert pf._guest_psi_take("198.51.100.10", 1)
    pf._guest_psi_used.clear()


def test_guest_page_has_build_links(client):
    r = client.get("/", headers=HOO)
    assert 'href="/builders"' in r.text and "psi-guest-intro" in r.text


def test_failed_text_does_not_use_up_the_limit(client, builders_on, monkeypatch):
    """2027-01-01: Twilio refused the first text (403) and the retry got 'too many texts'."""
    client.cookies.clear()
    h = {**HOO, "CF-Connecting-IP": "203.0.113.70"}
    client.post("/builders/start", json={"name": "Retry Person", "email": "retry.person@example.com", "agree": True}, headers=h)
    code = _re.search(r"\b(\d{6})\b", builders_on[-1][1]).group(1)
    r = client.post("/builders/verify-email", json={"email": "retry.person@example.com", "code": code}, headers=h)
    client.cookies.set(pf._BUILDER_COOKIE, _cookie_value(r, pf._BUILDER_COOKIE))
    good = pf._twilio_verify
    monkeypatch.setattr(pf, "_twilio_verify", lambda action, phone, code=None: (False, "403 code=60410 x"))
    assert client.post("/builders/phone/start", json={"phone": "(646) 555-0188"}, headers=h).status_code == 502
    monkeypatch.setattr(pf, "_twilio_verify", good)
    assert client.post("/builders/phone/start", json={"phone": "(646) 555-0188"}, headers=h).status_code == 200
    client.cookies.clear()
