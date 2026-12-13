"""'Keep me posted' email signups (/request-access/updates, 2026-12-13)."""
import json
import sqlite3
from unittest.mock import patch

import pytest

from test_tester_api import client, pf, tester_data_dir  # noqa: F401 -- fixtures are used by name

pytestmark = pytest.mark.timeout(30)


def _rows(tester_data_dir, email):
    conn = sqlite3.connect(str(tester_data_dir / "test_department.db"))
    conn.row_factory = sqlite3.Row
    rows = conn.execute("SELECT * FROM service_items WHERE item_type = 'updates_signup' AND submitter_email = ?",
                        (email,)).fetchall()
    conn.close()
    return rows


@pytest.fixture(autouse=True)
def fresh_rate_limit():
    pf._access_request_hits.clear()
    yield
    pf._access_request_hits.clear()


def test_signup_stored_with_source_and_notifies(client, tester_data_dir):
    with patch("pathfinder._notify_telegram") as tg:
        r = client.post("/request-access/updates", json={"email": "Keen.Reader@Example.org", "source": "demo-fb-boor"},
                        headers={"host": "hooconnex.com"})
    assert r.status_code == 200 and r.json()["success"] is True
    rows = _rows(tester_data_dir, "keen.reader@example.org")
    assert len(rows) == 1 and rows[0]["status"] == "subscribed"
    meta = json.loads(rows[0]["metadata"])
    assert meta == {"source": "demo-fb-boor", "site": "hooconnex.com"}
    tg.assert_called_once()
    assert "keep me posted" in tg.call_args[0][0].lower()


def test_duplicate_signup_stored_once_and_notifies_once(client, tester_data_dir):
    with patch("pathfinder._notify_telegram") as tg:
        for _ in range(2):
            r = client.post("/request-access/updates", json={"email": "twice@example.org", "source": "landing-top"})
            assert r.status_code == 200 and r.json()["success"] is True
    assert len(_rows(tester_data_dir, "twice@example.org")) == 1
    assert tg.call_count == 1


def test_honeypot_stores_nothing(client, tester_data_dir):
    with patch("pathfinder._notify_telegram") as tg:
        r = client.post("/request-access/updates", json={"email": "bot@example.org", "website": "http://spam"})
    assert r.status_code == 200 and r.json()["success"] is True
    assert _rows(tester_data_dir, "bot@example.org") == []
    tg.assert_not_called()


def test_bad_email_rejected(client, tester_data_dir):
    r = client.post("/request-access/updates", json={"email": "not-an-email"})
    assert r.status_code == 400


def test_source_is_sanitised(client, tester_data_dir):
    with patch("pathfinder._notify_telegram"):
        client.post("/request-access/updates", json={"email": "src@example.org", "source": "demo<script>-fb boor"})
    assert json.loads(_rows(tester_data_dir, "src@example.org")[0]["metadata"])["source"] == "demoscript-fbboor"


def test_signups_stay_out_of_access_review(client, tester_data_dir):
    with patch("pathfinder._notify_telegram"):
        client.post("/request-access/updates", json={"email": "quiet@example.org"})
    conn = sqlite3.connect(str(tester_data_dir / "test_department.db"))
    n = conn.execute("SELECT COUNT(*) FROM service_items WHERE item_type = 'access_request' AND submitter_email = ?",
                     ("quiet@example.org",)).fetchone()[0]
    conn.close()
    assert n == 0


def test_rate_limited_after_hourly_cap(client, tester_data_dir):
    with patch("pathfinder._notify_telegram"):
        codes = [client.post("/request-access/updates", json={"email": f"r{i}@example.org"}).status_code
                 for i in range(pf._ACCESS_REQUEST_LIMIT_PER_HOUR + 1)]
    assert codes[-1] == 429 and all(c == 200 for c in codes[:-1])


def test_forms_on_landing_and_demo(client):
    landing = client.get("/welcome", headers={"host": "hooconnex.com"}).text
    assert landing.count('class="kmp"') == 2 and "/request-access/updates" in landing
    demo = client.get("/demo", headers={"host": "hooconnex.com"}).text
    assert 'id="kmp"' in demo and "/request-access/updates" in demo
