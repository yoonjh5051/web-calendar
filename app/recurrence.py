"""Bounded recurrence rules.

Rules come from uploaded files and third-party feeds and are expanded on every
visitor request, while dateutil happily walks "every second" or "every Feb 30" up
to the year 9999. Everything here exists to keep one bad rule from hanging the site.
"""
import datetime as _dt
import re
import types

import dateutil.rrule as _rrule

MIN_YEAR, MAX_YEAR = 1900, 2199

# A rule that never matches yields nothing to stop on; dateutil only gives up at
# datetime.MAXYEAR, so hand that module (and nothing else) a nearer horizon.
_rrule.datetime = types.SimpleNamespace(**{**vars(_dt), "MAXYEAR": MAX_YEAR})


def check_rule(rule: str):
    """Raise ValueError unless this is a single RRULE that is cheap enough to expand."""
    if not re.fullmatch(r"[A-Za-z0-9=;,+\-]+", rule):
        raise ValueError("unsupported characters")
    parts = {}
    for item in rule.upper().strip(";").split(";"):
        key, _, value = item.partition("=")
        if key in parts:
            raise ValueError("duplicate part")
        parts[key] = value
    if parts.get("FREQ") not in ("DAILY", "WEEKLY", "MONTHLY", "YEARLY"):
        raise ValueError("unsupported frequency")
    if int(parts.get("INTERVAL", 1)) < 1:  # 0 never advances
        raise ValueError("bad interval")
    if any("," in parts.get(k, "") for k in ("BYHOUR", "BYMINUTE", "BYSECOND")):
        raise ValueError("several times per day")
    _rrule.rrulestr(rule, dtstart=_dt.datetime(2000, 1, 1))


def build_rule(rule: str, start: _dt.datetime):
    check_rule(rule)
    if not MIN_YEAR <= start.year <= MAX_YEAR:
        raise ValueError("start out of range")
    return _rrule.rrulestr(rule, dtstart=start, forceset=True)
