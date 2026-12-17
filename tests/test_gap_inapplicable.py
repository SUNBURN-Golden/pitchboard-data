"""Gaps that cannot be filled are closed, not retried forever.

Standing deadlines, closed calls, and outlet-level placeholders for call predicates once an active call exists.
"""
import unittest

from pbdata.collect import gaps
from pbdata.profiles import pitchboard as prof

from helpers import NOW, add_call, add_outlet, add_source, service

LATER = "2026-10-28T00:00:00Z"
SUPERSEDED = "n/a: superseded by call-level gap"


class InapplicableGapsTest(unittest.TestCase):
    def setUp(self):
        self.svc = service()
        self.outlet = add_outlet(self.svc)
        add_source(self.svc, outlet=self.outlet)

    def gap(self, call, pred, state="open", attempts=40):
        self.svc.execute("INSERT INTO pb_gap(gap_id,subject_type,subject_id,predicate,gap_class,state,attempts,created_at) VALUES(?,?,?,?,?,?,?,?)",
                         ("gap_%s_%s" % (call, pred), "call", call, pred, "not_extracted", state, attempts, NOW))

    def states(self):
        return {(r["subject_id"], r["predicate"]): (r["state"], r["note"]) for r in self.svc.execute("SELECT * FROM pb_gap")}

    def test_standing_deadline_gap_closed_and_not_recreated(self):
        c = add_call(self.svc, self.outlet, status="standing")
        self.gap(c, "deadline.closes_on")
        gaps.compute_gaps(self.svc, self.outlet, "t", NOW)
        gaps.compute_gaps(self.svc, self.outlet, "t", NOW)
        st = self.states()
        self.assertEqual(st[(c, "deadline.closes_on")][0], "closed_absent")
        self.assertTrue(st[(c, "deadline.closes_on")][1].startswith("n/a:"))
        self.assertEqual(st[(c, "status.declared")][0], "open")          # other fields still tracked

    def test_standing_without_prior_gap_creates_none_for_deadline(self):
        c = add_call(self.svc, self.outlet, status="standing")
        gaps.compute_gaps(self.svc, self.outlet, "t", NOW)
        self.assertNotIn((c, "deadline.closes_on"), self.states())

    def test_closed_call_gaps_closed(self):
        c = add_call(self.svc, self.outlet, status="closed")
        self.gap(c, "deadline.closes_on")
        self.gap(c, "status.declared")
        gaps.compute_gaps(self.svc, self.outlet, "t", NOW)
        self.assertEqual({v[0] for k, v in self.states().items() if k[0] == c}, {"closed_absent"})

    def test_reopens_when_call_becomes_applicable(self):
        c = add_call(self.svc, self.outlet, status="closed")
        self.gap(c, "deadline.closes_on")
        gaps.compute_gaps(self.svc, self.outlet, "t", NOW)
        self.svc.execute("UPDATE pb_call_edition SET status='open' WHERE call_id=?", (c,))
        gaps.compute_gaps(self.svc, self.outlet, "t", NOW)
        self.assertEqual(self.states()[(c, "deadline.closes_on")], ("open", ""))

    def test_real_absent_closed_gap_is_not_reopened(self):
        c = add_call(self.svc, self.outlet, status="open")
        self.gap(c, "deadline.closes_on", state="closed_absent")
        gaps.compute_gaps(self.svc, self.outlet, "t", NOW)
        self.assertEqual(self.states()[(c, "deadline.closes_on")][0], "closed_absent")


class OutletPlaceholderGapTest(unittest.TestCase):
    """Call predicates are tracked on the outlet only until an active call edition exists."""

    CALL_PREDS = ("deadline.closes_on", "status.declared")

    def setUp(self):
        self.svc = service()
        self.outlet = add_outlet(self.svc)
        add_source(self.svc, outlet=self.outlet)

    def row(self, subject, pred):
        rows = self.svc.execute("SELECT * FROM pb_gap WHERE subject_id=? AND predicate=?", (subject, pred)).fetchall()
        self.assertEqual(len(rows), 1, pred)
        return rows[0]

    def outlet_gap(self, pred, state="open", note="", attempts=40):
        self.svc.execute("INSERT INTO pb_gap(gap_id,subject_type,subject_id,predicate,gap_class,state,note,attempts,created_at) "
                         "VALUES(?,?,?,?,?,?,?,?,?)",
                         ("gap_out_%s" % pred, "outlet", self.outlet, pred, "not_extracted", state, note, attempts, NOW))

    def assert_superseded(self, pred, gap_id, resolved_at=NOW):
        row = self.row(self.outlet, pred)
        self.assertEqual(row["gap_id"], gap_id)
        self.assertEqual(row["subject_type"], "outlet")
        self.assertEqual((row["state"], row["note"], row["resolved_at"]), ("closed_absent", SUPERSEDED, resolved_at))
        self.assertTrue(row["note"].startswith(gaps.NA_PREFIX))

    def test_active_call_closes_outlet_call_predicates_and_repeat_does_not_recreate(self):
        gaps.compute_gaps(self.svc, self.outlet, "t", NOW)
        for pred in self.CALL_PREDS:
            row = self.row(self.outlet, pred)
            self.assertEqual((row["subject_type"], row["state"]), ("outlet", "open"))
        self.svc.execute("UPDATE pb_gap SET attempts=4052 WHERE subject_id=? AND predicate='deadline.closes_on'", (self.outlet,))
        self.svc.execute("UPDATE pb_gap SET attempts=2140 WHERE subject_id=? AND predicate='status.declared'", (self.outlet,))
        ids = {pred: self.row(self.outlet, pred)["gap_id"] for pred in self.CALL_PREDS}
        attempts = {pred: self.row(self.outlet, pred)["attempts"] for pred in self.CALL_PREDS}

        call = add_call(self.svc, self.outlet, status="open")
        gaps.compute_gaps(self.svc, self.outlet, "t", NOW)
        gaps.compute_gaps(self.svc, self.outlet, "t", LATER)          # must not insert a second outlet row or refresh resolved_at

        for pred in self.CALL_PREDS:
            self.assert_superseded(pred, ids[pred])
            self.assertEqual(self.row(self.outlet, pred)["attempts"], attempts[pred])
            self.assertEqual(self.row(call, pred)["subject_type"], "call")
            self.assertEqual(self.row(call, pred)["state"], "open")
        for pred, (stype, _importance) in prof.REQUIRED.items():
            if stype == "outlet":
                self.assertEqual(self.row(self.outlet, pred)["state"], "open", pred)
        self.assertEqual(self.row(self.outlet, "fee.submission")["state"], "open")

    def test_reopens_when_no_active_call_remains(self):
        gaps.compute_gaps(self.svc, self.outlet, "t", NOW)
        ids = {pred: self.row(self.outlet, pred)["gap_id"] for pred in self.CALL_PREDS}
        first = add_call(self.svc, self.outlet, key="2026-a", status="open")
        second = add_call(self.svc, self.outlet, key="2026-b", status="announced")
        gaps.compute_gaps(self.svc, self.outlet, "t", NOW)
        for pred in self.CALL_PREDS:
            self.assert_superseded(pred, ids[pred])

        self.svc.execute("UPDATE pb_call_edition SET status='closed' WHERE call_id=?", (first,))
        gaps.compute_gaps(self.svc, self.outlet, "t", LATER)
        for pred in self.CALL_PREDS:
            self.assert_superseded(pred, ids[pred])                   # one announced call is still active

        self.svc.execute("UPDATE pb_call_edition SET status='cancelled' WHERE call_id=?", (second,))
        gaps.compute_gaps(self.svc, self.outlet, "t", "2026-10-29T00:00:00Z")
        gaps.compute_gaps(self.svc, self.outlet, "t", "2026-10-30T00:00:00Z")
        for pred in self.CALL_PREDS:
            row = self.row(self.outlet, pred)
            self.assertEqual(row["gap_id"], ids[pred])
            self.assertEqual((row["state"], row["note"], row["resolved_at"], row["subject_type"]), ("open", "", None, "outlet"))
        self.assertEqual(self.row(self.outlet, "fee.submission")["state"], "open")

    def test_reopens_when_the_active_call_is_removed(self):
        gaps.compute_gaps(self.svc, self.outlet, "t", NOW)
        ids = {pred: self.row(self.outlet, pred)["gap_id"] for pred in self.CALL_PREDS}
        call = add_call(self.svc, self.outlet, status="extended")
        gaps.compute_gaps(self.svc, self.outlet, "t", NOW)
        for pred in self.CALL_PREDS:
            self.assert_superseded(pred, ids[pred])
        self.svc.execute("DELETE FROM pb_call_edition WHERE call_id=?", (call,))
        gaps.compute_gaps(self.svc, self.outlet, "t", LATER)
        for pred in self.CALL_PREDS:
            row = self.row(self.outlet, pred)
            self.assertEqual((row["gap_id"], row["state"], row["note"], row["resolved_at"]), (ids[pred], "open", "", None))

    def test_genuine_closed_absent_outlet_gap_is_not_reopened(self):
        self.outlet_gap("deadline.closes_on", state="closed_absent", note="absent after inspection", attempts=40)
        self.outlet_gap("status.declared", state="closed_absent", note="", attempts=7)
        gaps.compute_gaps(self.svc, self.outlet, "t", NOW)             # no active call: n/a rows would reopen; these must not
        call = add_call(self.svc, self.outlet, status="open")
        gaps.compute_gaps(self.svc, self.outlet, "t", NOW)             # active call must not rewrite a genuine close into an n/a note
        self.svc.execute("UPDATE pb_call_edition SET status='archived' WHERE call_id=?", (call,))
        gaps.compute_gaps(self.svc, self.outlet, "t", LATER)
        gaps.compute_gaps(self.svc, self.outlet, "t", LATER)
        deadline = self.row(self.outlet, "deadline.closes_on")
        status = self.row(self.outlet, "status.declared")
        self.assertEqual((deadline["state"], deadline["note"], deadline["attempts"], deadline["resolved_at"]),
                         ("closed_absent", "absent after inspection", 40, None))
        self.assertEqual((status["state"], status["note"], status["attempts"], status["resolved_at"]),
                         ("closed_absent", "", 7, None))
        self.assertFalse((deadline["note"] or "").startswith(gaps.NA_PREFIX))
        self.assertFalse((status["note"] or "").startswith(gaps.NA_PREFIX))

    def test_standing_call_closes_outlet_placeholders_for_both_call_predicates(self):
        gaps.compute_gaps(self.svc, self.outlet, "t", NOW)
        ids = {pred: self.row(self.outlet, pred)["gap_id"] for pred in self.CALL_PREDS}
        call = add_call(self.svc, self.outlet, status="standing")
        gaps.compute_gaps(self.svc, self.outlet, "t", NOW)
        gaps.compute_gaps(self.svc, self.outlet, "t", LATER)
        for pred in self.CALL_PREDS:
            self.assert_superseded(pred, ids[pred])
        self.assertEqual(self.svc.execute("SELECT 1 FROM pb_gap WHERE subject_id=? AND predicate='deadline.closes_on'", (call,)).fetchone(), None)
        self.assertEqual(self.row(call, "status.declared")["state"], "open")
        self.svc.execute("UPDATE pb_call_edition SET status='open' WHERE call_id=?", (call,))
        gaps.compute_gaps(self.svc, self.outlet, "t", LATER)
        for pred in self.CALL_PREDS:
            self.assert_superseded(pred, ids[pred])                   # still an active call: placeholder stays closed
        self.assertEqual(self.row(call, "deadline.closes_on")["state"], "open")
        self.assertEqual(self.row(call, "status.declared")["state"], "open")

    def test_candidate_call_does_not_retire_the_outlet_placeholder(self):
        gaps.compute_gaps(self.svc, self.outlet, "t", NOW)
        ids = {pred: self.row(self.outlet, pred)["gap_id"] for pred in self.CALL_PREDS}
        add_call(self.svc, self.outlet, status="candidate")
        gaps.compute_gaps(self.svc, self.outlet, "t", NOW)
        gaps.compute_gaps(self.svc, self.outlet, "t", LATER)
        for pred in self.CALL_PREDS:
            row = self.row(self.outlet, pred)
            self.assertEqual((row["gap_id"], row["state"], row["note"], row["resolved_at"]), (ids[pred], "open", "", None))
        self.assertEqual(self.svc.execute("SELECT count(*) FROM pb_gap WHERE subject_type='call'").fetchone()[0], 0)

    def test_filled_outlet_placeholder_is_left_filled(self):
        self.outlet_gap("deadline.closes_on", state="filled", note="stated on the outlet")
        add_call(self.svc, self.outlet, status="open")
        gaps.compute_gaps(self.svc, self.outlet, "t", NOW)
        row = self.row(self.outlet, "deadline.closes_on")
        self.assertEqual((row["state"], row["note"]), ("filled", "stated on the outlet"))


if __name__ == "__main__":
    unittest.main()
