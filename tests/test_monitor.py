import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from helpers import NOW, add_call, add_outlet, add_revision, add_source
from pbdata import db, facts
from pbdata.collect import cli, monitor, scheduler
from pbdata.model import FactInput


class MonitorTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir="/tmp")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        for name in ("service_db", "infra_db", "exports"):
            (self.root / name).mkdir()
        self.exports = self.root / "exports"
        self.svc = db.open_service(self.root / "service_db/pitchboard_kg.sqlite3")
        self.inf = db.open_infra(self.root / "infra_db/infra.sqlite3")
        self.addCleanup(self.svc.close)
        self.addCleanup(self.inf.close)

    def test_report_with_active_wal(self):
        scheduler.enqueue(self.inf, "fetch_page", "backfill", {}, "a", 1, NOW)
        scheduler.enqueue(self.inf, "evaluate", "discovery", {}, "b", 2, NOW)
        scheduler.fail(self.inf, scheduler.lease_next(self.inf, NOW, ["discovery"]), "failed", NOW, retryable=False)
        outlet = add_outlet(self.svc)
        call = add_call(self.svc, outlet, status="open")
        src = add_source(self.svc, outlet=outlet)
        rev = add_revision(self.svc, src)
        ev = facts.add_evidence(self.svc, rev, src, "Deadline 2026-11-01", "Call", 0, 0, NOW)
        facts.append(self.svc, FactInput("call", call, "deadline.closes_on", src, "stated", "verified_fact",
                     NOW, "rules", "1", value={"date": "2026-11-01", "tz_source": "unknown"}, evidence_id=ev,
                     source_authority="official_primary", verifier="rules", verified_at=NOW,
                     fresh_until="2026-11-10T00:00:00Z"), NOW)
        for i in range(22):
            self.svc.execute("INSERT INTO pb_conflict_group VALUES(?,'call',?,'p','s','value_conflict',?,NULL,NULL)",
                             (str(i), call, NOW))
        (self.exports / "renewal_20261111.json").write_text(json.dumps(dict(due=3, renewed=[], skipped_blocked=["a"],
            not_renewed=[dict(url=u, reason="http_404") for u in ("b", "c")])))
        (self.exports / "daily_20261111.log").write_text("noise\n" + "\n".join(json.dumps(
            dict(run_id="run_" + tag, stats=dict(jobs_done=4, stopped_time_budget=stop), requests=9), indent=1)
            for tag, stop in [("d20261111", 1), ("f20261111", 0)]))
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(cli.main(["monitor", "--root", str(self.root), "--today", "2026-11-11"]), 0)
        r = json.loads(output.getvalue())
        self.assertFalse((self.root / "locks").exists())
        self.assertEqual(r["jobs"], dict(pending=1, by_kind={"fetch_page": 1}, by_budget_class={"backfill": 1},
                         oldest_days_by_kind={"fetch_page": 15}, older_than_14_days=1, dead=1, failure_queue_open=1))
        self.assertEqual(r["expired_calls"]["examples"][0]["call_id"], call)
        self.assertEqual(r["stale_live_facts"]["count"], 1)
        self.assertEqual(r["unresolved_conflicts"]["count"], 22)
        self.assertEqual(len(r["unresolved_conflicts"]["examples"]), 20)
        self.assertEqual(r["renewal"]["http_404"], ["b", "c"])
        self.assertEqual(r["renewal"]["reasons"], {"http_404": 2})
        self.assertEqual(r["latest_run"]["run"], dict(stopped_time_budget=True, jobs_done=4, requests=9))
        self.assertFalse(r["latest_run"]["refresh"]["stopped_time_budget"])
        self.assertEqual(r["missing_exports"], ["metrics_20261110.json"])
        self.assertEqual(len(r["warnings"]), 7)
        self.svc.execute("INSERT INTO pb_fact_confirmation SELECT 'c',fact_id,?,NULL,?,'2026-11-12T00:00:00Z' FROM pb_fact", (rev, NOW))
        self.assertEqual(monitor.report(self.root, "2026-11-11")["stale_live_facts"]["count"], 0)

    def test_quiet_report(self):
        (self.exports / "metrics_20261109.json").write_text("{}")
        scheduler.enqueue(self.inf, "evaluate", "discovery", {}, "a", 1, NOW)
        self.inf.close()
        self.svc.close()
        self.assertEqual(monitor.report(self.root, "2026-11-10")["warnings"], [])
