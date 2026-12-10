import datetime

from webapp import puzzle as pz

DAY = pz.EPOCH


def step(label, private=False, relation="CO_DIRECTOR"):
    return {"node": None if private else label, "label": "A private individual" if private else label,
            "private": private, "relation": relation}


PATH = [step("Serena Williams", relation="FAMILY"), step("Alexis Ohanian"), step("Robin Hood Foundation"),
        step("John Overdeck", relation="EMPLOYMENT"), step("Jeff Bezos", relation=None)]


def decoys(prev, answer, exclude):
    return [f"{answer} decoy {i}" for i in range(6)] + ["Jeff Bezos"]    # an on-path name must be dropped


def test_numbering_and_rollover():
    assert pz.number(DAY) == 1
    # 04:59 UTC the next day is still the same US day
    assert pz.today(datetime.datetime(2026, 12, 11, 4, 59, tzinfo=datetime.timezone.utc)) == DAY
    assert pz.today(datetime.datetime(2026, 12, 11, 5, 0, tzinfo=datetime.timezone.utc)) == DAY + datetime.timedelta(days=1)


def test_pair_order_rotates_and_covers_all():
    first = pz.pair_order(DAY)
    nxt = pz.pair_order(DAY + datetime.timedelta(days=1))
    assert nxt[0] == first[1] and sorted(first) == sorted(pz.PAIRS)


def test_playable():
    assert pz.playable(PATH)
    assert not pz.playable(PATH[:2] + PATH[-1:])                         # 2 steps: too short
    two_private = [PATH[0], step("", True), step("", True), PATH[3], PATH[4]]
    assert not pz.playable(two_private)


def test_build_hides_answers_and_checks_guesses():
    puz = pz.build(DAY, "Serena Williams", "Jeff Bezos", PATH, decoys)
    assert puz == pz.build(DAY, "Serena Williams", "Jeff Bezos", PATH, decoys)   # same all day
    assert puz["steps"] == 4 and len(puz["hops"]) == 3
    for h, st in zip(puz["hops"], PATH[1:-1]):
        assert len(h["options"]) == 4 and st["label"] in h["options"]
        assert "Jeff Bezos" not in h["options"] and "Serena Williams" not in h["options"]
    view = pz.public_view(puz)
    assert all(h["answer"] is None for h in view["hops"])
    assert "Alexis Ohanian" not in str([h.get("answer") for h in view["hops"]])
    r = pz.check(puz, 0, "alexis ohanian")
    assert r["correct"] and r["relation_in"] == "FAMILY" and r["relation_out"] == "CO_DIRECTOR"
    assert not pz.check(puz, 1, "Alexis Ohanian")["correct"]
    assert pz.check(puz, 2, "John Overdeck")["relation_out"] == "EMPLOYMENT"
    assert pz.check(puz, 3, "x") is None


def test_private_step_is_filled_in_not_guessed():
    path = [PATH[0], step("", True, relation="EMPLOYMENT"), PATH[2], PATH[3], PATH[4]]
    puz = pz.build(DAY, "Serena Williams", "Jeff Bezos", path, decoys)
    view = pz.public_view(puz)
    assert view["hops"][0] == {"kind": "private", "options": None, "answer": "A private individual"}
    assert not pz.check(puz, 0, "")["correct"]
    # the step after it is reached over the private person's link
    assert puz["hops"][1]["relation_in"] == "EMPLOYMENT"


def test_labels_are_cleaned_so_the_answer_does_not_stand_out():
    assert pz.clean("Mckesson Corporation (in 2016–2019)") == "Mckesson Corporation"
    assert pz.clean("University of Connecticut (classes of 1983–1986)") == "University of Connecticut"
    assert pz.clean("CATE BLANCHETT") == "Cate Blanchett"
    path = [PATH[0], step("Apple, Inc. (in 2012–2015)"), PATH[2], PATH[3], PATH[4]]
    puz = pz.build(DAY, "Serena Williams", "Jeff Bezos", path,
                   lambda prev, ans, ex: ["Apple, Inc.", "Google LLC", "IBM", "Intel"])
    h = puz["hops"][0]
    assert h["answer"] == "Apple, Inc." and h["options"].count("Apple, Inc.") == 1


def test_political_steps_are_not_playable():
    assert not pz.playable(PATH, lambda node: node == "Alexis Ohanian")
