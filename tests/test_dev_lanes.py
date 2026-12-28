import json, os, re, subprocess, tempfile, unittest
CFG = os.path.join(os.path.dirname(__file__), "..", "config", "dev_lanes.json")
RUNNER = os.path.join(os.path.dirname(__file__), "..", "scripts", "devpipe", "run_stage.sh")
STAGES = ("design", "design_review", "build", "build_review", "review_fix", "re_review", "audit")
REVIEW_STAGES = ("design_review", "build_review", "re_review", "audit")
QWEN = "qwen:qwen4-max-preview"
GLM = "glm:glm-5.3"

class DevLanes(unittest.TestCase):
    def test_order(self):
        c = json.load(open(CFG))
        self.assertEqual(c["design"], [QWEN, "deepseek:deepseek-flash", GLM, "swe2:swe-2-high"])
        self.assertEqual(c["design_review"], [QWEN, GLM, "deepseek:deepseek-flash", "swe2:swe-2-high"])
        self.assertEqual(c["build"], [QWEN, "deepseek:deepseek-flash", GLM, "swe2:swe-2-high"])
        self.assertEqual(c["build_review"], [QWEN, GLM, "deepseek:deepseek-flash", "swe2:swe-2-high"])
        self.assertEqual(c["re_review"], [QWEN, GLM, "devin:adaptive", "deepseek:deepseek-flash", "swe2:swe-2-high"])
        self.assertEqual(c["audit"], [QWEN, GLM, "swe2:swe-2-high"])
        self.assertEqual(c["audit_every_prs"], 10)
        for k in STAGES:
            self.assertEqual(c[k][0], QWEN)
            self.assertFalse([lane for lane in c[k] if lane.startswith("codex")])
            self.assertEqual(c[k][-1], "swe2:swe-2-high")
        for k in REVIEW_STAGES:
            self.assertEqual(c[k][1], GLM)

    def test_runners_cover_lane_kinds(self):
        text = open(RUNNER).read()
        kinds = set()
        c = json.load(open(CFG))
        for k in STAGES:
            for lane in c[k]:
                kinds.add(lane.split(":", 1)[0])
        for kind in kinds:
            self.assertRegex(
                text,
                r"(?m)^\s+(?:[a-z0-9]+\|)*" + re.escape(kind) + r"(?:\|[a-z0-9]+)*\)",
            )
        self.assertNotIn("codex", text.lower())  # owner order 2026-12-14: no Codex runner
        self.assertIn("qwen env missing", text)
        self.assertIn("/workspace/qwen_env.sh", text)
        self.assertIn("token_plan_key", text)
        self.assertIn("PB_DEV_LANES", text)
        self.assertIn("ZAI_CODING_PLAN_API_KEY", text)
        self.assertIn("ZAI_API_KEY", text)
        self.assertIn("https://api.z.ai/api/anthropic", text)
        self.assertIn(".claude-glm", text)

    def test_glm_runner_requires_zai_key(self):
        with tempfile.TemporaryDirectory() as td:
            lanes_path = os.path.join(td, "lanes.json")
            log_path = os.path.join(td, "stage.log")
            with open(lanes_path, "w") as f:
                json.dump({"review_test": [GLM]}, f)
            env = {k: v for k, v in os.environ.items() if k not in ("ZAI_API_KEY", "ZAI_CODING_PLAN_API_KEY")}
            env["PB_DEV_LANES"] = lanes_path
            env["HOME"] = td
            res = subprocess.run(["bash", RUNNER, "review_test", log_path, "ping"], env=env, capture_output=True, text=True)
            self.assertNotEqual(res.returncode, 0)
            log_text = open(log_path).read()
            self.assertIn("ZAI_CODING_PLAN_API_KEY/ZAI_API_KEY not set", log_text)
            self.assertIn("rc=77", log_text)

if __name__ == "__main__":
    unittest.main()
