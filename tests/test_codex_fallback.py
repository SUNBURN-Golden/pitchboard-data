"""Codex (gpt-6.3-astra, effort xhigh) direct shadow route. No live calls."""
import json
import subprocess
import unittest
from unittest.mock import Mock, patch
import urllib.error

from pbdata.collect.shadow import codex, runner, schema
from pbdata.collect.shadow.common import Stop, dumps

from test_llm_extract import KEY, URL, Harness, completion, proposal


def codex_completion(fields=None, reasoning=500):
    raw = completion(fields)
    raw["model"] = codex.CODEX_MODEL
    raw["usage"] = {"prompt_tokens": 123, "completion_tokens": 100 + reasoning,
                    "total_tokens": 223 + reasoning, "completion_tokens_details": {"reasoning_tokens": reasoning}}
    return raw


def codex_completion(fields=None, reasoning=500):
    raw = completion(fields)
    raw["model"] = codex.CODEX_MODEL
    raw["usage"] = {"prompt_tokens": 123, "completion_tokens": 100 + reasoning,
                    "total_tokens": 223 + reasoning, "completion_tokens_details": {"reasoning_tokens": reasoning}}
    return raw


class CodexDirectRouteTests(Harness):
    def setUp(self):
        super().setUp()
        self.config.update(extract_provider="codex", codex_daily_call_limit=50)
        self.write_config()

    def codex(self, body, key, timeout):
        # Same request body (prompt, messages) DeepSeek would have received.
        self.assertEqual(body["model"], "deepseek-flash")
        self.assertEqual(body["messages"][0]["content"], schema.PROMPT)
        self.calls.append(("codex", body))
        return codex_completion()

    def no_deepseek(self, *args):
        raise AssertionError("DeepSeek must not be called in Codex mode")

    def test_codex_runs_even_when_deepseek_balance_exists(self):
        qwen = Mock(side_effect=AssertionError("qwen"))
        result = self.run_page(transport=self.no_deepseek, codex_transport=self.codex, fallback_transport=qwen,
                               deepseek_available=lambda key: True)
        self.assertEqual(result["outcome"], "ok")
        self.assertEqual(result["provider"], "codex")
        self.assertEqual(result["provider_model"], "gpt-6.3-astra")
        self.assertEqual(result["returned_model"], "gpt-6.3-astra")
        self.assertEqual(result["reasoning_effort"], "medium")
        self.assertIsNone(result["fallback_from"])
        self.assertEqual([c["provider"] for c in result["calls"]], ["codex"])
        self.assertEqual(result["usage"]["reasoning_tokens"], 500)
        self.assertIsNotNone(result["fields"])
        self.assert_persisted_record(result)
        qwen.assert_not_called()

    def test_missing_deepseek_key_is_fine_in_codex_mode(self):
        def missing():
            raise Stop("missing_credentials")
        result = self.run_page(key_loader=missing, codex_transport=self.codex)
        self.assertEqual((result["outcome"], result["provider"]), ("ok", "codex"))

    def test_codex_failure_does_not_fall_back_to_qwen_or_deepseek(self):
        qwen = Mock(side_effect=AssertionError("qwen"))
        result = self.run_page(transport=self.no_deepseek, fallback_transport=qwen,
                               codex_transport=Mock(side_effect=Stop("provider_error")),
                               fallback_key_loader=lambda: "qwen-key")
        self.assertEqual((result["outcome"], result["provider"]), ("provider_error", "codex"))
        qwen.assert_not_called()

    def test_codex_usage_limit_is_recorded_as_provider_quota(self):
        result = self.run_page(codex_transport=Mock(side_effect=Stop("provider_quota")))
        self.assertEqual((result["outcome"], result["provider"]), ("provider_quota", "codex"))
        from pbdata.collect.shadow import batch
        self.assertTrue(batch.terminal(result))

    def test_grounding_checks_still_apply_to_codex(self):
        bad = proposal()
        bad["pay"]["quote"] = "We pay USD 900 per story."
        result = self.run_page(codex_transport=lambda *a: codex_completion(bad))
        self.assertEqual(result["outcome"], "ok")
        self.assertIsNone(result["fields"]["pay"])
        self.assertIn("pay", result["validation_reasons"])
        self.assertIsNotNone(result["fields"]["deadline"])

    def test_codex_model_mismatch_is_rejected(self):
        raw = codex_completion()
        raw["model"] = "gpt-6.2-sol"
        result = self.run_page(codex_transport=lambda *a: raw)
        self.assertEqual(result["outcome"], "model_mismatch")

    def test_daily_codex_call_limit(self):
        self.config["codex_daily_call_limit"] = 2
        self.write_config()
        for i in range(2):
            result = self.run_page(url=URL + f"?n={i}", codex_transport=self.codex)
            self.assertEqual(result["outcome"], "ok")
        cx = Mock(side_effect=AssertionError("over budget"))
        result = self.run_page(url=URL + "?n=9", codex_transport=cx)
        self.assertEqual((result["outcome"], result["reason"]), ("skipped", "codex_daily_limit"))
        cx.assert_not_called()
        from pbdata.collect.shadow import batch
        self.assertTrue(batch.terminal(result))

    def test_deepseek_mode_unchanged_without_extract_provider(self):
        del self.config["extract_provider"]
        self.write_config()
        cx = Mock(side_effect=AssertionError("codex"))
        result = self.run_page(codex_transport=cx, deepseek_available=lambda key: True)
        self.assertEqual((result["outcome"], result["provider"]), ("ok", "deepseek"))
        cx.assert_not_called()

    def test_config_rejects_unknown_extract_provider(self):
        from pbdata.collect.shadow import common
        self.config["extract_provider"] = "glm"
        self.write_config()
        with self.assertRaisesRegex(Stop, "^invalid_config$"):
            common.load_config(self.config_path, self.clock)


class CodexProviderTests(unittest.TestCase):
    def body(self):
        return {"model": "deepseek-flash", "messages": [
            {"role": "system", "content": schema.PROMPT}, {"role": "user", "content": dumps({"as_of": "2026-11-27", "page_text": "x"})}]}

    def fake_run(self, events, answer='{"a": 1}', code=0):
        def run(cmd, **kw):
            self.cmd, self.kw = cmd, kw
            out = cmd[cmd.index("-o") + 1]
            if answer is not None:
                open(out, "w").write(answer)
            return subprocess.CompletedProcess(cmd, code, "\n".join(json.dumps(e) for e in events), "stderr secret")
        return run

    def test_command_model_effort_and_tool_lockdown(self):
        events = [{"type": "item.completed", "item": {"type": "agent_message", "text": '{"a": 1}'}},
                  {"type": "turn.completed", "usage": {"input_tokens": 10, "output_tokens": 7, "reasoning_output_tokens": 3}}]
        raw = codex.codex_provider(self.body(), KEY, 30, run=self.fake_run(events), bin_path="/bin/true")
        self.assertIn("gpt-6.3-astra", self.cmd)
        self.assertIn('model_reasoning_effort="medium"', self.cmd)
        self.assertIn("read-only", self.cmd)
        for f in ("shell_tool", "unified_exec", "browser_use"):
            self.assertIn(f, self.cmd)
        self.assertIn(schema.PROMPT, self.kw["input"])
        self.assertNotIn(KEY, " ".join(self.cmd) + self.kw["input"])
        self.assertEqual(raw["model"], "gpt-6.3-astra")
        self.assertEqual(raw["usage"], {"prompt_tokens": 10, "completion_tokens": 7, "total_tokens": 17,
                                        "completion_tokens_details": {"reasoning_tokens": 3},
                                        "prompt_tokens_details": {"cached_tokens": 0}})
        self.assertEqual(raw["choices"][0]["message"]["content"], '{"a": 1}')

    def test_tool_use_and_failures_fail_closed(self):
        usage = {"type": "turn.completed", "usage": {"input_tokens": 1, "output_tokens": 1}}
        tool = {"type": "item.completed", "item": {"type": "command_execution", "command": "cat secret"}}
        with self.assertRaisesRegex(Stop, "^invalid_completion$"):
            codex.codex_provider(self.body(), KEY, 30, run=self.fake_run([tool, usage]), bin_path="/bin/true")
        with self.assertRaisesRegex(Stop, "^provider_error$"):
            codex.codex_provider(self.body(), KEY, 30, run=self.fake_run([usage], code=1), bin_path="/bin/true")
        with self.assertRaisesRegex(Stop, "^provider_error$"):
            codex.codex_provider(self.body(), KEY, 30, run=self.fake_run([], answer=None), bin_path="/bin/true")

    def test_usage_limit_is_provider_quota_without_cli_text(self):
        msg = "You\u2019ve hit your usage limit. Visit https://chatgpt.com/settings/usage to purchase more credits"
        cases = [
            ([{"type": "error", "message": msg}, {"type": "turn.failed", "error": {"message": msg}}], 1, "stderr secret"),
            ([{"type": "turn.failed", "error": {"message": "x", "code": "usage_limit_reached"}}], 0, ""),
            ([], 1, "ERROR: " + msg),
        ]
        for events, code, err in cases:
            def run(cmd, **kw):
                return subprocess.CompletedProcess(cmd, code, "\n".join(json.dumps(e) for e in events), err)
            with self.assertRaises(Stop) as ctx:
                codex.codex_provider(self.body(), KEY, 30, run=run, bin_path="/bin/true")
            self.assertEqual(str(ctx.exception), "provider_quota")

    def test_usage_limit_in_agent_text_is_not_quota(self):
        # Page text quoted by the model must not stop the batch.
        events = [{"type": "item.completed", "item": {"type": "agent_message", "text": '{"a": "usage limit"}'}},
                  {"type": "turn.completed", "usage": {"input_tokens": 1, "output_tokens": 1}}]
        raw = codex.codex_provider(self.body(), KEY, 30, run=self.fake_run(events, answer='{"a": "usage limit"}'),
                                   bin_path="/bin/true")
        self.assertEqual(raw["choices"][0]["message"]["content"], '{"a": "usage limit"}')
        with self.assertRaisesRegex(Stop, "^provider_error$"):
            codex.codex_provider(self.body(), KEY, 30,
                                 run=self.fake_run([{"type": "turn.failed", "error": {"message": "stream disconnected"}}], code=1),
                                 bin_path="/bin/true")

    def test_child_env_drops_api_secrets_and_sets_cron_path(self):
        env = codex.child_env({"HOME": "/home/box", "DEEPSEEK_API_KEY": "x", "GH_TOKEN": "y",
                               "ZAI_API_KEY": "z", "PATH": "/nowhere"})
        self.assertEqual({"HOME", "PATH"}, set(env))
        self.assertIn("/usr/local/bin", env["PATH"])

    def test_subprocess_receives_sanitized_env(self):
        events = [{"type": "turn.completed", "usage": {"input_tokens": 1, "output_tokens": 1}}]
        codex.codex_provider(self.body(), KEY, 30, run=self.fake_run(events), bin_path="/bin/true")
        self.assertIn("env", self.kw)
        self.assertNotIn(KEY, "".join(self.kw["env"].values()))
        self.assertLessEqual(set(self.kw["env"]), {"PATH", "HOME", "CODEX_HOME", "TMPDIR", "LANG", "LC_ALL", "TZ"})
        self.assertIn("read-only", self.cmd)
        self.assertIn("--ephemeral", self.cmd)


if __name__ == "__main__":
    unittest.main()
