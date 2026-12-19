import io
import json
from pathlib import Path
import sqlite3
import stat
import tempfile
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

from pbdata import db, timeutil
from pbdata.collect import scheduler
from pbdata.handoff import status
from scripts import ops_bootstrap, ops_digest

NOW = timeutil.parse_iso("2026-12-19T23:10:00Z")  # Dec 20, 08:10 KST


class DigestTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.exports = self.root / "exports"
        self.exports.mkdir()
        self.options = dict(crontab_file=self.root / "cron", state_dir=self.root / "state",
                            backup_dir=self.root / "backup", proxy=False)
        guard = patch.object(ops_bootstrap.subprocess, "run", side_effect=AssertionError("live cron"))
        guard.start()
        self.addCleanup(guard.stop)

    def digest(self, now=NOW, **kwargs):
        return ops_digest.digest(self.exports, now, **self.options, **kwargs)

    def save(self, name, **values):
        (self.exports / (name + ".json")).write_text(json.dumps(values))

    def test_export_counts_and_utc_kst_boundary(self):
        self.save("metrics_20261220", required_field_coverage_known=0.25, open_calls_current=11)
        self.save("monitor_20261220", today="2026-12-19",
                  jobs=dict(pending=20429, older_than_14_days=15017, oldest_days_by_kind={"fetch": 28},
                            dead=4, failure_queue_open=4), expired_calls={"count": 9},
                  stale_live_facts={"count": 73}, unresolved_conflicts={"count": 34},
                  renewal={"due": 25, "renewed": 25}, latest_run={"run": {"jobs_done": 4, "stopped_time_budget": True}})
        self.save("renewal_20261220", due=20, renewed=[], not_renewed=[{}] * 13, skipped_blocked=[{}] * 7)
        self.save("renewal_20261219", due=4, renewed=[{}] * 4)
        self.save("renewal_20261221", due=8, renewed=[])
        self.save("renewal_20261220_dry_run", due=20, renewed=[{}] * 20)
        self.save("shadow_summary_20261219", days={"2026-12-19": {"attempted": 3, "provider_failures": 2,
                  "unfinished": 1}}, ledger={"complete": False})
        self.save("ops_digest_20261219", measurements={"pending_jobs": 20420, "known_field_coverage": 0.26})
        result = self.digest()
        self.assertEqual("2026-12-19T23:10:00Z", result["generated_at_utc"])
        self.assertEqual("2026-12-20", result["operational_date_kst"])
        self.assertEqual("2026-12-19", result["shadow"]["date_utc"])
        self.assertEqual(3, result["shadow"]["attempted"])
        self.assertEqual(13, result["measurements"]["renewal_failures"])
        self.assertEqual(28, result["measurements"]["oldest_days"])
        self.assertEqual(0, result["measurements"]["renewed"])
        self.assertEqual(9, result["change_since_yesterday"]["pending_jobs"])
        self.assertTrue({"older_than_14_days", "dead_jobs", "open_failures", "expired_active_calls",
                         "stale_facts", "unresolved_conflicts", "renewal_failures", "renewal_zero_success",
                         "renewal_blocked", "cron_unhealthy", "backup_unhealthy", "state_unhealthy",
                         "shadow_provider_failures", "shadow_unfinished", "shadow_ledger_incomplete",
                         "queue_growing", "coverage_declining", "run_time_budget"}.issubset(result["alerts"]))

    def test_unknown_inputs_are_distinct_from_zeros(self):
        missing = self.digest()
        self.assertIn("renewal_missing", missing["alerts"])
        self.assertIn("shadow_run_missing", missing["alerts"])
        self.assertTrue(all(v is None for v in missing["measurements"].values()))
        self.assertIn("unknown", ops_digest.markdown(missing))
        self.assertIsNone(missing["health"]["proxy"]["ok"])
        self.save("metrics_20261220", required_field_coverage_known=0.0, open_calls_current=0)
        self.save("monitor_20261220", jobs=dict(pending=0, older_than_14_days=0, dead=0, failure_queue_open=0),
                  expired_calls={"count": 0}, stale_live_facts={"count": 0}, unresolved_conflicts={"count": 0},
                  latest_run=dict(run={"jobs_done": 0}, refresh={"jobs_done": 0}))
        self.save("renewal_20261220", due=0, renewed=[], not_renewed=[], skipped_blocked=[])
        self.save("shadow_summary_20261219", days={"2026-12-19": {"attempted": 0, "zero_attempts": True,
                  "proxy_skips": 1}}, ledger={"complete": True})
        zero = self.digest()
        self.assertEqual(0, zero["measurements"]["dead_jobs"])
        self.assertEqual(0, zero["measurements"]["renewed"])
        self.assertEqual(0, zero["measurements"]["known_field_coverage"])
        self.assertIn("shadow_zero_attempts", zero["alerts"])
        self.assertIn("shadow_proxy_skips", zero["alerts"])
        self.assertFalse(any(a.startswith("renewal") or a.endswith("_unknown") for a in zero["alerts"]))

    def test_invalid_stale_and_simulated_inputs(self):
        self.save("metrics_20261216", jobs={"dead": 2})
        self.save("renewal_20261220", due=1, renewed=[{"dry_run": True}])
        (self.exports / "monitor_20261220.json").write_bytes(b'{"unterminated":')
        result = self.digest()
        self.assertEqual(4, result["inputs"]["metrics"]["age_days"])
        self.assertIn("metrics_stale", result["alerts"])
        self.assertIn("monitor_invalid", result["alerts"])
        self.assertIn("renewal_dry_run", result["alerts"])
        self.assertIsNone(result["measurements"]["renewed"])
        self.assertEqual(2, result["measurements"]["dead_jobs"])

    def test_proxy_outage_still_publishes_private_atomic_outputs(self):
        out = self.root / "out"
        args = ["--root", str(self.root), "--output-dir", str(out), "--state-dir", str(self.root / "state"),
                "--backup-dir", str(self.root / "backup"), "--crontab-file", str(self.root / "cron")]
        with patch.object(ops_bootstrap.egress, "preflight", side_effect=OSError("private detail")), \
                patch.object(timeutil, "utcnow", return_value=NOW), redirect_stdout(io.StringIO()):
            self.assertEqual(0, ops_digest.main(args))
        path = out / "ops_digest_20261220.json"
        result = json.loads(path.read_bytes())
        self.assertIn("proxy_unavailable", result["alerts"])
        self.assertNotIn("private detail", path.read_text())
        self.assertIn("proxy unavailable", path.with_suffix(".md").read_text())
        self.assertEqual({path, path.with_suffix(".md")}, set(out.iterdir()))
        for file in out.iterdir():
            self.assertEqual(0o600, stat.S_IMODE(file.stat().st_mode))
        with patch.object(Path, "replace", side_effect=OSError("rename failed")):
            with self.assertRaises(OSError):
                status.atomic_json(path, {"incomplete": True})
        self.assertEqual(result, json.loads(path.read_bytes()))
        self.assertEqual(2, len(list(out.iterdir())))

    def test_snapshot_independent_of_exports_and_never_writable(self):
        (self.root / "infra_db").mkdir()
        (self.root / "service_db").mkdir()
        infra = db.open_infra(self.root / "infra_db/infra.sqlite3")
        svc = db.open_service(self.root / "service_db/pitchboard_kg.sqlite3")
        self.addCleanup(infra.close)
        self.addCleanup(svc.close)
        scheduler.enqueue(infra, "fetch_page", "backfill", {}, "one", 1, "2026-11-10T00:00:00Z")
        before = {p: p.stat().st_mtime_ns for p in self.root.rglob("*") if p.is_file()}
        with patch.object(sqlite3, "connect", wraps=sqlite3.connect) as connect:
            self.digest()
            connect.assert_not_called()
            result = self.digest(snapshot_root=self.root)
            self.assertEqual(2, connect.call_count)
            for call in connect.call_args_list:
                self.assertIn("mode=ro", call.args[0])
                self.assertTrue(call.kwargs["uri"])
        self.assertEqual(1, result["measurements"]["older_than_14_days"])
        self.assertEqual(0, result["measurements"]["stale_facts"])
        self.assertEqual(before, {p: p.stat().st_mtime_ns for p in self.root.rglob("*") if p.is_file()})
