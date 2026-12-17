"""Public access requests (/request-access) + Cloudflare allow-list approval,
and the auth hardening that shipped with them (2026-09-25).

Reuses test_tester_api.py's session client/data-dir and JWT helpers.
"""
import json
import sqlite3
from unittest.mock import MagicMock, patch

import pytest

from test_tester_api import (  # noqa: F401 -- fixtures are used by name
    ADMIN_HEADERS, _make_test_cf_access_jwt, cf_access_keypair, client, pf, tester_data_dir,
)

pytestmark = pytest.mark.timeout(30)


def _access_rows(tester_data_dir, email):
    conn = sqlite3.connect(str(tester_data_dir / "test_department.db"))
    conn.row_factory = sqlite3.Row
    rows = conn.execute("SELECT * FROM service_items WHERE item_type = 'access_request' AND submitter_email = ?",
                        (email,)).fetchall()
    conn.close()
    return rows


@pytest.fixture(autouse=True)
def fresh_rate_limit():
    pf._access_request_hits.clear()
    yield
    pf._access_request_hits.clear()


def _submit_and_get_id(client, tester_data_dir, email):
    with patch("pathfinder._notify_operator_of_new_submission"):
        client.post("/request-access/submit", json={"email": email})
    return _access_rows(tester_data_dir, email)[0]["id"]


# --- the public page and submit endpoint -----------------------------------

def test_request_access_page_is_served(client):
    r = client.get("/request-access")
    assert r.status_code == 200
    assert "Request access" in r.text
    assert "__TURNSTILE" not in r.text  # placeholders always substituted


def test_request_access_page_includes_turnstile_when_configured(client, monkeypatch):
    monkeypatch.setenv("TURNSTILE_SITE_KEY", "site-key-123")
    r = client.get("/request-access")
    assert 'data-sitekey="site-key-123"' in r.text
    assert "challenges.cloudflare.com/turnstile" in r.text


def test_submit_stores_request(client, tester_data_dir):
    with patch("pathfinder._notify_operator_of_new_submission") as notify:
        r = client.post("/request-access/submit",
                        json={"email": "Fedi.User@Example.org", "handle": "fedi@mastodon.social",
                              "note": "saw the crawlie"})
    assert r.status_code == 200 and r.json()["success"] is True
    rows = _access_rows(tester_data_dir, "fedi.user@example.org")
    assert len(rows) == 1 and rows[0]["status"] == "new"
    assert json.loads(rows[0]["metadata"])["handle"] == "@fedi@mastodon.social"
    notify.assert_called_once()


def test_duplicate_request_not_stored_twice(client, tester_data_dir):
    with patch("pathfinder._notify_operator_of_new_submission"):
        for _ in range(2):
            assert client.post("/request-access/submit", json={"email": "twice@example.org"}).status_code == 200
    assert len(_access_rows(tester_data_dir, "twice@example.org")) == 1


def test_sixdegrees_request_does_not_block_hooconnex_request(client, tester_data_dir):
    with patch("pathfinder._notify_operator_of_new_submission"):
        client.post("/request-access/submit", json={"email": "both@example.org"})
        for _ in range(2):
            client.post("/request-access/submit", json={"email": "both@example.org"}, headers={"host": "hooconnex.com"})
    sites = sorted(json.loads(r["metadata"])["site"] for r in _access_rows(tester_data_dir, "both@example.org"))
    assert sites == ["hooconnex.com", "sixdegrees.net"]


def test_honeypot_stores_nothing(client, tester_data_dir):
    r = client.post("/request-access/submit", json={"email": "bot@example.org", "website": "http://spam"})
    assert r.status_code == 200 and r.json()["success"] is True
    assert _access_rows(tester_data_dir, "bot@example.org") == []


def test_rejects_bad_email_and_handle(client):
    assert client.post("/request-access/submit", json={"email": "not-an-email"}).status_code == 400
    assert client.post("/request-access/submit",
                       json={"email": "ok@example.org", "handle": "no-server"}).status_code == 400


def test_rate_limited_per_ip(client):
    limit = pf._ACCESS_REQUEST_LIMIT_PER_HOUR
    with patch("pathfinder._notify_operator_of_new_submission"):
        codes = [client.post("/request-access/submit", json={"email": f"rl{i}@example.org"}).status_code
                 for i in range(limit + 1)]
    assert codes[:-1] == [200] * limit and codes[-1] == 429


def test_failed_turnstile_does_not_use_up_rate_limit(client, tester_data_dir, monkeypatch):
    monkeypatch.setenv("TURNSTILE_SECRET_KEY", "test-secret")
    limit = pf._ACCESS_REQUEST_LIMIT_PER_HOUR
    with patch("pathfinder._turnstile_ok", return_value=False):
        assert all(client.post("/request-access/submit", json={"email": "locked@example.org"}).status_code == 400
                   for _ in range(limit + 2))
    with patch("pathfinder._turnstile_ok", return_value=True), \
            patch("pathfinder._notify_operator_of_new_submission"):
        assert client.post("/request-access/submit", json={"email": "locked@example.org"}).status_code == 200
    assert len(_access_rows(tester_data_dir, "locked@example.org")) == 1


def test_rate_limited_retries_do_not_extend_the_window(client):
    limit = pf._ACCESS_REQUEST_LIMIT_PER_HOUR
    with patch("pathfinder._notify_operator_of_new_submission"):
        for i in range(limit):
            client.post("/request-access/submit", json={"email": f"ext{i}@example.org"})
        for _ in range(3):
            assert client.post("/request-access/submit", json={"email": "ext-more@example.org"}).status_code == 429
    assert sum(len(v) for v in pf._access_request_hits.values()) == limit


def test_turnstile_required_when_configured(client, monkeypatch):
    monkeypatch.setenv("TURNSTILE_SECRET_KEY", "test-secret")
    assert client.post("/request-access/submit", json={"email": "noturnstile@example.org"}).status_code == 400


# --- admin queue + approval --------------------------------------------------

def test_service_queue_requires_admin(client):
    assert client.get("/api/service/queue").status_code == 403
    assert client.get("/api/service/queue",
                      headers={"Cf-Access-Authenticated-User-Email": "alice@example.com"}).status_code == 403


def test_approving_adds_email_to_cloudflare(client, tester_data_dir):
    item_id = _submit_and_get_id(client, tester_data_dir, "approve-me@example.org")
    with patch("pathfinder._cf_access_allow_email", return_value=(True, "added to the allow-list")) as cf, \
            patch("pathfinder.send_email", return_value={"success": True}) as mail:
        r = client.post(f"/api/service/items/{item_id}/review", json={"status": "approved"}, headers=ADMIN_HEADERS)
    assert r.status_code == 200
    cf.assert_called_once_with("approve-me@example.org")
    row = _access_rows(tester_data_dir, "approve-me@example.org")[0]
    assert row["status"] == "approved" and "allow-list" in row["resolution_note"]
    # the requester is told, with the link to the site they asked for
    to, subject, html_body, text_body = mail.call_args.args
    assert to == "approve-me@example.org" and "sixdegrees.net" in subject
    assert "https://sixdegrees.net/" in html_body and "hooconnex" not in html_body + text_body
    assert "approval email sent" in r.json()["message"]


def _submit_hooconnex(client, tester_data_dir, email):
    with patch("pathfinder._notify_operator_of_new_submission"):
        client.post("/request-access/submit", json={"email": email}, headers={"host": "hooconnex.com"})
    return _access_rows(tester_data_dir, email)[0]["id"]


def test_hooconnex_approval_uses_its_own_policy(client, tester_data_dir, monkeypatch):
    monkeypatch.setattr(pf, "_CF_ACCESS_POLICY_ID_HOOCONNEX", "hoo-policy")
    item_id = _submit_hooconnex(client, tester_data_dir, "hoo-user@example.org")
    with patch("pathfinder._cf_access_allow_email", return_value=(True, "added to the allow-list")) as cf, \
            patch("pathfinder.send_email", return_value={"success": True}) as mail:
        r = client.post(f"/api/service/items/{item_id}/review", json={"status": "approved"}, headers=ADMIN_HEADERS)
    assert r.status_code == 200
    cf.assert_called_once_with("hoo-user@example.org", "hoo-policy")
    _, subject, html_body, text_body = mail.call_args.args
    assert "hooconnex.com" in subject and "https://hooconnex.com/" in html_body
    assert "sixdegrees" not in html_body + text_body


def test_hooconnex_approval_refused_without_its_policy(client, tester_data_dir, monkeypatch):
    # never fall back to the shared policy: that would open sixdegrees.net too
    monkeypatch.setattr(pf, "_CF_ACCESS_POLICY_ID_HOOCONNEX", "")
    item_id = _submit_hooconnex(client, tester_data_dir, "hoo-nopolicy@example.org")
    with patch("pathfinder._cf_access_allow_email") as cf, patch("pathfinder.send_email") as mail:
        r = client.post(f"/api/service/items/{item_id}/review", json={"status": "approved"}, headers=ADMIN_HEADERS)
    assert r.status_code == 424 and "CF_ACCESS_POLICY_ID_HOOCONNEX" in r.json()["error"]
    cf.assert_not_called()
    mail.assert_not_called()
    assert _access_rows(tester_data_dir, "hoo-nopolicy@example.org")[0]["status"] == "new"


def test_approval_stands_when_email_fails(client, tester_data_dir):
    item_id = _submit_and_get_id(client, tester_data_dir, "no-mail@example.org")
    with patch("pathfinder._cf_access_allow_email", return_value=(True, "added to the allow-list")), \
            patch("pathfinder.send_email", return_value={"success": False, "error": "smtp down"}):
        r = client.post(f"/api/service/items/{item_id}/review", json={"status": "approved"}, headers=ADMIN_HEADERS)
    assert r.status_code == 200 and "NOT sent: smtp down" in r.json()["message"]
    assert _access_rows(tester_data_dir, "no-mail@example.org")[0]["status"] == "approved"


def test_stays_pending_when_cloudflare_fails(client, tester_data_dir):
    item_id = _submit_and_get_id(client, tester_data_dir, "cf-down@example.org")
    with patch("pathfinder._cf_access_allow_email", return_value=(False, "boom")):
        r = client.post(f"/api/service/items/{item_id}/review", json={"status": "approved"}, headers=ADMIN_HEADERS)
    assert r.status_code == 424
    assert "boom" in r.json()["error"]
    assert _access_rows(tester_data_dir, "cf-down@example.org")[0]["status"] == "new"


def test_rejecting_does_not_touch_cloudflare(client, tester_data_dir):
    item_id = _submit_and_get_id(client, tester_data_dir, "reject-me@example.org")
    with patch("pathfinder._cf_access_allow_email") as cf:
        r = client.post(f"/api/service/items/{item_id}/review", json={"status": "rejected"}, headers=ADMIN_HEADERS)
    assert r.status_code == 200
    cf.assert_not_called()


def test_non_admin_cannot_approve(client, tester_data_dir):
    item_id = _submit_and_get_id(client, tester_data_dir, "sneaky@example.org")
    with patch("pathfinder._cf_access_allow_email") as cf:
        r = client.post(f"/api/service/items/{item_id}/review", json={"status": "approved"},
                        headers={"Cf-Access-Authenticated-User-Email": "sneaky@example.org"})
    assert r.status_code == 403
    cf.assert_not_called()


def test_cf_allow_email_preserves_policy_and_appends(monkeypatch):
    monkeypatch.setenv("CLOUDFLARE_API_TOKEN", "t")
    monkeypatch.setenv("CLOUDFLARE_ACCOUNT_ID", "a")
    existing = {"name": "Allowed_Users", "decision": "allow", "include": [{"email": {"email": "old@example.org"}}],
                "exclude": [], "require": [], "id": "x"}
    get_resp = MagicMock()
    get_resp.json.return_value = {"success": True, "result": existing}
    put_resp = MagicMock()
    put_resp.json.return_value = {"success": True, "result": {}}
    with patch("requests.get", return_value=get_resp), patch("requests.put", return_value=put_resp) as put:
        ok, _ = pf._cf_access_allow_email("new@example.org")
    assert ok
    body = put.call_args.kwargs["json"]
    assert body["name"] == "Allowed_Users" and body["decision"] == "allow"
    assert body["include"] == [{"email": {"email": "old@example.org"}}, {"email": {"email": "new@example.org"}}]
    with patch("requests.get", return_value=get_resp), patch("requests.put") as put2:
        ok, msg = pf._cf_access_allow_email("old@example.org")
    assert ok and "already" in msg
    put2.assert_not_called()


def test_cf_allow_email_without_credentials_fails_cleanly(monkeypatch):
    monkeypatch.delenv("CLOUDFLARE_API_TOKEN", raising=False)
    ok, msg = pf._cf_access_allow_email("x@example.org")
    assert not ok and "not configured" in msg


# --- auth hardening -----------------------------------------------------------

def test_plain_email_header_ignored_in_production(client, monkeypatch):
    monkeypatch.delenv("CF_ACCESS_TRUST_EMAIL_HEADER", raising=False)
    assert client.get("/api/service/queue", headers=ADMIN_HEADERS).status_code == 403


def test_jwt_for_another_access_app_is_rejected(client, cf_access_keypair):
    private_key, kid = cf_access_keypair
    wrong = _make_test_cf_access_jwt("john.kalb@gmail.com", private_key, kid=kid, aud="some-other-app-aud")
    assert client.get("/api/service/queue", headers={"Cf-Access-Jwt-Assertion": wrong}).status_code == 403
    good = _make_test_cf_access_jwt("john.kalb@gmail.com", private_key, kid=kid)
    assert client.get("/api/service/queue", headers={"Cf-Access-Jwt-Assertion": good}).status_code == 200


# --- Fediverse discovery redirects ---------------------------------------------

@pytest.mark.parametrize("path", ["/.well-known/webfinger", "/.well-known/nodeinfo", "/.well-known/host-meta"])
def test_well_known_redirects_to_gotosocial(client, path):
    r = client.get(path, params={"resource": "acct:crawlie@sixdegrees.net"}, follow_redirects=False)
    assert r.status_code == 301
    assert r.headers["location"] == (f"https://social.sixdegrees.net{path}"
                                     "?resource=acct%3Acrawlie%40sixdegrees.net")


# --- seat cap / waiting list (2026-11-09) ------------------------------------

def test_full_site_puts_request_on_waiting_list(client, tester_data_dir):
    with patch("pathfinder._cf_access_user_count", return_value=pf._ACCESS_SEAT_CAP), \
            patch("pathfinder._notify_telegram") as tg, patch("pathfinder._notify_operator_of_new_submission"):
        r = client.post("/request-access/submit", json={"email": "late@example.org"}, headers={"host": "hooconnex.com"})
    assert r.status_code == 200 and r.json()["success"] is True
    assert r.json()["message"].startswith("Sorry, hooconnex.com is full for now.")
    row = _access_rows(tester_data_dir, "late@example.org")[0]
    assert row["status"] == "new" and row["subject"].startswith("Waiting list: ")
    assert json.loads(row["metadata"])["waitlist"] is True
    assert "WAITING-LIST" in tg.call_args[0][0]


def test_below_cap_is_a_normal_request(client, tester_data_dir):
    with patch("pathfinder._cf_access_user_count", return_value=pf._ACCESS_SEAT_CAP - 1), \
            patch("pathfinder._notify_operator_of_new_submission"):
        r = client.post("/request-access/submit", json={"email": "early@example.org"})
    assert r.json()["message"].startswith("Thanks!")
    row = _access_rows(tester_data_dir, "early@example.org")[0]
    assert row["subject"].startswith("Access request: ") and json.loads(row["metadata"])["waitlist"] is False


def test_unknown_count_treated_as_open(client, tester_data_dir):
    with patch("pathfinder._cf_access_user_count", return_value=None), \
            patch("pathfinder._notify_operator_of_new_submission"):
        r = client.post("/request-access/submit", json={"email": "unknown@example.org"})
    assert r.json()["message"].startswith("Thanks!")


def test_user_count_unions_all_allow_policies(monkeypatch):
    monkeypatch.setenv("CLOUDFLARE_API_TOKEN", "t")
    monkeypatch.setenv("CLOUDFLARE_ACCOUNT_ID", "a")
    pf._access_user_count_cache.update(at=0.0, count=None)
    pages = {
        1: [{"decision": "allow", "include": [{"email": {"email": "A@x.org"}}, {"email": {"email": "b@x.org"}},
                                              {"email_domain": {"domain": "corp.org"}}]},
            {"decision": "bypass", "include": [{"everyone": {}}]}],
        2: [{"decision": "allow", "include": [{"email": {"email": "a@x.org"}}, {"email": {"email": "c@x.org"}}]},
            {"decision": "deny", "include": [{"email": {"email": "blocked@x.org"}}]}],
    }

    def fake_get(url, params=None, **kw):
        m = MagicMock()
        m.json.return_value = {"success": True, "result": pages[params["page"]],
                               "result_info": {"total_pages": 2}}
        return m
    with patch("requests.get", side_effect=fake_get):
        assert pf._cf_access_user_count() == 3
    pf._access_user_count_cache.update(at=0.0, count=None)


def test_request_page_mentions_limited_spots(client):
    assert "small group of early users" in client.get("/request-access").text


# --- hooconnex auto-approval (2026-12-07) -------------------------------------

HOO = {"host": "hooconnex.com"}


@pytest.fixture
def auto_on(monkeypatch, tester_data_dir):
    monkeypatch.setattr(pf, "_CF_ACCESS_POLICY_ID_HOOCONNEX", "hoo-policy")
    monkeypatch.setattr(pf, "_AUTO_APPROVE_LIMIT", 2)
    conn = sqlite3.connect(str(tester_data_dir / "test_department.db"))
    conn.execute("UPDATE service_items SET reviewed_by = 'earlier' WHERE reviewed_by = 'auto-approve'")
    conn.commit()
    conn.close()


def _auto_submit(client, email, allow=(True, "added to the allow-list"), host=HOO):
    with patch("pathfinder._cf_access_user_count", return_value=5), \
            patch("pathfinder._cf_access_allow_email", return_value=allow) as cf, \
            patch("pathfinder._send_access_approved_email", return_value={"success": True}) as mail, \
            patch("pathfinder._notify_telegram") as tg, patch("pathfinder._notify_operator_of_new_submission"):
        r = client.post("/request-access/submit", json={"email": email}, headers=host)
    return r, cf, mail, tg


def test_auto_approves_first_n_then_waitlists(client, tester_data_dir, auto_on):
    for i in (1, 2):
        r, cf, mail, tg = _auto_submit(client, f"auto{i}@example.org")
        assert r.json()["message"].startswith("You're in!")
        cf.assert_called_once_with(f"auto{i}@example.org", "hoo-policy")
        mail.assert_called_once_with(f"auto{i}@example.org", "hooconnex.com")
        assert f"AUTO-APPROVED ({i} of 2)" in tg.call_args[0][0]
        row = _access_rows(tester_data_dir, f"auto{i}@example.org")[0]
        assert row["status"] == "approved" and row["reviewed_by"] == "auto-approve"
    r, cf, mail, tg = _auto_submit(client, "auto3@example.org")
    assert r.json()["message"].startswith("Sorry, hooconnex.com is full")
    cf.assert_not_called() and mail.assert_not_called()
    row = _access_rows(tester_data_dir, "auto3@example.org")[0]
    assert row["status"] == "new" and row["subject"].startswith("Waiting list: ")
    assert "All 2 auto-approvals used" in tg.call_args[0][0]


def test_auto_approve_failure_leaves_request_for_review(client, tester_data_dir, auto_on):
    r, cf, mail, tg = _auto_submit(client, "cffail@example.org", allow=(False, "boom"))
    assert r.json()["message"].startswith("Thanks!")
    mail.assert_not_called()
    assert _access_rows(tester_data_dir, "cffail@example.org")[0]["status"] == "new"
    assert "Auto-approve FAILED" in tg.call_args[0][0]


def test_sixdegrees_requests_never_auto_approved(client, tester_data_dir, auto_on):
    r, cf, mail, tg = _auto_submit(client, "sixd@example.org", host={})
    assert r.json()["message"].startswith("Thanks!")
    cf.assert_not_called()
    assert _access_rows(tester_data_dir, "sixd@example.org")[0]["status"] == "new"


def test_auto_approve_off_when_limit_zero(client, tester_data_dir, auto_on, monkeypatch):
    monkeypatch.setattr(pf, "_AUTO_APPROVE_LIMIT", 0)
    r, cf, mail, tg = _auto_submit(client, "manual@example.org")
    assert r.json()["message"].startswith("Thanks!")
    cf.assert_not_called()


# --- hooconnex sign-up page (2026-12-11) --------------------------------------

def test_hooconnex_page_promises_instant_access_only_while_auto_approve_has_room(client, tester_data_dir, auto_on):
    with patch("pathfinder._cf_access_user_count", return_value=5):
        page = client.get("/request-access", headers=HOO).text
    assert "You're in right away" in page and "Get my map" in page
    assert "Fediverse" not in page and "reviewed by hand" not in page and "__" not in page
    for i in (1, 2):
        _auto_submit(client, f"room{i}@example.org")
    with patch("pathfinder._cf_access_user_count", return_value=5):
        page = client.get("/request-access", headers=HOO).text
    assert "Join the waiting list" in page and "right away" not in page


def test_hooconnex_page_waitlists_when_seats_full(client, auto_on):
    with patch("pathfinder._cf_access_user_count", return_value=pf._ACCESS_SEAT_CAP):
        assert "Join the waiting list" in client.get("/request-access", headers=HOO).text


def test_hooconnex_page_waitlists_when_auto_approve_off(client, monkeypatch):
    monkeypatch.setattr(pf, "_AUTO_APPROVE_LIMIT", 0)
    assert "Join the waiting list" in client.get("/request-access", headers=HOO).text


def test_demo_result_carries_target_name_to_signup(client):
    page = client.get("/demo").text
    assert "Get your own map" in page and '"&to=" + encodeURIComponent(to)' in page


def test_approval_email_links_past_the_welcome_redirect():
    """hooconnex.com/ sends signed-out visitors to /welcome, so the approval
    email must link to /?signin=1 (2026-12-17: a new user saw only the demo)."""
    import pathfinder
    with patch("pathfinder.send_email", return_value={"success": True}) as send:
        pathfinder._send_access_approved_email("new.user@example.com", "hooconnex.com")
        pathfinder._send_access_approved_email("new.user@example.com", "sixdegrees.net")
    hoo, six = send.call_args_list
    assert "https://hooconnex.com/?signin=1" in hoo.args[2] and "https://hooconnex.com/?signin=1" in hoo.args[3]
    assert "https://sixdegrees.net/" in six.args[2] and "?signin=1" not in six.args[2]
