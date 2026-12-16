"""Daily puzzle logic (puzzle.py), build-your-own-chain version (2026-12-15)."""
import datetime

from webapp import puzzle as pz

DAY = pz.EPOCH          # a Thursday


def step(label, private=False, relation="CO_DIRECTOR", node=None):
    return {"node": None if private else (node or label), "label": "A private individual" if private else label,
            "private": private, "relation": relation}


PATH = [step("Serena Williams", relation="FAMILY"), step("Alexis Ohanian"), step("Robin Hood Foundation"),
        step("John Overdeck", relation="EMPLOYMENT"), step("Jeff Bezos", relation=None)]


def test_numbering_and_rollover():
    assert pz.number(DAY) == 1
    assert pz.today(datetime.datetime(2026, 12, 11, 4, 59, tzinfo=datetime.timezone.utc)) == DAY
    assert pz.today(datetime.datetime(2026, 12, 11, 5, 0, tzinfo=datetime.timezone.utc)) == DAY + datetime.timedelta(days=1)


def test_par_rises_through_the_week_and_sunday_is_themed():
    monday = DAY + datetime.timedelta(days=(7 - DAY.weekday()) % 7)
    assert monday.weekday() == 0 and pz.target_par(monday) == (2, 3)
    assert pz.target_par(monday + datetime.timedelta(days=5)) == (5, 6)
    sunday = monday + datetime.timedelta(days=6)
    name, pairs = pz.theme(sunday)
    assert name.endswith("Sunday") and pz.pair_order(sunday)[0] in pairs
    assert pz.theme(monday) == (None, None) and sorted(pz.pair_order(monday)) == sorted(pz.PAIRS)


def test_override_goes_first(monkeypatch):
    monkeypatch.setitem(pz.OVERRIDES, DAY.isoformat(), ("Tom Hanks", "Jeff Bezos"))
    order = pz.pair_order(DAY)
    assert order[0] == ("Tom Hanks", "Jeff Bezos") and order.count(("Tom Hanks", "Jeff Bezos")) == 1


def test_collapse_folds_org_periods():
    path = [step("Serena Williams", relation="FAMILY"), step("Alexis Ohanian", relation="CO_DIRECTOR"),
            step("Robin Hood Foundation (in 2012–2015)", relation="SAME_ORG_OVERLAP"),
            step("Robin Hood Foundation (in 2016–2019)", relation="CO_DIRECTOR"),
            step("John Overdeck", relation=None)]
    c = pz.collapse(path)
    assert [s["label"] for s in c] == ["Serena Williams", "Alexis Ohanian", "Robin Hood Foundation", "John Overdeck"]
    assert c[2]["node"] == "Robin Hood Foundation" and c[2]["relation"] == "CO_DIRECTOR"
    assert pz.clean("CATE BLANCHETT") == "Cate Blanchett" and pz.years_of("Acme (in 2016–2019)") == "2016–2019"


def test_playable_needs_nameable_steps():
    assert pz.playable(PATH)
    assert not pz.playable([PATH[0], step("", True), PATH[2], PATH[3], PATH[4]])     # a private go-between
    assert not pz.playable(PATH, lambda node: node == "Alexis Ohanian")             # political
    assert not pz.playable(PATH[:1] + PATH[-1:])                                     # 1 link: too easy
    assert not pz.playable(PATH, par=(2, 3))


def test_public_view_hides_the_answer():
    puz = pz.build(DAY, "Serena Williams", "Jeff Bezos", PATH)
    view = pz.public_view(puz)
    assert view["par"] == 4 and "Alexis Ohanian" not in str(view)
    assert view["config"]["max_hints"] == 3 and view["config"]["max_wrong"] == 5
    ans = pz.answer_view(puz)
    assert [s["label"] for s in ans["path"]][1] == "Alexis Ohanian"
    assert pz.answer_position(puz, "Robin Hood Foundation (in 2016–2019)") == 2
    assert pz.answer_position(puz, "Amazon") is None


def test_score_follows_the_spec_table():
    assert pz.score(True, 4, 4, 0, 0) == 100
    assert pz.score(True, 3, 4, 0, 0) == 125            # one under par
    assert pz.score(True, 6, 4, 1, 2) == 100 - 20 - 15 - 10
    assert pz.score(False, 2, 4, 3, 5) == 0             # never below zero


def test_sector_hints():
    assert pz.sector("Robin Hood Foundation", False) == "a foundation or charity"
    assert pz.sector("Harvard University", False) == "a school or university"
    assert pz.sector("Amazon", False) == "a company or organization"
    assert pz.sector("Alexis Ohanian", True) == "a well-known person"
