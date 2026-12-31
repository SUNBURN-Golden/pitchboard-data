"""DeepSeek unavailable -> Qwen (owner order 2026-12-14: no Codex anywhere). No live calls."""
import unittest
from unittest.mock import Mock, patch
import urllib.error

from pbdata.collect.shadow import balance, runner, schema
from pbdata.collect.shadow.common import Stop

from test_llm_extract import KEY, URL, Harness, completion, proposal

QWEN_KEY = "qwen-secret-never-log"
QWEN = schema.QWEN_MODEL


def qwen_completion(fields=None):
    raw = completion(fields)
    raw["model"] = QWEN
    return raw


class QwenWhenDeepSeekBlockedTests(Harness):
    def setUp(self):
        super().setUp()
        self.config["qwen_pricing"] = dict(self.config["pricing"])
        self.write_config()

    def qwen(self, body, key, timeout):
        self.assertEqual(key, QWEN_KEY)
        self.assertEqual(body["model"], QWEN)
        self.assertEqual(body["messages"][0]["content"], schema.PROMPT)
        self.calls.append(("qwen", body))
        return qwen_completion()

    def run_blocked(self, **kw):
        opts = dict(fallback_transport=self.qwen, fallback_key_loader=lambda: QWEN_KEY)
        opts.update(kw)
        return self.run_page(**opts)

    def test_balance_unavailable_skips_deepseek_and_records_qwen(self):
        def deepseek(*_):
            raise AssertionError("DeepSeek must not be called while unavailable")
        result = self.run_blocked(transport=deepseek, deepseek_available=lambda key: False)
        self.assertEqual(result["outcome"], "ok")
        self.assertEqual(result["provider"], "qwen")
        self.assertEqual(result["provider_model"], QWEN)
        self.assertEqual(result["returned_model"], QWEN)
        self.assertEqual(result["fallback_from"], "deepseek_unavailable")
        self.assertEqual(result["provider_calls"], 1)
        self.assertEqual([c["provider"] for c in result["calls"]], ["qwen"])
        self.assertIsNotNone(result["fields"])
        self.assert_persisted_record(result)

    def test_http_402_falls_back_to_qwen(self):
        def deepseek(*_):
            self.calls.append("deepseek")
            raise Stop("provider_insufficient_balance")
        result = self.run_blocked(transport=deepseek, deepseek_available=lambda key: True)
        self.assertEqual(result["outcome"], "ok")
        self.assertEqual(result["provider"], "qwen")
        self.assertEqual(result["fallback_from"], "provider_insufficient_balance")
        self.assertEqual([c["provider"] for c in result["calls"]], ["deepseek", "qwen"])

    def test_dead_fallback_after_402_keeps_terminal_balance_code(self):
        # 2026-12-31 batch: DeepSeek 402, Qwen fallback failed, and the generic
        # provider_error let the batch burn 97 targets. It must stop instead.
        from pbdata.collect.shadow import batch

        def deepseek(*_):
            raise Stop("provider_insufficient_balance")

        def dead_qwen(*_):
            raise RuntimeError("qwen down")
        result = self.run_blocked(transport=deepseek, deepseek_available=lambda key: True,
                                  fallback_transport=dead_qwen)
        self.assertEqual(result["outcome"], "provider_insufficient_balance")
        self.assertEqual(result["fallback_from"], "provider_insufficient_balance")
        self.assertTrue(batch.terminal(result))

    def test_dead_fallback_while_unavailable_is_terminal(self):
        from pbdata.collect.shadow import batch

        def deepseek(*_):
            raise AssertionError("DeepSeek must not be called while unavailable")

        def dead_qwen(*_):
            raise RuntimeError("qwen down")
        result = self.run_blocked(transport=deepseek, deepseek_available=lambda key: False,
                                  fallback_transport=dead_qwen)
        self.assertEqual(result["outcome"], "provider_insufficient_balance")
        self.assertTrue(batch.terminal(result))

    def test_available_deepseek_never_calls_qwen(self):
        qwen = Mock(side_effect=AssertionError("qwen"))
        result = self.run_blocked(fallback_transport=qwen, deepseek_available=lambda key: True)
        self.assertEqual(result["outcome"], "ok")
        self.assertEqual(result["provider"], "deepseek")
        self.assertIsNone(result["fallback_from"])
        qwen.assert_not_called()

    def test_grounding_checks_still_apply_to_qwen(self):
        bad = proposal()
        bad["pay"]["quote"] = "We pay USD 900 per story."
        result = self.run_blocked(transport=Mock(), deepseek_available=lambda key: False,
                                  fallback_transport=lambda *a: qwen_completion(bad))
        self.assertEqual(result["provider"], "qwen")
        self.assertEqual(result["outcome"], "ok")
        self.assertIsNone(result["fields"]["pay"])
        self.assertIn("pay", result["validation_reasons"])

    def test_qwen_model_mismatch_is_rejected(self):
        raw = qwen_completion()
        raw["model"] = "gpt-6.2-sol"
        result = self.run_blocked(transport=Mock(), deepseek_available=lambda key: False,
                                  fallback_transport=lambda *a: raw)
        self.assertEqual(result["outcome"], "model_mismatch")

    def test_codex_transport_restored_but_deepseek_path_kept(self):
        # Owner order 2026-12-29 12:22 KST: temporarily route to Codex; the DeepSeek/Qwen path stays for switch-back.
        from pbdata.collect.shadow import codex
        self.assertEqual(("gpt-6.3-astra", "medium"), (codex.CODEX_MODEL, codex.CODEX_EFFORT))
        self.assertIn("codex_transport", runner.ShadowRunner.run.__code__.co_varnames)
        self.assertTrue(hasattr(runner, "qwen_provider"))

    def test_provider_quota_stops_the_batch_other_provider_errors_continue(self):
        from pbdata.collect.shadow import batch
        self.assertTrue(batch.terminal({"outcome": "provider_quota", "attempt_id": 1}))
        self.assertFalse(batch.terminal({"outcome": "provider_error", "attempt_id": 1}))
        self.assertFalse(batch.terminal({"outcome": "ok", "attempt_id": 1}))

    def test_insufficient_balance_detection(self):
        self.assertTrue(runner.insufficient_balance({"error": {"message": "Insufficient Balance", "type": "unknown_error"}}))
        self.assertFalse(runner.insufficient_balance({"error": {"message": "rate limited"}}))
        with patch.object(runner.urllib.request, "build_opener") as build:
            build.return_value.open.side_effect = urllib.error.HTTPError(runner.ENDPOINT, 402, "x", {}, None)
            with self.assertRaisesRegex(Stop, "^provider_insufficient_balance$"):
                runner.provider({"model": "deepseek-flash"}, KEY, 5)


class BalanceGateTests(unittest.TestCase):
    def test_balance_gate_caches_and_unknown_is_available(self):
        t = [0]
        answers = iter([None, False])
        gate = balance.BalanceGate(check=lambda key: next(answers), ttl=600, clock=lambda: t[0])
        self.assertTrue(gate.available(KEY))
        t[0] = 100
        self.assertTrue(gate.available(KEY))
        t[0] = 700
        self.assertFalse(gate.available(KEY))
        gate2 = balance.BalanceGate(check=lambda key: True, clock=lambda: 0)
        gate2.mark_unavailable()
        self.assertFalse(gate2.available(KEY))



if __name__ == "__main__":
    unittest.main()
