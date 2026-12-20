"""Categorize raw relation strings into ~25 semantic categories. Shared by scoring + analysis."""
import re

# Not a strict enum of every legitimate relation_type -- that would require
# enumerating every valid value across all ~42 harvester agents, which isn't
# safe to do without risking false-rejecting something real. Instead this
# targets the two SPECIFIC bug patterns already found and fixed this session
# (2026-08-29/31): FEC embedded the dollar amount into relation_type
# ("DONATION ($250)"), IRS_990 wrote non-normalized "POSITION (<role>)" text.
# Both silently broke categorize()'s exact-match logic and went unnoticed for
# months. New/touched harvesters should call validate_relation_type() before
# INSERT and log (not necessarily block) anything flagged -- as of 2026-08-31
# no harvester does yet (none currently imports webapp/ code; the fleet has
# no established cross-repo import pattern to hang this on). The one live
# consumer today is audit_relation_types.py (repo root), which applies it
# retroactively to already-harvested data as a periodic check.
_RT_HAS_DIGIT = re.compile(r"\d")
_RT_HAS_PAREN_TEXT = re.compile(r"\([^)]{2,}\)")


def validate_relation_type(rt):
    """Shape-check a relation_type string before it's written to the DB.
    Returns (is_clean, reasons) -- reasons is a list of short strings
    explaining what looked suspicious, empty if clean. Never raises; callers
    decide whether to log-and-continue or reject, this only flags."""
    reasons = []
    if not rt:
        return False, ["empty/None"]
    if _RT_HAS_DIGIT.search(rt):
        reasons.append("contains digit (amount/date/ID baked in? relation_type should be a constant)")
    if _RT_HAS_PAREN_TEXT.search(rt):
        reasons.append("parenthesized free text (role/detail baked in? should be its own field, not the relation_type)")
    return (len(reasons) == 0), reasons


def categorize(rt):
    r = (rt or "").upper().strip()
    # Same-entity markers — NOT relationships (should merge nodes)
    if r in ("ALIAS", "FORMER_NAME", "IDENTITY", "CROSS_REFERENCED"):
        return "SAME_ENTITY"
    # Wikidata time-overlap edges (pass through directly)
    # FEC structure and money flows (fec_structure_backfill.py and the FEC PAC
    # / spending harvest, 2026-10-03). A candidate runs their committees;
    # PAC-to-candidate money and committee transfers are donation-strength;
    # a committee paying a vendor is an actual business relationship.
    # (INDEPENDENT_EXPENDITURE_AGAINST is dropped in build_scored_edges --
    # an attack ad isn't a connection.)
    if r in ("CANDIDATE_COMMITTEE", "LEADERSHIP_PAC"):
        return "CO_EXECUTIVE"
    if r in ("PAC_CONTRIBUTION", "INDEPENDENT_EXPENDITURE_FOR", "COMMITTEE_TRANSFER"):
        return "DONATION"
    if r == "PAC_SPONSOR":
        return "MEMBERSHIP"
    if r == "PAID_VENDOR":
        return "FINANCIAL"
    # AI / neocloud financing web (load_ai_financing.py, 2026-10-15) and Form D
    # sales-compensation recipients: money, credit or a contract between the
    # two parties
    if r in ("INVESTED_IN", "LENT_TO", "ARRANGED_FINANCING_FOR", "COMPUTE_CUSTOMER_OF",
             "LEASES_FROM", "BACKSTOPS", "CHIP_CUSTOMER_OF", "WARRANT_TO", "ACQUIRED_BY",
             "PLACEMENT_AGENT_FOR", "SPV_INVESTS_IN"):
        return "FINANCIAL"
    # 10-K major customers (10%+ of revenue) and sole/key suppliers
    # (tenk_customers.py, 2026-11-28): a disclosed commercial dependency
    if r == "SUPPLIES":
        return "FINANCIAL"
    if r == "SAME_ORG_OVERLAP":
        return "SAME_ORG_OVERLAP"
    if r == "SAME_SCHOOL_OVERLAP":
        return "SAME_SCHOOL_OVERLAP"
    if r == "SCHOOL_AFFILIATION":
        return "SCHOOL_AFFILIATION"
    if r == "ORG_AFFILIATION":
        return "ORG_AFFILIATION"
    if r in ("CO_INVENTOR", "CO_INVENTOR_WITH"):
        return "CO_INVENTOR"
    if r == "PATENT_ASSIGNED_TO":
        return "PATENT_ASSIGNED_TO"
    # Wikidata media backfill (wikidata_media_backfill.py): credits on the same
    # film/show/book. Checked before the DIRECTOR* board-seat prefix below.
    if r in ("CAST_IN", "DIRECTED", "PRODUCED", "WROTE_SCREENPLAY", "AUTHORED"):
        return "CREATIVE_COLLAB"
    if r == "AWARD_RECEIVED":
        return "AWARD"
    # Person-to-person ties read from news articles by gdelt_haiku_classify.py
    # (2026-10-12): co-stars are a credit-sharing tie; colleagues/teammates/
    # running mates who worked together are an employment-strength tie.
    if r == "CO_STAR":
        return "CREATIVE_COLLAB"
    if r == "WORKED_WITH":
        return "EMPLOYMENT"
    # Must precede the "PARTNER" substring check below (executive titles like
    # MANAGING_PARTNER), which otherwise swallows it -- it's listed under
    # FRIEND further down but was unreachable (found 2026-09-28).
    if r == "ROMANTIC_PARTNER":
        return "FRIEND"
    # Self-reported by the app's authenticated user via "Check My Contacts" -> "Add Me"
    if r == "SELF_ATTESTED_CONTACT":
        return "SELF_ATTESTED"
    # Self-reported via "Check My Contacts" -> "Check My LinkedIn Connections" -> "Add Me"
    if r == "LINKEDIN_CONNECTION":
        return "LINKEDIN"
    # SEC co-directorship (all DIRECTOR(...) title variants + board roles)
    if r.startswith("DIRECTOR") or r in (
        "CO_DIRECTOR", "INDEPENDENT_DIRECTOR", "NON-EXECUTIVE_DIRECTOR",
        "LEAD_DIRECTOR", "BOARD_OF_DIRECTORS", "BOARD_MEMBER", "BOARD",
        "BOARD_CHAIR", "BOARD_MEMBER_OF", "LEAD_INDEPENDENT_DIRECTOR",
        "CHAIRMAN_OF_THE_BOARD", "CHAIRMAN_(BOARD_OF_DIRECTORS)",
    ):
        return "CO_DIRECTOR"
    # SEC co-officership (all OFFICER(...) title variants)
    if r.startswith("OFFICER") or r == "CO_OFFICER":
        return "CO_OFFICER"
    # Other executive titles -> co-executive (same-company colleague)
    if r in ("POSITION", "CHIEF_FINANCIAL_OFFICER", "CHIEF_EXECUTIVE_OFFICER",
             "CHIEF_OPERATING_OFFICER", "CHIEF_ACCOUNTING_OFFICER",
             "CHIEF_INVESTMENT_OFFICER", "CHIEF_TECHNOLOGY_OFFICER",
             "CHIEF_INFORMATION_OFFICER", "CHIEF_ADMINISTRATIVE_OFFICER",
             "EXECUTIVE_OFFICER", "EXECUTIVE_DIRECTOR", "EXECUTIVE_CHAIRMAN",
             "MANAGING_PARTNER", "GENERAL_PARTNER", "FOUNDING_PARTNER",
             "CO_FOUNDER", "CO-FOUNDER", "FOUNDING_MEMBER"):
        return "CO_EXECUTIVE"
    if any(k in r for k in (
        "CEO", "CFO", "COO", "CIO", "CTO", "PRESIDENT", "CHAIRMAN", "CHAIR",
        "VICE_PRESIDENT", "EXECUTIVE", "SVP", "EVP", " VP", "TREASURER",
        "SECRETARY", "GENERAL_COUNSEL", "COMPTROLLER", "CONTROLLER",
        "MANAGING_DIRECTOR", "PRINCIPAL", "PARTNER", "FOUNDER", "OWNER",
        "PROVOST", "CHANCELLOR", "DEAN", "REGENT", "OVERSEER",
    )):
        return "CO_EXECUTIVE"
    # Political donations
    if r in ("DONATION", "FUNDRAISING", "BUNDLER", "MAJOR_CONTRIBUTOR", "CONTRIBUTOR"):
        return "DONATION"
    # Epstein document co-occurrence (the low-quality "transaction" guesses)
    if r == "TRANSACTED_WITH":
        return "CO_OCCURS_DOC"
    # GDELT news co-mention
    if r == "MENTIONED_WITH":
        return "NEWS_COMENTION"
    # Direct communication records (calls/emails)
    if r == "COMMUNICATED_WITH":
        return "COMMUNICATED"
    # Family ties
    if r in ("FAMILY", "SPOUSE"):
        return "FAMILY"
    # Friendship (explicitly labeled)
    if r in (
        "FRIEND", "CLOSE_FRIEND", "LONGTIME_FRIEND", "GOOD_FRIEND",
        "PERSONAL_FRIEND", "OLD_FRIEND", "CHILDHOOD_FRIEND", "A_FRIEND",
        "BOYFRIEND", "GIRLFRIEND", "ROMANTIC_PARTNER", "CLOSEST_FRIEND",
        "INTIMATE_FRIEND", "DEAR_FRIEND", "WEALTHY_FRIEND",
    ):
        return "FRIEND"
    # Shared education
    if r in ("EDUCATION", "ALMA_MATER", "ALUMNI", "ALUMNI_OF", "EDUCATED_AT"):
        return "EDUCATION"
    # Shared org membership / affiliation
    if r in ("MEMBERSHIP", "MEMBER", "MEMBER_OF", "AFFILIATED_WITH",
             "ASSOCIATED_WITH", "FOUNDING_MEMBER"):
        return "MEMBERSHIP"
    # Advisory roles
    if r in ("TRUSTEE", "ADVISORY_BOARD_MEMBER", "ADVISORY_BOARD", "ADVISOR",
             "ADVISER", "SENIOR_ADVISOR", "SENIOR_ADVISER", "ADVISORY_COUNCIL_MEMBER"):
        return "ADVISORY"
    # Direct employment
    if r in ("EMPLOYER", "EMPLOYEE", "EMPLOYED_BY", "PROFESSIONAL", "INVENTOR_AT"):
        return "EMPLOYMENT"
    # Financial flows (non-donation)
    if r in ("PAID_BY", "GRANTED_TO", "LP_COMMITMENT", "INVESTOR"):
        return "FINANCIAL"
    # Travel / in-person meeting
    if r in ("TRAVELED_TO", "MET_WITH"):
        return "TRAVEL_MET"
    # Served in same body (governors/judges/justices — current officeholders)
    if r in ("FELLOW_GOVERNOR", "FELLOW_JUDGE", "FELLOW_JUSTICE"):
        return "FELLOW_OFFICEHOLDER"
    # Members of Congress scored by shared committees, party, bills etc.
    # (congress_ties.py, 2026-11-18); the pair's own probability is used
    if r in ("CONGRESS_COLLEAGUE", "CONGRESS_WEAK_TIE"):
        return r
    # Held a public office (connects person to office/role)
    if r in ("MEMBER_OF_CONGRESS", "SENATOR", "GOVERNOR", "REPRESENTATIVE",
             "STATE_SENATOR", "STATE_REPRESENTATIVE", "MAYOR", "ATTORNEY_GENERAL",
             "LIEUTENANT_GOVERNOR", "JUSTICE", "JUDGE", "APPELLATE_JUDGE",
             "ASSOCIATE_JUSTICE", "PRESIDENT_OF_THE_UNITED_STATES", "COMMISSIONER",
             "SECRETARY_OF_STATE", "AMBASSADOR",
             "FEDERAL_OFFICIAL"):   # officeholders_refresh.py: cabinet and senior federal posts
        return "PUBLIC_OFFICE"
    # Lobbying relationship
    if r in ("LOBBYING", "LOBBYIST"):
        return "LOBBYING"
    # SEC insider/ownership signals
    if r in ("INSIDER", "TEN_PERCENT_OWNER", "FILER", "HELD", "CONTROLLED_BY"):
        return "SEC_INSIDER"
    # Political/personal staff relationships (works-for)
    if any(k in r for k in ("STAFF", "AIDE", "CHIEF_OF_STAFF", "CAMPAIGN",
                            "LEGISLATIVE", "PRESS_SECRETARY", "SCHEDULER",
                            "SPEECHWRITER", "COUNSELOR", "INTERN")):
        return "STAFF_AIDE"
    # Weak social ties
    if r in ("MENTOR", "MENTEE", "NEIGHBOR", "ACQUAINTANCE", "COLLEAGUE",
             "ROOMMATE", "CLASSMATE", "COLLEGE_ROOMMATE", "PARTY_HOST"):
        return "WEAK_SOCIAL"
    # Academic / faculty roles -> employment at the institution
    if any(k in r for k in ("PROFESSOR", "FACULTY", "LECTURER", "INSTRUCTOR",
                            "SCHOLAR_IN_RESIDENCE", "FELLOW_IN_RESIDENCE",
                            "RESEARCHER", "POSTDOC")):
        return "EMPLOYMENT"
    # Law clerk / clerk / counsel / attorney -> employment (works at/for)
    if any(k in r for k in ("LAW_CLERK", "CLERK", "COUNSEL", "ATTORNEY",
                            "ASSOCIATE", "CONSULTANT")):
        return "EMPLOYMENT"
    # Board / trustee / advisory committee variants -> advisory
    if any(k in r for k in ("TRUSTEE", "BOARD_OF_TRUSTEES", "BOARD_OF_ADVISORS",
                            "BOARD_OF_GOVERNORS", "BOARD_OF_VISITORS", "ADVISORY_BOARD",
                            "ADVISOR", "ADVISER", "BOARD_OF_OVERSEERS")):
        return "ADVISORY"
    # Fellow / senior fellow at an institution -> membership/affiliation
    if "FELLOW" in r or r in ("SENIOR_FELLOW", "RESIDENT_FELLOW"):
        return "MEMBERSHIP"
    # Generic committee / council / membership roles -> membership
    if any(k in r for k in ("COMMITTEE_MEMBER", "COUNCIL_MEMBER", "MEMBER", "DELEGATE",
                            "RANKING_MEMBER", "COMMITTEE", "COUNCIL", "DELEGATION")):
        return "MEMBERSHIP"
    # Legislative co-sponsorship -> a working relationship
    if r in ("CO-SPONSOR", "CO_SPONSOR", "COSPONSOR", "BILL_COSPONSOR"):
        return "MEMBERSHIP"
    # Candidates / political roles connecting a person to office
    if any(k in r for k in ("CANDIDATE", "NOMINEE", "PARLIAMENTARY")):
        return "PUBLIC_OFFICE"
    return "OTHER"
