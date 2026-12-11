"""Live Zero Trust seat count drives sign-ups (2026-12-11). Cloudflare drops
users inactive for a month, so free seats come back; the page and the
submit follow them instead of the one-time 20-approval allowance."""
from unittest.mock import MagicMock, patch

import pytest

from test_access_requests import HOO, _auto_submit, auto_on, fresh_rate_limit  # noqa: F401 -- fixtures
from test_tester_api import client, pf, tester_data_dir  # noqa: F401 -- fixtures are used by name

pytestmark = pytest.mark.timeout(30)

HOLDERS = {f"s{i}@example.org" for i in range(40)}


@pytest.fixture
def seats(monkeypatch, auto_on):  # noqa: F811
    monkeypatch.setattr(pf, "_cf_access_seat_holders", lambda: set(HOLDERS))
    monkeypatch.setattr(pf, "_AUTO_APPROVE_SEATS", 42)


def test_approves_while_seats_free_then_waitlists(client, tester_data_dir, seats):  # noqa: F811
    # auto_on sets the old allowance to 2; seat mode ignores it
    for i in (1, 2):
        r, cf, mail, tg = _auto_submit(client, f"seat{i}@example.org")
        assert r.json()["message"].startswith("You're in!")
        assert f"seat {40 + i} of 42" in tg.call_args[0][0]
    # new approvals hold a seat for a week even before they sign in: 42 of 42
    r, cf, mail, tg = _auto_submit(client, "seat3@example.org")
    assert r.json()["message"].startswith("Sorry, hooconnex.com is full")
    cf.assert_not_called()
    assert "42 of 42 seats taken" in tg.call_args[0][0]


def test_freed_seats_reopen_signups(client, seats, monkeypatch):  # noqa: F811
    monkeypatch.setattr(pf, "_cf_access_seat_holders", lambda: HOLDERS | {f"x{i}@example.org" for i in range(5)})
    assert "Join the waiting list" in client.get("/request-access", headers=HOO).text
    monkeypatch.setattr(pf, "_cf_access_seat_holders", lambda: set(sorted(HOLDERS)[:20]))   # inactive users dropped
    assert "Get my map" in client.get("/request-access", headers=HOO).text


def test_unreadable_seats_fall_back_to_old_rules(client, tester_data_dir, auto_on, monkeypatch):  # noqa: F811
    monkeypatch.setattr(pf, "_cf_access_seat_holders", lambda: None)
    r, cf, mail, tg = _auto_submit(client, "legacy1@example.org")
    assert "AUTO-APPROVED (1 of 2)" in tg.call_args[0][0]


def test_seat_holders_reads_cloudflare_users(monkeypatch):
    monkeypatch.setenv("CLOUDFLARE_API_TOKEN", "t")
    monkeypatch.setenv("CLOUDFLARE_ACCOUNT_ID", "a")
    pf._seat_holders_cache.update(at=0.0, emails=None)
    pages = {1: [{"email": "A@x.org", "access_seat": True, "gateway_seat": False},
                 {"email": "gone@x.org", "access_seat": False, "gateway_seat": False}],
             2: [{"email": "gw@x.org", "access_seat": False, "gateway_seat": True}]}

    def fake_get(url, params=None, **kw):
        assert url.endswith("/access/users")
        m = MagicMock()
        m.json.return_value = {"success": True, "result": pages[params["page"]], "result_info": {"total_pages": 2}}
        return m
    with patch("requests.get", side_effect=fake_get):
        assert pf._cf_access_seat_holders() == {"a@x.org", "gw@x.org"}
    pf._seat_holders_cache.update(at=0.0, emails=None)
    with patch("requests.get", return_value=MagicMock(json=lambda: {"success": False, "errors": [{"code": 10000}]})):
        assert pf._cf_access_seat_holders() is None
    pf._seat_holders_cache.update(at=0.0, emails=None)
