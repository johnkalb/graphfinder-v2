"""/api/admin/measure: admins only; reads the outcome events back."""
import pytest

from test_tester_api import client, pf, tester_data_dir  # noqa: F401 -- fixtures are used by name

pytestmark = pytest.mark.timeout(30)


def test_admin_only_and_counts_events(client, monkeypatch):
    monkeypatch.setattr(pf, "_request_user_email", lambda request: "nobody@test.invalid")
    assert client.get("/api/admin/measure").status_code == 403

    monkeypatch.setattr(pf, "_request_user_email", lambda request: "admin@test.invalid")
    monkeypatch.setattr(pf, "_ADMIN_EMAILS", {"admin@test.invalid"})
    pf._measure_log("contrib_start", pf._measure.start_event(
        "u@test.invalid", {"degrees": [{"steps": 3, "band": "Plausible"}], "world": [], "n_links": 2}, []))
    pf._log_anonymous_event("", "puzzle_done", {"day": "2026-12-10", "score": 1, "of": 3})
    d = client.get("/api/admin/measure", params={"days": 1}).json()
    assert d["n_steps_from"]["latest"]["strong"] >= 1
    assert d["puzzle"]["done"] >= 1
