"""Gap finder: missing required fields become tracked gaps, classed not_extracted / absent_in_source / inaccessible / conflict.
Never AI-fills; a gap only closes with a stated/explicit fact + evidence, or an honest 'absent' after inspection."""
from __future__ import annotations

import json
import sqlite3
from typing import Dict, List, Optional

from .. import facts, timeutil
from ..db import transaction
from ..ids import new_id
from ..model import FactInput, ValidationError
from ..profiles import pitchboard as prof

DENIAL = ("login_wall", "challenge", "denied_robots", "denied_http", "needs_render", "blocked_network")


def _live(svc, subject_id, predicate):
    return svc.execute("SELECT * FROM pb_fact WHERE subject_id=? AND predicate=? AND superseded_at IS NULL", (subject_id, predicate)).fetchall()


def site_pages(svc, outlet_id: str):
    return svc.execute(
        "SELECT r.* FROM pb_raw_ref r JOIN pb_source s ON s.source_id=r.source_id WHERE s.owner_outlet_id=? AND r.kind IN ('html','pdf','image') "
        "AND r.rowid IN (SELECT max(rowid) FROM pb_raw_ref GROUP BY url)", (outlet_id,)).fetchall()


def inspected_twin(svc: sqlite3.Connection, page) -> Optional[str]:
    """Raw whose labels/cues describe this page, when the page's own raw row carries none.

    An unchanged refetch stores no labels or extractions (the executor extracts only changed content), so the newest
    row of a stable page is unlabeled and used to read as "never inspected" -> every gap on its site stayed
    not_extracted forever (12-08: 2,257 of 5,138 latest ok pages; not_extracted gaps 350 -> 426 in four days while
    resolution stayed flat). The earlier row of the same source and identical text, extracted by the same executor
    version and labeled by the current labeler, holds exactly what a re-extraction would produce."""
    if page["change_state"] != "unchanged" or not page["text_hash"]:
        return None
    if svc.execute("SELECT 1 FROM pb_label WHERE raw_id=? LIMIT 1", (page["raw_id"],)).fetchone():
        return None
    twin = svc.execute(
        "SELECT p.raw_id FROM pb_raw_ref p WHERE p.source_id=? AND p.text_hash=? AND p.outcome='ok' AND p.extractor_version IS ? "
        "AND p.rowid<(SELECT rowid FROM pb_raw_ref WHERE raw_id=?) "
        "AND EXISTS (SELECT 1 FROM pb_label l WHERE l.raw_id=p.raw_id AND l.labeler_version=?) ORDER BY p.rowid DESC LIMIT 1",
        (page["source_id"], page["text_hash"], page["extractor_version"], page["raw_id"], prof.LABELER_VERSION)).fetchone()
    return twin[0] if twin else None


DEAD_STATUS = ("closed", "cancelled", "superseded", "archived")
# Same set compute_gaps uses when it moves call-level predicates onto the call. Any other status keeps the outlet placeholder.
ACTIVE_STATUS = ("announced", "open", "extended", "standing")
NA_PREFIX = "n/a:"
_SUPERSEDED_NOTE = "%s superseded by call-level gap" % NA_PREFIX


def retire_inapplicable(svc: sqlite3.Connection, outlet_id: str, now: str) -> int:
    """Close open gaps that can never be filled because the field does not apply, and re-open them if that changes.

    A standing call has no deadline and a closed/cancelled/superseded/archived call is not worth completing, yet their
    gaps stayed open and kept being re-queued by gap_fill (12-13: 16 such gaps carried 6,651 attempts; one standing
    call's deadline gap was tried 2,871 times). Closed here as 'closed_absent' with an n/a note; a status change back
    to an applicable state re-opens the gap.

    Call-level predicates live on the outlet only as a placeholder while it has no active call. Once a call is active,
    compute_gaps tracks them on the call and stops visiting ('outlet', outlet_id), so the placeholder stayed open and
    gap_fill retried it forever (12-18: 26 such gaps, 10,780 of 29,095 attempts, on outlets that already had active
    editions). Closed the same way. It re-opens only when the outlet again has no active call, and only if the note
    still starts with the n/a prefix. A genuine closed_absent gap does not."""
    n = 0
    call_preds = {pred for pred, (stype, _importance) in prof.REQUIRED.items() if stype == "call"}
    with transaction(svc):
        for c in svc.execute("SELECT call_id, status FROM pb_call_edition WHERE outlet_id=?", (outlet_id,)).fetchall():
            na_preds = None
            if c["status"] in DEAD_STATUS:
                na_preds = set(prof.REQUIRED)
            elif c["status"] == "standing":
                na_preds = {"deadline.closes_on"}
            for g in svc.execute("SELECT gap_id, predicate, state, note FROM pb_gap WHERE subject_id=?", (c["call_id"],)).fetchall():
                if na_preds is not None and g["predicate"] in na_preds:
                    if g["state"] == "open":
                        svc.execute("UPDATE pb_gap SET state='closed_absent', resolved_at=?, note=? WHERE gap_id=?",
                                    (now, "%s %s call" % (NA_PREFIX, c["status"]), g["gap_id"]))
                        n += 1
                elif g["state"] == "closed_absent" and (g["note"] or "").startswith(NA_PREFIX):
                    svc.execute("UPDATE pb_gap SET state='open', resolved_at=NULL, note='' WHERE gap_id=?", (g["gap_id"],))
        active = svc.execute(
            "SELECT 1 FROM pb_call_edition WHERE outlet_id=? AND status IN (%s) LIMIT 1" % ",".join("'%s'" % s for s in ACTIVE_STATUS),
            (outlet_id,)).fetchone()
        for g in svc.execute("SELECT gap_id, predicate, state, note FROM pb_gap WHERE subject_type='outlet' AND subject_id=?", (outlet_id,)).fetchall():
            if g["predicate"] not in call_preds:
                continue            # fee.submission and the other outlet predicates stay tracked on the outlet
            if active is not None and g["state"] == "open":
                svc.execute("UPDATE pb_gap SET state='closed_absent', resolved_at=?, note=? WHERE gap_id=?",
                            (now, _SUPERSEDED_NOTE, g["gap_id"]))
                n += 1
            elif active is None and g["state"] == "closed_absent" and (g["note"] or "").startswith(NA_PREFIX):
                svc.execute("UPDATE pb_gap SET state='open', resolved_at=NULL, note='' WHERE gap_id=?", (g["gap_id"],))
    return n


def compute_gaps(svc: sqlite3.Connection, outlet_id: str, target_id: str, now: str) -> Dict[str, int]:
    counts = {"open": 0, "filled": 0, "closed_absent": 0, "blocked": 0}
    retire_inapplicable(svc, outlet_id, now)
    pages = site_pages(svc, outlet_id)
    ok_pages = [p for p in pages if p["outcome"] == "ok"]
    denied = [p for p in pages if p["outcome"] in DENIAL]
    relevant_ok = []
    inspected_raw_ids = []          # raws whose cues count: the page's own row, or the identical-content row that was extracted
    for p in ok_pages:
        twin = inspected_twin(svc, p)
        labs = {l["label"]: l for l in svc.execute("SELECT * FROM pb_label WHERE raw_id=?", (twin or p["raw_id"],))}
        if ("rules" in labs) or ("recruitment" in labs and labs["recruitment"]["status"] not in ("stale_prior_year", "results_not_call", "past_deadline", "not_writing_call")):
            relevant_ok.append(p)
            inspected_raw_ids.append(twin or p["raw_id"])
    calls = svc.execute("SELECT call_id FROM pb_call_edition WHERE outlet_id=? AND status IN (%s)" % ",".join("'%s'" % s for s in ACTIVE_STATUS),
                        (outlet_id,)).fetchall()
    standing = {r[0] for r in svc.execute("SELECT call_id FROM pb_call_edition WHERE outlet_id=? AND status='standing'", (outlet_id,))}
    for pred, (stype, importance) in prof.REQUIRED.items():
        if stype == "call":
            subjects = [("call", c["call_id"]) for c in calls] or [("outlet", outlet_id)]
        else:
            subjects = [("outlet", outlet_id)]
        for st, sid in subjects:
            if pred == "deadline.closes_on" and st == "call" and sid in standing:
                continue            # a standing call has no deadline to find
            live = _live(svc, sid, pred)
            good = [f for f in live if f["value_state"] in ("stated", "explicitly_none")]
            gap = svc.execute("SELECT * FROM pb_gap WHERE subject_id=? AND predicate=? AND scope_ref='unspecified'", (sid, pred)).fetchone()
            # A stated value can itself be disputed. Only the review decision
            # clears the conflict, since links on the facts are immutable.
            conflict = any(f["conflict_group_id"] and svc.execute(
                "SELECT 1 FROM pb_conflict_group WHERE group_id=? AND resolved_at IS NULL",
                (f["conflict_group_id"],)).fetchone() for f in live)
            if conflict:
                cls = "conflict"
            elif good:
                if gap and gap["state"] != "filled":
                    with transaction(svc):
                        svc.execute("UPDATE pb_gap SET state='filled', filled_fact_id=?, filled_evidence_id=?, resolved_at=? WHERE gap_id=?",
                                    (good[0]["fact_id"], good[0]["evidence_id"], now, gap["gap_id"]))
                counts["filled"] += 1 if gap and gap["state"] != "filled" else 0
                continue
            else:
                raw_ids = inspected_raw_ids
                cue = False
                if raw_ids:
                    q = ",".join("?" * len(raw_ids))
                    rows = svc.execute("SELECT excerpt FROM pb_extraction WHERE field='signal.cue' AND json_extract(value_json,'$.for')=? AND raw_id IN (%s)" % q,
                                       [pred] + raw_ids).fetchall()
                    # 12-17: a stored cue only counts if the current cue rule would still raise it. EXTRACTOR_VERSION was not
                    # bumped when cues were tightened (12-06) or made region-specific (12-17), so unchanged pages kept cues
                    # from older, noisier rules and eligibility.region stayed not_extracted -> never classified (empty).
                    if pred == "eligibility.region":
                        cue = any(cue_still_raised(pred, r["excerpt"]) for r in rows) or region_mentioned(svc, raw_ids)
                    else:
                        cue = bool(rows)
                if cue:
                    cls = "not_extracted"
                elif relevant_ok:
                    cls = "absent_in_source" if len(relevant_ok) >= 1 else "not_extracted"
                elif denied and not ok_pages:
                    cls = "inaccessible"
                else:
                    cls = "not_extracted"
            if cls == "absent_in_source" and relevant_ok:
                _record_absence(svc, st, sid, pred, relevant_ok[0], now)
            with transaction(svc):
                if gap is None:
                    svc.execute("INSERT INTO pb_gap(gap_id,subject_type,subject_id,target_id,predicate,gap_class,state,importance,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
                                (new_id("gap", int(timeutil.parse_iso(now).timestamp() * 1000)), st, sid, target_id, pred, cls, "open", importance, now))
                elif gap["state"] == "filled" or (gap["state"] == "closed_absent" and conflict):
                    # The old fill may have been withdrawn or challenged since the previous inspection.
                    svc.execute("UPDATE pb_gap SET gap_class=?, state='open', filled_fact_id=NULL, filled_evidence_id=NULL, "
                                "resolved_at=NULL WHERE gap_id=?", (cls, gap["gap_id"]))
                elif gap["state"] in ("open", "blocked", "closed_absent"):
                    svc.execute("UPDATE pb_gap SET gap_class=? WHERE gap_id=?", (cls, gap["gap_id"]))
            if cls == "inaccessible":
                with transaction(svc):
                    svc.execute("UPDATE pb_gap SET state='blocked', note='access denied/login/needs render: not retried, never bypassed' WHERE subject_id=? AND predicate=? AND state='open'", (sid, pred))
            counts["open"] += 1
    return counts


def region_mentioned(svc: sqlite3.Connection, raw_ids: List[str]) -> bool:
    """Region wording kept in any stored excerpt of the inspected pages (an eligibility.statement, or a cue stored for
    another field) still counts as a region cue. SIADAFF stores "외국인 참가자는 추후 ... 접수 가능할 예정" as a fee cue, so the
    page does talk about who may enter and must not be recorded as 'not stated'."""
    if not raw_ids:
        return False
    q = ",".join("?" * len(raw_ids))
    rx = prof.FIELD_CUES["eligibility.region"]
    return any(rx.search(r["excerpt"] or "") for r in
               svc.execute("SELECT excerpt FROM pb_extraction WHERE raw_id IN (%s) AND (field != 'signal.cue' OR json_extract(value_json,'$.for') IS NOT 'eligibility.region')" % q,
                           list(raw_ids)))


def cue_still_raised(pred: str, excerpt: str) -> bool:
    """A stored signal.cue counts only when the current FIELD_CUES rule for that predicate matches its stored excerpt
    (the excerpt is the cue's segment, or a window around the match)."""
    rx = prof.FIELD_CUES.get(pred)
    return rx is None or bool(rx.search(excerpt or ""))


def _record_absence(svc, st, sid, pred, raw, now) -> None:
    """Persist 'not stated in inspected scope' as an explicit, evidence-less-by-design fact tied to the inspected revision."""
    rev = svc.execute("SELECT revision_id FROM pb_source_revision WHERE source_id=? AND content_hash=?", (raw["source_id"], raw["text_hash"])).fetchone()
    if rev is None:
        return
    if svc.execute("SELECT 1 FROM pb_fact WHERE subject_id=? AND predicate=? AND superseded_at IS NULL", (sid, pred)).fetchone():
        return          # already known, or already recorded as absent for this source: rerun stays idempotent
    try:
        facts.append(svc, FactInput(st, sid, pred, raw["source_id"], "not_stated_in_inspected_scope", "source_claim", now, "rules", prof.EXTRACTOR_VERSION,
                                    inspected_revision_id=rev["revision_id"], source_authority="official_primary"), now)
    except ValidationError:
        pass


def close_absent(svc: sqlite3.Connection, max_attempts: int, now: str) -> int:
    """After bounded attempts a gap classed absent_in_source is closed (honestly: the source does not state it)."""
    with transaction(svc):
        c = svc.execute("UPDATE pb_gap SET state='closed_absent', resolved_at=? WHERE state='open' AND gap_class='absent_in_source' AND attempts>=?", (now, max_attempts))
        b = svc.execute("UPDATE pb_gap SET state='blocked', note='attempts exhausted: needs rule or human review' WHERE state='open' AND gap_class IN ('not_extracted','conflict') AND attempts>=?", (max_attempts,))
    return c.rowcount + b.rowcount
