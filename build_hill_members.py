"""Current members of Congress by state, for /demo/hill (2026-12-22).

Reads the congress-legislators "current" file (unitedstates.github.io) and writes
webapp/data/hill_members.json.gz: one entry per sitting member with state,
chamber, district, party, official website, the names the graph may know them
by, and whether they are new in their chamber this Congress.

"New" = their first term in this chamber started on or after the current
Congress's start date (the usual start date of the newest House terms), so
members who won special elections since then count too. The file only lists
people once they are sworn in: members-elect appear after Jan 3.

Run by officeholders_refresh.py (weekly) and by hand:
    python build_hill_members.py [--out PATH ...]
The nightly rebuild ships the copy in graphfinder-clean\\webapp\\data.
"""
import argparse
import collections
import datetime as dt
import gzip
import json
import os
import re
import sys

import requests

URL = "https://unitedstates.github.io/congress-legislators/legislators-current.yaml"
UA = {"User-Agent": "hooconnex-officeholders/1.0"}
HERE = os.path.dirname(os.path.abspath(__file__))
OUTS = [os.path.join(HERE, "webapp", "data", "hill_members.json.gz"),
        r"C:\Users\johnk\graphfinder-clean\webapp\data\hill_members.json.gz"]

STATES = {
    "AL": "Alabama", "AK": "Alaska", "AZ": "Arizona", "AR": "Arkansas", "CA": "California", "CO": "Colorado",
    "CT": "Connecticut", "DE": "Delaware", "FL": "Florida", "GA": "Georgia", "HI": "Hawaii", "ID": "Idaho",
    "IL": "Illinois", "IN": "Indiana", "IA": "Iowa", "KS": "Kansas", "KY": "Kentucky", "LA": "Louisiana",
    "ME": "Maine", "MD": "Maryland", "MA": "Massachusetts", "MI": "Michigan", "MN": "Minnesota",
    "MS": "Mississippi", "MO": "Missouri", "MT": "Montana", "NE": "Nebraska", "NV": "Nevada",
    "NH": "New Hampshire", "NJ": "New Jersey", "NM": "New Mexico", "NY": "New York", "NC": "North Carolina",
    "ND": "North Dakota", "OH": "Ohio", "OK": "Oklahoma", "OR": "Oregon", "PA": "Pennsylvania",
    "RI": "Rhode Island", "SC": "South Carolina", "SD": "South Dakota", "TN": "Tennessee", "TX": "Texas",
    "UT": "Utah", "VT": "Vermont", "VA": "Virginia", "WA": "Washington", "WV": "West Virginia",
    "WI": "Wisconsin", "WY": "Wyoming", "DC": "District of Columbia", "PR": "Puerto Rico", "GU": "Guam",
    "VI": "U.S. Virgin Islands", "AS": "American Samoa", "MP": "Northern Mariana Islands",
}


def build(members):
    """members: parsed legislators-current list -> output dict."""
    last_rep_starts = collections.Counter(
        str(m["terms"][-1].get("start")) for m in members
        if m.get("terms") and m["terms"][-1].get("type") == "rep")
    congress_start = last_rep_starts.most_common(1)[0][0] if last_rep_starts else ""
    out = []
    for m in members:
        terms = m.get("terms") or []
        if not terms:
            continue
        t = terms[-1]
        kind = t.get("type")
        if kind not in ("rep", "sen") or t.get("state") not in STATES:
            continue
        nm = m.get("name") or {}
        first, last = nm.get("first", ""), nm.get("last", "")
        display = nm.get("official_full") or f"{first} {last}".strip()
        names = [display]
        plain = re.sub(r",?\s+(jr|sr|ii|iii|iv)\.?$", "", display, flags=re.I)      # "Robert F. Onder, Jr."
        plain = re.sub(r"\s+[A-Z]\.\s+", " ", plain)                                 # -> "Robert Onder"
        for alt in (f"{nm.get('nickname')} {last}" if nm.get("nickname") else "", f"{first} {last}",
                    plain, f"{first} {nm.get('middle')} {last}" if nm.get("middle") else ""):
            alt = " ".join(alt.split())
            if alt and alt not in names:
                names.append(alt)
        chamber_first = min(str(x.get("start")) for x in terms if x.get("type") == kind)
        out.append({
            "name": display, "names": names,
            "chamber": "Senate" if kind == "sen" else "House",
            "state": t["state"],
            "district": None if kind == "sen" else int(t.get("district") or 0),   # 0 = at-large
            "party": t.get("party", ""),
            "new": bool(congress_start) and chamber_first >= congress_start,
            "since": chamber_first[:7],
            "url": t.get("url") or "",
            "bioguide": (m.get("id") or {}).get("bioguide", ""),
        })
    out.sort(key=lambda x: (x["state"], not x["new"], x["chamber"] != "Senate", x["district"] or 0, x["name"]))
    return {"built": dt.date.today().isoformat(), "congress_start": congress_start,
            "states": STATES, "members": out}


def write(data, paths):
    for p in paths:
        if not os.path.isdir(os.path.dirname(p)):
            continue
        tmp = p + ".tmp"
        with gzip.open(tmp, "wt", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, separators=(",", ":"))
        os.replace(tmp, p)


def main():
    import yaml
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", action="append", help="output path (repeatable); default: repo + rebuild dirs")
    a = ap.parse_args()
    r = requests.get(URL, headers=UA, timeout=300)
    r.raise_for_status()
    data = build(yaml.load(r.content, Loader=getattr(yaml, "CSafeLoader", yaml.SafeLoader)))
    n = len(data["members"])
    if n < 500:                      # 535 seats + delegates; a short file is a bad download
        sys.exit(f"only {n} members parsed -- not writing")
    write(data, a.out or OUTS)
    new = sum(m["new"] for m in data["members"])
    print(f"hill members: {n} ({new} new since {data['congress_start']})")
    return data


if __name__ == "__main__":
    main()
