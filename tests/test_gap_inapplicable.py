"""Gaps on calls where the field cannot apply (standing deadline, closed calls) are closed, not retried forever."""
import unittest

from pbdata.collect import gaps

from helpers import NOW, add_call, add_outlet, add_source, service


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


if __name__ == "__main__":
    unittest.main()
