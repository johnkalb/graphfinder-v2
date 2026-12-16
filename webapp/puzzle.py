"""Daily "Connect A to B" puzzle, v1 = phase 1 of the build spec (2026-12-15):
https://claude.ai/artifact/73BtcX2pNR2Pk6Zp6Uwwyq

One shared puzzle a day, no account needed: two well-known public figures and
a known chain between them (its length is the par). The player builds their
own chain one link at a time, searching for any person or organization
connected to the current end; a pick is accepted if the graph links them and
comes with its backstory (the record, years and source). Up to 3 hints and 5
wrong picks per puzzle. Score, streak (kept in the browser) and a spoiler-free
share card at the end. Link submission, accounts and leaderboards are later
phases.

Same privacy rule as /demo: only verified public figures are named, so only
they (and organizations) can be picked, and a puzzle's known chain never runs
through a private person.

Pure logic: graph lookups are passed in by pathfinder.py, so this is testable
without the graph.
"""
import datetime
import re

# Puzzle #1 is this day; the day rolls over at midnight US Eastern (UTC-5,
# fixed: an hour off in summer is fine for a daily puzzle).
EPOCH = datetime.date(2026, 12, 10)
DAY_OFFSET = datetime.timedelta(hours=-5)

# Every point value, limit and threshold in one place (spec: "one config file").
CONFIG = {
    "points": {"solve": 100, "under_par": 25, "over_par": -10, "hint": -15, "wrong": -5},
    "max_hints": 3,
    "max_wrong": 5,
    "max_chain": 12,              # links; a chain this long without reaching the end is over
    # Par range wanted for each weekday (Monday = 0); Sunday is a themed puzzle.
    "par_by_weekday": {0: (2, 3), 1: (3, 3), 2: (3, 4), 3: (4, 4), 4: (4, 5), 5: (5, 6), 6: (3, 5)},
    "pairs_to_try": 10,           # path searches per day before settling for the closest par
    # Levels (2026-12-16): everyone starts by picking each link from a list of
    # names; free search ("expert") opens once a player's points add up to this.
    "choices": 10,                # names offered per link
    # Only the next step of a checked route links (the rest don't), so every right pick is progress
    # and a classic game can't wander into a dead end (2026-12-16: Iger -> Walt Disney -> Dana Walden did).
    "choices_linked": 1,
    "expert_unlock_points": 300,
    "expert_bonus": 50,           # extra for solving in expert mode
    "leaderboard_size": 10,
}

# Mixed fields, no politicians (Meta ad review, and nobody's side). Pairs not
# in the verified list or without a playable chain are skipped.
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
    ("Kim Kardashian", "Jeff Bezos"), ("Serena Williams", "Jeff Bezos"), ("Taylor Swift", "Tim Cook"),
    ("Jimmy Fallon", "Jeff Bezos"), ("Spike Lee", "Michael Jordan"), ("Barbra Streisand", "Warren Buffett"),
]

# Sunday puzzles: a theme a week, both ends from the same world.
THEMES = [
    ("Sports Sunday", [("Serena Williams", "LeBron James"), ("Tom Brady", "Michael Jordan"),
                       ("Billie Jean King", "Magic Johnson"), ("Shaquille O'Neal", "Venus Williams")]),
    ("Hollywood Sunday", [("Meryl Streep", "Tom Hanks"), ("George Clooney", "Reese Witherspoon"),
                          ("Steven Spielberg", "Sandra Bullock"), ("Matt Damon", "Gwyneth Paltrow")]),
    ("Tech Sunday", [("Bill Gates", "Elon Musk"), ("Tim Cook", "Mark Zuckerberg"),
                     ("Larry Page", "Michael Dell"), ("Jeff Bezos", "Mark Cuban")]),
    ("Music Sunday", [("Dolly Parton", "Bono"), ("Beyoncé", "Lady Gaga"),
                      ("Jay-Z", "Taylor Swift"), ("Barbra Streisand", "Jennifer Lopez")]),
]

# Hand-checked overrides, "YYYY-MM-DD": ("A", "B"): tried first that day
# (spec: puzzles are checked by hand until generation proves reliable; see
# /api/admin/puzzle/preview).
OVERRIDES = {}

# Never a step, a hint or a pick's backstory: a light daily game, not a scandal quiz.
AVOID = {"jeffrey epstein", "ghislaine maxwell", "harvey weinstein", "scott rudin", "benjamin netanyahu",
         "andrew cuomo", "robert f kennedy jr", "michael bloomberg", "penny pritzker", "steve ricchetti",
         "narendra modi"}

_PERIOD = re.compile(r"\s*\((?:in|classes of) [^)]*\)\s*$")
_YEARS = re.compile(r"\((?:in|classes of) ([^)]*)\)\s*$")


def clean(label):
    """How a step is shown: no period suffix ("Acme (in 2016–2019)" -> "Acme")
    and raw ALL-CAPS filing names in title case."""
    label = _PERIOD.sub("", label or "").strip()
    if label.isupper() and any(c.isalpha() for c in label):
        label = label.title()
    return label


def base_node(node):
    """Org period node -> the org ("Acme (in 2016–2019)" -> "Acme")."""
    return _PERIOD.sub("", node or "").strip()


def years_of(node):
    """"2016–2019" from a period node, else ""."""
    m = _YEARS.search(node or "")
    return m.group(1) if m else ""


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


def target_par(day):
    return CONFIG["par_by_weekday"][day.weekday()]


def theme(day):
    """(name, pairs) for a Sunday, else (None, None). One theme per week, in turn."""
    if day.weekday() != 6:
        return None, None
    return THEMES[((day - EPOCH).days // 7) % len(THEMES)]


def pair_order(day, pairs=None):
    """Pairs to try for this day, best first: a hand-checked override, then
    the theme's pairs on Sunday, then the main list rotated by day."""
    if pairs is None:
        name, themed = theme(day)
        pairs = themed or PAIRS
    n = len(pairs)
    start = (day - EPOCH).days % n
    out = [pairs[(start + i) % n] for i in range(n)]
    pin = OVERRIDES.get(day.isoformat())
    return ([tuple(pin)] + [p for p in out if p != tuple(pin)]) if pin else out


def collapse(path):
    """A redacted path with org periods folded into the org: consecutive steps
    of the same org become one, so "A -> Acme (in 2012–2015) -> Acme (in
    2016–2019) -> B" reads A -> Acme -> B. Each step keeps the graph node it
    stands for (the org, not the period)."""
    out = []
    for st in path:
        node = st.get("node")
        step = {"node": base_node(node) if node else None, "label": clean(st.get("label")),
                "private": bool(st.get("private")), "relation": st.get("relation")}
        if out and not step["private"] and not out[-1]["private"] and same_key(out[-1]["label"]) == same_key(step["label"]):
            out[-1]["relation"] = step["relation"]      # the link out of the merged step
            continue
        out.append(step)
    return out


def playable(path, political=lambda node: False, par=None):
    """A collapsed path that makes a fair puzzle: every go-between can be
    picked (named, so no private people), none political, and a par in range."""
    steps = len(path) - 1
    middle = path[1:-1]
    lo, hi = par or (2, 6)
    return (lo <= steps <= hi and all(not s.get("private") and s.get("node") for s in middle)
            and not any(political(s.get("node")) for s in middle)
            and not any(same_key(s["label"]) in AVOID for s in middle))


def build(day, a_label, b_label, path, theme_name=None):
    """The full puzzle, answer path included (kept server-side)."""
    return {"day": day.isoformat(), "number": number(day), "a": a_label, "b": b_label,
            "a_node": path[0].get("node") or a_label, "b_node": path[-1].get("node") or b_label,
            "par": len(path) - 1, "theme": theme_name,
            "answer": [{"node": s.get("node"), "label": s["label"], "relation": s.get("relation")} for s in path]}


def public_view(puz):
    """What the page gets before playing: the ends and the par, no answer."""
    out = {k: puz[k] for k in ("day", "number", "a", "b", "a_node", "b_node", "par", "theme")}
    out["config"] = {k: CONFIG[k] for k in ("points", "max_hints", "max_wrong", "max_chain", "choices",
                                            "expert_unlock_points", "expert_bonus")}
    return out


def answer_view(puz):
    """The known chain, shown once the player finishes or runs out of picks."""
    return {"day": puz["day"], "par": puz["par"],
            "path": [{"label": s["label"], "relation": s.get("relation")} for s in puz["answer"]]}


def answer_position(puz, node):
    """Index of node on the known chain (org periods folded), or None."""
    key = same_key(base_node(node or ""))
    for i, s in enumerate(puz["answer"]):
        if same_key(s.get("node") or s["label"]) == key:
            return i
    return None


def score(solved, links, par, hints, wrong, expert=False):
    """Points for one game: spec table (solve +100, ±per step vs par, hints,
    wrong picks), plus the expert bonus for a solve in free-search mode; never below 0."""
    p = CONFIG["points"]
    total = hints * p["hint"] + wrong * p["wrong"]
    if solved:
        total += p["solve"] + (CONFIG["expert_bonus"] if expert else 0)
        total += (par - links) * p["under_par"] if links < par else (links - par) * p["over_par"]
    return max(0, total)


def board_name(name):
    """How a player appears on the public leaderboard: first name and last
    initial ("John K."), never the email."""
    parts = [p for p in re.split(r"\s+", (name or "").strip()) if p]
    if not parts:
        return "A player"
    return parts[0] + (f" {parts[-1][0].upper()}." if len(parts) > 1 else "")


def pick_choices(rng, correct, linked, unlinked, n=None, max_linked=None):
    """The names offered for one link: every correct step (it moves toward the
    end), a few other real links, and names that don't link, shuffled.
    Each item is a dict with a "name" key; duplicates by name are dropped."""
    n = n or CONFIG["choices"]
    max_linked = max(max_linked or CONFIG["choices_linked"], len(correct))
    out, seen = [], set()

    def add(items, limit):
        for it in items:
            if len(out) >= limit:
                return
            if it["name"] not in seen:
                seen.add(it["name"])
                out.append(it)

    add(correct, n)
    add(linked, max_linked)
    add(unlinked, n)
    rng.shuffle(out)
    return out


# Hint 2: what kind of person or organization comes next, from its name.
_SECTORS = [
    (re.compile(r"\b(university|college|school|academy|institute of technology)\b", re.I), "a school or university"),
    (re.compile(r"\b(hospital|health|medical|clinic|cancer)\b", re.I), "a hospital or health organization"),
    (re.compile(r"\b(foundation|fund|trust|charit|endowment|society)\b", re.I), "a foundation or charity"),
    (re.compile(r"\b(bank|capital|partners|investment|securities|financial|asset|equity|ventures)\b", re.I),
     "a finance or investment firm"),
    (re.compile(r"\b(museum|theatre|theater|opera|symphony|orchestra|arts|film|pictures|studios|records)\b", re.I),
     "an arts, film or music organization"),
    (re.compile(r"\b(team|club|league|athletic|sports|nba|nfl)\b", re.I), "a sports organization"),
    (re.compile(r"\b(council|committee|association|forum|institute|center|centre)\b", re.I),
     "an association or policy group"),
]


def sector(label, is_person):
    if is_person:
        return "a well-known person"
    for pat, text in _SECTORS:
        if pat.search(label or ""):
            return text
    return "a company or organization"
