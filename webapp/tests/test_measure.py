import json

from webapp import measure as ms


def test_user_tag_is_stable_and_hides_the_address():
    t = ms.user_tag("Someone@Example.com")
    assert t == ms.user_tag("someone@example.com ") and len(t) == 12 and "example" not in t


def test_outcome():
    assert ms.outcome([]) == "none"
    assert ms.outcome(["Tenuous", "Weak"]) == "weak"
    assert ms.outcome(["Weak", "Plausible"]) == "strong"


def test_events_carry_no_names():
    summary = {"degrees": [{"label": "Barack Obama", "steps": 4, "band": "Weak", "path": [{"node": "x"}]},
                           {"label": "Taylor Swift", "steps": None}],
               "world": [{"label": "Acme", "count": 12, "people": [{"name": "Jane Doe"}]}], "n_links": 3}
    ev = ms.start_event("a@b.c", summary, [{"org": "Acme", "start_year": 2016}, {"org": "Beta U"}])
    assert ev["best"] == "weak" and ev["reached"] == 1 and ev["min_steps"] == 4
    assert ev["places"] == 2 and ev["places_years"] == 1 and ev["world_people"] == 12
    text = json.dumps(ev)
    for name in ("Obama", "Swift", "Acme", "Jane", "a@b.c"):
        assert name not in text
    r = ms.reach_event("a@b.c", {"paths": [{"band": "Strong", "length": 2, "path": [{"node": "Bill Gates"}]}]}, 5)
    assert r["best"] == "strong" and r["steps"] == 2 and "Gates" not in json.dumps(r)


def test_summarize():
    u1, u2 = ms.user_tag("one"), ms.user_tag("two")
    rows = [
        {"event_type": "contrib_start", "metadata": json.dumps({"u": u1, "best": "none", "places": 1, "links": 0})},
        {"event_type": "contrib_start", "metadata": json.dumps({"u": u1, "best": "weak", "places": 3, "links": 0})},
        {"event_type": "contrib_start", "metadata": {"u": u2, "best": "strong", "places": 2, "links": 40}},
        {"event_type": "my_reach", "metadata": json.dumps({"u": u1, "best": "strong"})},
        {"event_type": "my_reach", "metadata": json.dumps({"u": u1, "best": "none"})},
        {"event_type": "demo_path", "metadata": json.dumps({"auto": True, "found": True})},
        {"event_type": "demo_path", "metadata": json.dumps({"found": True})},
        {"event_type": "demo_path", "metadata": json.dumps({"found": False})},
        {"event_type": "puzzle_view", "metadata": json.dumps({"ref": "landing"})},
        {"event_type": "puzzle_view", "metadata": json.dumps({})},
        {"event_type": "puzzle_done", "metadata": json.dumps({"score": 3, "of": 3})},
    ]
    s = ms.summarize(rows)
    assert s["n_steps_from"]["first_visit"]["none"] == 1 and s["n_steps_from"]["first_visit"]["strong"] == 1
    assert s["n_steps_from"]["latest"]["weak"] == 1 and s["n_steps_from"]["latest"]["weak_pct"] == 50
    assert s["n_steps_from"]["median_places"] == 2.5
    assert s["how_do_i_reach"]["by_user_best"]["strong"] == 1          # best ever, not the last query
    assert s["how_do_i_reach"]["queries"] == {"none": 1, "weak": 0, "strong": 1}
    assert s["demo"] == {"typed": 2, "auto": 1, "typed_found": 1, "typed_found_pct": 50}
    assert s["puzzle"]["finish_pct"] == 50 and s["puzzle"]["perfect"] == 1
    assert s["puzzle"]["views_by_ref"] == {"landing": 1, "(none)": 1}
