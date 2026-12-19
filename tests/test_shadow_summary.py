"""Offline daily and rolling shadow scoring with synthetic pages and private state."""
from contextlib import redirect_stdout
import datetime as dt
import io
import json
from unittest.mock import patch

from pbdata.collect.shadow import common, report, runner, state
from scripts import shadow_summary
from test_llm_extract import Harness, NOW, URL


class ShadowSummaryTests(Harness):
    def output(self, day):
        return self.root / "data/shadow" / ("llm_extract_" + day.replace("-", "") + ".jsonl")

    def test_single_day_and_utc_budget_boundary(self):
        self.run_page()
        self.clock = NOW + dt.timedelta(days=1)
        # A frozen as_of date belongs to the cohort, not to the UTC ledger.
        row = self.run_page(url="https://example.org/two", as_of="2026-11-07")
        self.assertEqual(row["budget_day"], "2026-11-06")
        path = self.output(row["budget_day"])
        summary = shadow_summary.build_summary(self.root, self.clock, predictions=[path])
        self.assertEqual(summary["included_days"], ["2026-11-06"])
        self.assertIsNone(summary["days"]["2026-11-05"]["attempted"])
        self.assertTrue(summary["ledger"]["complete"])
        self.assertEqual(summary["rolling_7d"]["ledger_attempts"], 1)
        self.assertEqual(summary["rolling_7d"]["verified_unique_pages"], 1)
        compared = report.score_shadow([path], self.root, self.clock, self.config,
                                       ledger_path=self.root / "budget.sqlite3")
        self.assertTrue(compared["ledger"]["complete"])
        self.assertEqual(list(compared["ledger"]["days"]), ["2026-11-06"])
        path.write_bytes(b"")
        summary = shadow_summary.build_summary(self.root, self.clock, predictions=[path])
        self.assertEqual(summary["ledger"]["discrepancies"],
                         [{"attempt_id": row["attempt_id"], "reason": "ledger_attempt_missing_output"}])
        self.assertNotIn("2026-11-06", summary["zero_attempt_days"])

    def test_week_with_zeros_and_pre_dispatch_denial(self):
        self.run_page()
        self.clock = NOW + dt.timedelta(days=2)
        self.run_page(url="https://example.org/two")
        first = self.output("2026-11-05")
        # Outside the seven days, even an incomplete prediction must not be parsed.
        first.write_bytes(b"{")
        plan = {"schema": "pb-shadow-plan-1", "targets": [{"url": URL}], "reasons": {}}
        plan_file = first.with_name("plans_20261112.jsonl")
        plan_file.write_text(common.dumps({"plan_id": common.digest(common.dumps(plan)), "plan": plan}) + "\n")
        first.with_name("fetch_skips_20261112.jsonl").write_text(
            common.dumps({"day": "2026-11-12", "reason": "denied_robots", "url": URL}) + "\n")
        now = NOW + dt.timedelta(days=7)
        result = shadow_summary.build_summary(self.root, now)
        self.assertEqual(len(result["days"]), 7)
        self.assertEqual(len(result["zero_attempt_days"]), 6)
        self.assertEqual(result["alerts"], ["zero_attempts"])
        self.assertTrue(result["ledger"]["complete"])
        self.assertEqual(result["rolling_7d"]["attempted"], 1)
        self.assertEqual(result["rolling_7d"]["tokens"]["total_tokens"], 223)
        self.assertEqual(result["rolling_7d"]["verified_unique_pages"], 1)
        day = result["days"]["2026-11-12"]
        self.assertEqual(day["attempted"], 0)
        self.assertEqual(day["access_denials"], 1)
        self.assertEqual(day["planning"]["selected_without_attempt"], 1)
        self.assertEqual(day["provider_calls"], 0)
        self.assertEqual(day["estimated_cost_usd"], "0")

    def test_missing_inputs_do_not_initialize_an_experiment(self):
        result = shadow_summary.build_summary(self.root, NOW)
        self.assertFalse(self.root.exists())
        self.assertIn("missing_ledger", result["alerts"])
        self.assertEqual(result["zero_attempt_days"], [])
        self.assertIsNone(result["rolling_7d"]["zero_attempts"])
        self.assertIsNone(result["rolling_7d"]["estimated_cost_usd"])
        self.assertIsNone(result["rolling_7d"]["tokens"]["total_tokens"])
        self.assertIsNone(result["rolling_7d"]["proxy_skips"])

    def test_kst_proxy_skip_uses_utc_day_and_does_not_publish_log(self):
        log = self.base / "cron.log"
        log.write_text("2026-11-06T01:00:00+09:00 shadow daily start limit=40\n"
                       "unrelated diagnostic text\n"
                       "2026-11-06T01:05:00+09:00 socks5 proxy unavailable; skipping shadow run\n")
        result = shadow_summary.build_summary(self.root, NOW + dt.timedelta(days=1), cron_log=log)
        self.assertEqual(result["days"]["2026-11-05"]["proxy_skips"], 1)
        self.assertIsNone(result["days"]["2026-11-06"]["proxy_skips"])
        self.assertIn("proxy_skips", result["alerts"])
        self.assertNotIn("unrelated diagnostic text", common.dumps(result))

    def test_rolling_score_deduplicates_repeated_page_across_utc_days(self):
        row = self.run_page()
        repeated = dict(row, budget_day="2026-11-06", attempt_id="repeat")
        self.output("2026-11-06").write_text(common.dumps(repeated) + "\n")
        result = shadow_summary.build_summary(self.root, NOW + dt.timedelta(days=1))
        self.assertEqual(result["days"]["2026-11-05"]["verified_unique_pages"], 1)
        self.assertEqual(result["days"]["2026-11-06"]["verified_unique_pages"], 1)
        self.assertEqual(result["rolling_7d"]["attempted"], 2)
        self.assertEqual(result["rolling_7d"]["verified_unique_pages"], 1)
        self.assertEqual(result["rolling_7d"]["repeat_attempts"], 1)
        self.assertIn("ledger_discrepancies", result["alerts"])

    def test_provider_failure_and_interrupted_reservation(self):
        def failed(*args):
            raise common.Stop("provider_error")

        self.run_page(transport=failed)
        book = state.State(self.root)
        with book.locked() as conn:
            book.reserve(conn, "interrupted", NOW)
        result = shadow_summary.build_summary(self.root, NOW)
        self.assertEqual(set(result["alerts"]), {"provider_failures", "unfinished", "ledger_discrepancies"})
        stats = result["rolling_7d"]
        self.assertEqual(stats["ledger_attempts"], 2)
        self.assertEqual(stats["attempted"], 1)
        self.assertEqual(stats["unfinished"], 1)
        self.assertIsNone(stats["tokens"]["total_tokens"])
        self.assertIsNone(stats["estimated_cost_usd"])

    def test_offline_cli_frozen_inputs_private_outputs_and_gold(self):
        row = self.run_page()
        names = ("requested_url", "final_url", "body_sha256", "text_sha256", "as_of",
                 "schema_sha256", "prompt_sha256")
        label = {name: row[name] for name in names}
        label.update(scope_ref="page", reviewer="fixture", reviewed_at_utc=NOW.isoformat(),
                     fields={"pay": row["fields"]["pay"]["value"]},
                     evidence={"pay": row["fields"]["pay"]["quote"]})
        gold = self.base / "gold.json"
        gold.write_text(common.dumps({"schema": "pb-shadow-gold-1", "rows": [label]}))
        before = self.artifacts()
        out = self.base / "exports"
        args = ["--shadow-root", str(self.root), "--output-dir", str(out),
                "--gold-json", str(gold), "--as-of", "2026-11-05"]
        with patch("socket.socket", side_effect=AssertionError("network")), \
                patch.object(runner, "provider", side_effect=AssertionError("provider")), \
                patch.object(runner, "load_key", side_effect=AssertionError("key")), \
                patch.object(runner, "load_qwen_key", side_effect=AssertionError("key")), \
                patch("pbdata.db.connect", side_effect=AssertionError("live DB")), redirect_stdout(io.StringIO()):
            shadow_summary.main(args)
            shadow_summary.main(args)
        self.assertEqual(before, self.artifacts())
        path = out / "shadow_summary_20261105.json"
        self.assertEqual(set(out.iterdir()), {path, path.with_suffix(".md")})
        for output in out.iterdir():
            self.assertEqual(output.stat().st_mode & 0o077, 0)
            self.assertNotIn(URL, output.read_text())
        self.assertIn("2026-11-05", path.with_suffix(".md").read_text())
        result = json.loads(path.read_text())
        self.assertEqual(result["rolling_7d"]["field_accuracy"]["pay"]["llm"]["f1"], 1.0)
        self.assertEqual(result["rolling_7d"]["accuracy"]["real_call"]["llm"]["reason"], "missing_gold")
        self.assertEqual(result["days"]["2026-11-05"]["field_coverage"]["pay"]["accepted"], 1)

    def test_snapshot_rejects_partial_inputs_and_ledger_sidecars(self):
        self.run_page()
        sidecar = self.root / "budget.sqlite3-wal"
        sidecar.touch()
        with self.assertRaisesRegex(common.Stop, "ledger_requires_snapshot"):
            shadow_summary.build_summary(self.root, NOW)
        sidecar.unlink()
        self.output("2026-11-05").write_bytes(b"{")
        with self.assertRaisesRegex(common.Stop, "partial_shadow_output"):
            shadow_summary.build_summary(self.root, NOW)
