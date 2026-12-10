"""Daily "Connect A to B" puzzle (gamification Phase 1a, item 4; plan
~/.claude/plans/peppy-imagining-lynx.md).

One puzzle a day, no account needed: two well-known public figures and the
strongest chain between them. The player fills in the chain one step at a
time, picking each go-between from four names; the other three are real
neighbours of the previous step, so they are plausible. Score = steps
guessed right; the result can be shared as a row of squares.

Same privacy rule as /demo: only verified public figures are named.
Unverified people on the chain show as "a private individual" and are filled
in for the player (not guessable). Organizations are named.

Pure logic: graph lookups are passed in by pathfinder.py, so this is testable
without the graph.
"""
import datetime
import random
import re

# Puzzle #1 is this day; the day rolls over at midnight US Eastern (UTC-5,
# fixed: an hour off in summer is fine for a daily puzzle).
EPOCH = datetime.date(2026, 12, 10)
DAY_OFFSET = datetime.timedelta(hours=-5)

# Mixed fields, no politicians (Meta ad review, and nobody's side). Pairs not
# in the verified list or without a good chain are skipped (see choose()).
# Taylor Swift -> Warren Buffett dropped 2026-12-10: its chain opens with a
# "friends" link to an insurance CEO, most likely a merged namesake.
PAIRS = [
    ("Serena Williams", "Bill Gates"), ("Oprah Winfrey", "Elon Musk"),
    ("Tom Hanks", "Jeff Bezos"), ("LeBron James", "Warren Buffett"), ("Dolly Parton", "Bill Gates"),
    ("Meryl Streep", "Mark Zuckerberg"), ("Beyoncé", "Warren Buffett"), ("Steven Spielberg", "Tim Cook"),
    ("George Clooney", "Jamie Dimon"), ("Lady Gaga", "Melinda French Gates"), ("Michael Jordan", "Oprah Winfrey"),
    ("Jennifer Lopez", "Jeff Bezos"), ("Tom Brady", "Elon Musk"), ("Martha Stewart", "Warren Buffett"),
    ("Magic Johnson", "Bill Gates"), ("Reese Witherspoon", "Jeff Bezos"), ("Ellen DeGeneres", "Tim Cook"),
    ("Kim Kardashian", "Warren Buffett"), ("Robert De Niro", "Michael Dell"), ("Jay-Z", "Bill Gates"),
    ("Leonardo DiCaprio", "Larry Page"), ("Billie Jean King", "Oprah Winfrey"), ("Shaquille O'Neal", "Jeff Bezos"),
    ("Ryan Reynolds", "Mark Cuban"), ("Sandra Bullock", "Warren Buffett"), ("Venus Williams", "Melinda French Gates"),
    ("Bono", "Bill Gates"), ("Matt Damon", "Mark Zuckerberg"), ("Gwyneth Paltrow", "Jeff Bezos"),
]

# Never a step or an option: a light daily game, not a scandal quiz.
AVOID = {"jeffrey epstein", "ghislaine maxwell", "harvey weinstein", "scott rudin", "benjamin netanyahu",
         "andrew cuomo", "robert f kennedy jr", "michael bloomberg", "penny pritzker", "steve ricchetti"}

MIN_STEPS, MAX_STEPS = 3, 5     # 2-4 go-betweens: enough to play, short enough to finish
MAX_PRIVATE = 1                 # chains mostly hidden aren't a game
N_OPTIONS = 4


_PERIOD = re.compile(r"\s*\((?:in|classes of) [^)]*\)\s*$")


def clean(label):
    """How a step is shown: no period suffix ("Acme (in 2016–2019)" -> "Acme",
    which would otherwise sit next to plain "Acme" as a wrong option), and
    raw ALL-CAPS filing names in title case (they'd stand out as the answer)."""
    label = _PERIOD.sub("", label or "").strip()
    if label.isupper() and any(c.isalpha() for c in label):
        label = label.title()
    return label


_SUFFIX = re.compile(r"\b(the|inc|llc|ltd|plc|corp|corporation|co|company|incorporated|holdings|group)\b")


def same_key(label):
    """Near-duplicate names map to one key ("AppHarvest" / "AppHarvest, Inc.")."""
    s = re.sub(r"[^a-z0-9 ]", " ", clean(label).lower())
    return " ".join(_SUFFIX.sub(" ", s).split())


def today(now=None):
    now = now or datetime.datetime.now(datetime.timezone.utc)
    return (now + DAY_OFFSET).date()


def number(day):
    return (day - EPOCH).days + 1


def pair_order(day, pairs=None):
    """Pairs to try for this day, today's first; the rest are fallbacks."""
    pairs = PAIRS if pairs is None else pairs
    n = len(pairs)
    start = (day - EPOCH).days % n
    return [pairs[(start + i) % n] for i in range(n)]


def playable(path, political=lambda node: False):
    """A redacted demo path (list of steps) that makes a fair puzzle: the
    right length, mostly named, and no politicians or party committees in
    the middle (the public pages stay out of politics)."""
    steps = len(path) - 1
    middle = path[1:-1]
    named = [s for s in middle if not s.get("private")]
    return (MIN_STEPS <= steps <= MAX_STEPS and len(named) >= 2
            and sum(1 for s in middle if s.get("private")) <= MAX_PRIVATE
            and not any(political(s.get("node")) for s in named))


def build(day, a_label, b_label, path, decoys_for):
    """The full puzzle, answers included (kept server-side).

    path: redacted steps [{node, label, private, relation}], a first.
    decoys_for(prev_node, answer_node, exclude) -> candidate labels, best
    first: plausible wrong answers for one step."""
    rng = random.Random(f"puzzle-{day.isoformat()}")
    on_path = {same_key(s.get("label")) for s in path}
    hops = []
    prev = path[0]
    for st in path[1:-1]:
        hop = {"relation_in": prev.get("relation")}
        if st.get("private"):
            hop.update(kind="private", answer="A private individual")
        else:
            seen, pool = set(on_path), []
            for c in decoys_for(prev.get("node"), st.get("node"), on_path):
                c, key = clean(c), same_key(c)
                if c and key and key not in seen:
                    seen.add(key)
                    pool.append(c)
            wrong = rng.sample(pool[:12], min(N_OPTIONS - 1, len(pool[:12])))
            answer = clean(st["label"])
            options = wrong + [answer]
            rng.shuffle(options)
            hop.update(kind="guess", answer=answer, options=options)
        hops.append(hop)
        if not st.get("private"):
            prev = st
        else:
            prev = {"node": prev.get("node"), "relation": st.get("relation")}
    return {"day": day.isoformat(), "number": number(day), "a": a_label, "b": b_label,
            "steps": len(path) - 1, "hops": hops, "last_relation": path[-2].get("relation")}


def public_view(puz):
    """What the page gets before playing: no answers."""
    out = {k: puz[k] for k in ("day", "number", "a", "b", "steps")}
    out["hops"] = [{"kind": h["kind"], "options": h.get("options"),
                    "answer": h["answer"] if h["kind"] == "private" else None} for h in puz["hops"]]
    return out


def check(puz, hop, choice):
    """{correct, answer, relation} for one guess, or None for a bad hop."""
    if not isinstance(hop, int) or not 0 <= hop < len(puz["hops"]):
        return None
    h = puz["hops"][hop]
    nxt = puz["hops"][hop + 1]["relation_in"] if hop + 1 < len(puz["hops"]) else puz["last_relation"]
    return {"correct": h["kind"] == "guess" and (choice or "").strip().lower() == h["answer"].lower(),
            "answer": h["answer"], "relation_in": h["relation_in"], "relation_out": nxt}
