"""Response-time reporting (2026-12-11): TIMING lines, /api/admin/timings."""
import logging

import pytest

from test_tester_api import client, pf, tester_data_dir  # noqa: F401 -- fixtures are used by name

pytestmark = pytest.mark.timeout(30)


def test_timing_route_groups_and_hides_names():
    assert pf._timing_route("/api/my/reach") == "/api/my/reach"
    assert pf._timing_route("/api/node/Some Name/details") == "/api/node/Some Name/..."
    assert pf._timing_route("/") == "/"


def test_timings_summary_percentiles_and_503s():
    rows = [{"route": "/api/a", "latency_ms": ms, "status_code": 200} for ms in range(100, 1100, 100)]
    rows += [{"route": "/api/b", "latency_ms": 5000, "status_code": 503}] * 3
    rows += [{"route": "/static/x.js", "latency_ms": 9000, "status_code": 200}] * 5
    out = pf._timings_summary(rows)
    assert [r["route"] for r in out] == ["/api/b", "/api/a"]
    a = out[1]
    assert a["n"] == 10 and a["p50_ms"] == 600 and a["p90_ms"] == 1000 and a["max_ms"] == 1000
    assert out[0]["over_3s"] == 3 and out[0]["status_503"] == 3


def test_slow_request_logs_timing_line(client, monkeypatch, caplog):
    monkeypatch.setattr(pf, "_SLOW_REQUEST_MS", 0)
    with caplog.at_level(logging.WARNING, logger="pathfinder"):
        client.get("/health")
    assert any(r.getMessage().startswith("TIMING /health ") for r in caplog.records)


def test_admin_timings_is_admin_only(client, monkeypatch):
    monkeypatch.setattr(pf, "_request_user_email", lambda request: "nobody@test.invalid")
    assert client.get("/api/admin/timings").status_code == 403
    monkeypatch.setattr(pf, "_request_user_email", lambda request: "admin@test.invalid")
    monkeypatch.setattr(pf, "_ADMIN_EMAILS", {"admin@test.invalid"})
    for _ in range(3):
        client.get("/health")
    d = client.get("/api/admin/timings", params={"days": 1}).json()
    assert d["requests"] >= 3 and any(r["route"] == "/health" for r in d["routes"])
