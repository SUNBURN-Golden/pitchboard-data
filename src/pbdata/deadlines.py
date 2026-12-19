"""Read the conservative closing bound of a call without resolving evidence conflicts."""
from __future__ import annotations

import datetime as dt
import json
from dataclasses import dataclass
from typing import Optional

from . import timeutil


def deadline_bounds(v: dict):
    tz = v.get("tz_source", "unknown")
    off = v.get("utc_offset_hours")
    if tz == "explicit" and off is None:
        tz = "unknown"
    return timeutil.deadline_interval(v["date"], tz, off, v.get("time"))


@dataclass(frozen=True)
class Closing:
    value: dict
    latest: dt.datetime
    url: Optional[str] = None


def resolve(rows, edition_key) -> Optional[Closing]:
    """Choose by latest possible UTC instant, including same-date time zone disputes.

    An edition key is a legacy hint only when there are no deadline facts. A
    withdrawal is itself a live fact, and does not negate a different source.
    """
    if not rows:
        try:
            timeutil.parse_date(edition_key)
        except ValueError:
            return None
        value = {"date": edition_key}
        return Closing(value, deadline_bounds(value)[1])
    stated = (Closing(r["value"], deadline_bounds(r["value"])[1], r.get("url"))
              for r in rows if r["value_state"] == "stated" and (r["value"] or {}).get("date"))
    return max(stated, key=lambda c: c.latest, default=None)


def for_call(svc, call) -> Optional[Closing]:
    rows = svc.execute(
        "SELECT f.value_json, f.value_state, s.canonical_url FROM pb_fact f "
        "LEFT JOIN pb_source s ON s.source_id=f.source_id WHERE f.subject_id=? "
        "AND f.predicate='deadline.closes_on' AND f.superseded_at IS NULL ORDER BY f.recorded_at DESC, f.rowid DESC",
        (call["call_id"],))
    return resolve([{"value_state": r["value_state"], "value": json.loads(r["value_json"]) if r["value_json"] else None,
                     "url": r["canonical_url"]} for r in rows], call["edition_key"])
