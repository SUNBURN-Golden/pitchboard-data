import dataclasses
import json
import unittest
from unittest.mock import patch

from pbdata import facts, timeutil
from pbdata.daemon import project, questions, stages
from pbdata.model import FactInput
from helpers import add_call
from test_daemon import Env


class ConfirmedFreshnessTest(unittest.TestCase):
    def setUp(self):
        self.e = Env(now="2026-11-13T00:00:00Z")
        self.addCleanup(self.e.close)
        e = self.e
        self.call = add_call(e.svc, e.out, key="2026-12-01", status="open")
        collected = "2026-11-01T00:00:00Z"
        ev = facts.add_evidence(e.svc, e.rev, e.sid, "Deadline: December 1, 2026", "Guidelines", 1, 0, collected)
        self.input = FactInput(
            "call", self.call, "deadline.closes_on", e.sid, "stated", "verified_fact",
            collected, "rules", "t", value={"date": "2026-12-01", "tz_source": "unknown"},
            evidence_id=ev, inspected_revision_id=e.rev, source_authority="official_primary",
            verified_at=collected, verifier="rules", fresh_until="2026-11-08T00:00:00Z")
        self.fid = facts.append(e.svc, self.input, collected).fact_id

    def confirm(self, collected):
        e = self.e
        rev = e.rev
        ev = facts.add_evidence(e.svc, rev, e.sid, "Deadline: December 1, 2026", "Guidelines", 1, 0, collected)
        result = facts.append(e.svc, dataclasses.replace(
            self.input, collected_at=collected, evidence_id=ev, inspected_revision_id=rev), collected)
        self.assertEqual(result.action, "unchanged")
        self.assertEqual(result.fact_id, self.fid)

    def check_freshness(self, stale, fresh_until):
        e = self.e
        with patch.object(timeutil, "utcnow", return_value=timeutil.parse_iso(e.now)):
            project.recompute(e.svc, e.now)
        payload = json.loads(e.svc.execute("SELECT payload FROM pb_search_projection WHERE call_id=?", (self.call,)).fetchone()[0])
        view = payload["conditions"]["deadline.closes_on"]["facts"][0]
        self.assertEqual(view["stale"], stale)
        self.assertEqual(view["fresh_until"], fresh_until)
        self.assertEqual(payload["applicable_now"], "unknown" if stale else "yes")
        self.assertEqual(len(questions.answer_all(e.svc)["Q1_open_now"]), 0 if stale else 1)
        self.assertEqual(stages.s_evidence_verification(e.ctx())["verified_stale_needs_recheck"], int(stale))
        self.assertEqual(stages.s_quality_check(e.ctx())["stale_live_facts"], int(stale))
        self.assertEqual(e.svc.execute("SELECT fresh_until FROM pb_fact WHERE fact_id=?", (self.fid,)).fetchone()[0],
                         "2026-11-08T00:00:00Z")

    def test_later_confirmation_keeps_open_call_fresh(self):
        self.confirm("2026-11-12T00:00:00Z")
        self.check_freshness(False, "2026-11-19T00:00:00Z")

    def test_without_confirmation_remains_stale(self):
        self.check_freshness(True, "2026-11-08T00:00:00Z")

    def test_expired_confirmation_remains_stale(self):
        self.confirm("2026-11-04T00:00:00Z")
        self.check_freshness(True, "2026-11-11T00:00:00Z")


class ConfirmUnchangedTest(unittest.TestCase):
    def setUp(self):
        self.e = Env(now="2026-11-13T00:00:00Z")
        self.addCleanup(self.e.close)
        e = self.e
        self.call = add_call(e.svc, e.out, key="2026-12-01", status="open")
        collected = "2026-11-01T00:00:00Z"
        ev = facts.add_evidence(e.svc, e.rev, e.sid, "Deadline: December 1, 2026", "Guidelines", 1, 0, collected)
        self.input = FactInput(
            "call", self.call, "deadline.closes_on", e.sid, "stated", "verified_fact",
            collected, "rules", "t", value={"date": "2026-12-01", "tz_source": "unknown"},
            evidence_id=ev, inspected_revision_id=e.rev, source_authority="official_primary",
            verified_at=collected, verifier="rules", fresh_until="2026-11-08T00:00:00Z")
        self.fid = facts.append(e.svc, self.input, collected).fact_id

    def test_confirm_unchanged_extends_freshness_on_inspected_revision(self):
        e = self.e
        n = facts.confirm_unchanged(e.svc, e.sid, e.rev, "2026-11-12T00:00:00Z")
        self.assertEqual(n, 1)
        self.assertEqual(facts.effective_fresh_until(e.svc, self.fid), "2026-11-19T00:00:00Z")
        # Idempotent at the same timestamp
        self.assertEqual(facts.confirm_unchanged(e.svc, e.sid, e.rev, "2026-11-12T00:00:00Z"), 0)

    def test_confirm_unchanged_extends_freshness_on_previously_confirmed_revision(self):
        from helpers import add_revision
        e = self.e
        rev2 = add_revision(e.svc, e.sid, content_hash="rev2-hash", fetched_at="2026-11-04T00:00:00Z")
        ev2 = facts.add_evidence(e.svc, rev2, e.sid, "Deadline: December 1, 2026", "Guidelines", 1, 0, "2026-11-04T00:00:00Z")
        facts.append(e.svc, dataclasses.replace(
            self.input, collected_at="2026-11-04T00:00:00Z", evidence_id=ev2, inspected_revision_id=rev2),
            "2026-11-04T00:00:00Z")
        # Still stale at 2026-11-13 (fresh_until was 2026-11-11)
        self.assertEqual(facts.effective_fresh_until(e.svc, self.fid), "2026-11-11T00:00:00Z")
        # Unchanged refetch on rev2 extends freshness without re-extracting
        n = facts.confirm_unchanged(e.svc, e.sid, rev2, "2026-11-12T00:00:00Z")
        self.assertEqual(n, 1)
        self.assertEqual(facts.effective_fresh_until(e.svc, self.fid), "2026-11-19T00:00:00Z")

    def test_confirm_unchanged_skips_unverified_revision(self):
        from helpers import add_revision
        e = self.e
        other_rev = add_revision(e.svc, e.sid, content_hash="different-content", fetched_at="2026-11-10T00:00:00Z")
        n = facts.confirm_unchanged(e.svc, e.sid, other_rev, "2026-11-12T00:00:00Z")
        self.assertEqual(n, 0)
        self.assertEqual(facts.effective_fresh_until(e.svc, self.fid), "2026-11-08T00:00:00Z")

    def test_unchanged_refresh_fetch_keeps_live_call_fresh_and_clears_refresh_priority(self):
        from pbdata import db
        from pbdata.collect import collector, store
        from pbdata.collect.net import FetchResult

        svc = self.e.svc
        inf = db.connect(":memory:")
        self.addCleanup(inf.close)
        db.migrate(inf, "infra")

        t0 = "2026-11-01T00:00:00Z"
        t1 = "2026-11-12T00:00:00Z"
        url = "https://unchanged.example/contest"
        html = (
            b"<html><head><title>Fall Writing Contest</title></head><body>"
            b"<h1>Fall Writing Contest</h1>"
            b"<p>Submissions are currently open for short fiction. Deadline: December 1, 2026.</p>"
            b"<p>No entry fee. Payment is $200 per story.</p>"
            b"</body></html>"
        )

        class StaticFetcher:
            def fetch(self, target_url, **kw):
                return FetchResult(url=target_url, final_url=target_url, status=200, content_type="text/html", body=html, outcome="ok", error_class=None, requests_used=1)

        site_id = store.register_site(svc, "https://unchanged.example", "Unchanged Review", t0, target_id="t1")
        ctx0 = collector.Ctx(svc, inf, StaticFetcher(), None, {"targets": []}, "run_0", "t0", lambda: t0)
        out0 = collector.h_fetch_page(ctx0, {"url": url, "site_source_id": site_id, "depth": 1, "via": "trial"}, None)
        self.assertEqual(out0["change"], "new")

        # Verify at least one verified call fact exists and is stale by 2026-11-12
        page_sid = svc.execute("SELECT source_id FROM pb_source WHERE canonical_url=?", (url,)).fetchone()[0]
        live_facts = svc.execute(
            "SELECT fact_id, fresh_until FROM pb_fact WHERE source_id=? AND subject_type='call' AND superseded_at IS NULL "
            "AND epistemic='verified_fact' AND fresh_until IS NOT NULL",
            (page_sid,),
        ).fetchall()
        self.assertTrue(live_facts, "expected verified call facts from initial fetch")
        for f in live_facts:
            self.assertLess(facts.effective_fresh_until(svc, f["fact_id"]), t1)

        # Refresh refetch at t1 gets unchanged content and confirms those facts
        ctx1 = collector.Ctx(svc, inf, StaticFetcher(), None, {"targets": []}, "run_1", "t1", lambda: t1)
        out1 = collector.h_fetch_page(ctx1, {"url": url, "site_source_id": site_id, "depth": 1, "via": "refresh"}, None)
        self.assertEqual(out1["change"], "unchanged")
        self.assertGreaterEqual(out1.get("confirmed", 0), len(live_facts))
        for f in live_facts:
            self.assertGreater(facts.effective_fresh_until(svc, f["fact_id"]), "2026-11-18T00:00:00Z")

        # No longer prioritized as an expired live-call refresh candidate
        cands = collector.refresh_candidates(svc, t1)
        matched = [c for c in cands if c["url"] == url]
        self.assertTrue(matched)
        self.assertIsNone(matched[0]["refresh_fresh_until"])
