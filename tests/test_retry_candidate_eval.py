"""Transiently failed candidate evaluations (robots unreachable, URLError, timeout, 5xx) are re-evaluated with backoff."""
import json
import unittest
from unittest import mock

from helpers import service
from pbdata import db
from pbdata.collect import collector, evaluate, scheduler
from pbdata.collect.net import FetchResult, Fetcher
from pbdata.collect.wiki import Api

RNOW = "2026-11-29T00:00:00Z"


class RetryCandidateEvalTests(unittest.TestCase):
    def setUp(self):
        self.svc = service()
        self.inf = db.connect(":memory:")
        db.migrate(self.inf, "infra")
        self.addCleanup(self.svc.close)
        self.addCleanup(self.inf.close)
        self.ctx = collector.Ctx(self.svc, self.inf, Fetcher(self.inf, allow_loopback=True, sleep=lambda s: None), Api(cap=0),
                                 {"targets": [{"id": "kr", "language": "ko"}]}, "run_r", "r", lambda: RNOW)

    def cand(self, cid, state, reason, scores, evaluated_at="2026-11-27T00:00:00Z", target="kr"):
        self.svc.execute("INSERT INTO pb_discovery_candidate(cand_id,url,host,label,target_id,strategy,depth,prior_relevance,state,"
                         "score_json,reason,discovered_at,evaluated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                         (cid, "https://%s.example/" % cid, "%s.example" % cid, cid, target, "wikidata_class", 0, 0.5, state,
                          json.dumps(scores), reason, "2026-10-27T00:00:00Z", evaluated_at))

    def jobs(self):
        return [(json.loads(r["payload"]), r) for r in self.inf.execute("SELECT * FROM job ORDER BY rowid")]

    def row(self, cid):
        return self.svc.execute("SELECT * FROM pb_discovery_candidate WHERE cand_id=?", (cid,)).fetchone()

    def test_only_transient_failures_are_queued(self):
        self.cand("robots", "deprioritized", "entry_unusable:error", {"fail": "error", "error_class": "robots_unreachable"})
        self.cand("urlerr", "deprioritized", "entry_unusable:error", {"fail": "error", "error_class": "URLError"})
        self.cand("tmo", "deprioritized", "entry_unusable:timeout", {"fail": "timeout", "error_class": "timeout"})
        self.cand("r5xx", "rejected", "not_permitted:denied_robots:robots_error", {"fail": "denied_robots"})
        self.cand("s500", "deprioritized", "entry_unusable:server_error", {"error_class": "http_500"})
        # permanent: robots disallow/forbidden, 403, 404, bad URL, off-topic verdicts, already registered
        self.cand("disallow", "rejected", "not_permitted:denied_robots:robots_disallow", {})
        self.cand("forbid", "rejected", "not_permitted:denied_robots:robots_forbidden", {})
        self.cand("h403", "rejected", "not_permitted:denied_http:http_403", {})
        self.cand("h404", "deprioritized", "entry_unusable:not_found", {"error_class": "http_404"})
        self.cand("badurl", "deprioritized", "entry_unusable:error", {"error_class": "InvalidURL"})
        self.cand("lowrel", "deprioritized", "low_relevance", {})
        self.cand("reg", "registered", "ok", {})
        self.cand("other_target", "deprioritized", "entry_unusable:error", {"error_class": "URLError"}, target="zz")
        self.assertEqual(collector.enqueue_eval_retries(self.ctx), 5)
        got = sorted(p["cand_id"] for p, _ in self.jobs())
        self.assertEqual(got, ["r5xx", "robots", "s500", "tmo", "urlerr"])
        for p, r in self.jobs():
            self.assertEqual((r["kind"], r["budget_class"], r["priority"], p["via"]), ("evaluate", "discovery", collector.EVAL_RETRY_PRIORITY, "retry"))
        # the candidate rows are untouched until the job runs, and queuing again is a no-op
        self.assertEqual(self.row("robots")["state"], "deprioritized")
        self.assertEqual(collector.enqueue_eval_retries(self.ctx), 0)
        self.assertEqual(collector.enqueue_eval_retries(self.ctx, limit=0), 0)

    def test_backoff_and_give_up(self):
        self.cand("fresh", "deprioritized", "entry_unusable:error", {"error_class": "URLError"}, evaluated_at="2026-11-28T12:00:00Z")  # 12h < 24h
        self.cand("second", "deprioritized", "entry_unusable:error", {"error_class": "URLError", "eval_attempts": 2},
                  evaluated_at="2026-11-27T12:00:00Z")                                                                           # 36h < 48h
        self.cand("second_due", "deprioritized", "entry_unusable:error", {"error_class": "URLError", "eval_attempts": 2},
                  evaluated_at="2026-11-26T00:00:00Z")                                                                           # 72h >= 48h
        self.cand("spent", "deprioritized", "entry_unusable:error", {"error_class": "URLError", "eval_attempts": 3},
                  evaluated_at="2026-11-01T00:00:00Z")
        self.assertEqual([r["cand_id"] for r in collector.eval_retry_candidates(self.svc, RNOW)], ["second_due"])

    def test_retry_job_does_not_collapse_into_a_first_evaluation(self):
        self.assertNotEqual(scheduler.dedupe_key("evaluate", {"cand_id": "c"}),
                            scheduler.dedupe_key("evaluate", {"cand_id": "c", "via": "retry"}))

    def run_eval(self, cid, ev, via="retry"):
        p = {"cand_id": cid, "via": via} if via else {"cand_id": cid}
        with mock.patch.object(evaluate, "trial_crawl", return_value=ev) as tc:
            out = collector.h_evaluate(self.ctx, p, None)
        return out, tc.called

    def test_retry_that_fails_again_counts_attempts(self):
        self.cand("c", "deprioritized", "entry_unusable:error", {"error_class": "robots_unreachable"})
        ev = evaluate.Evaluation("deprioritized", "entry_unusable:error", {"error_class": "URLError", "fail": "error"}, {}, {}, 1, [], [])
        out, called = self.run_eval("c", ev)
        self.assertTrue(called)
        r = self.row("c")
        self.assertEqual((r["state"], r["evaluated_at"]), ("deprioritized", RNOW))
        self.assertEqual(json.loads(r["score_json"])["eval_attempts"], 2)
        # third failure ends retries
        out, _ = self.run_eval("c", ev)
        self.assertEqual(json.loads(self.row("c")["score_json"])["eval_attempts"], 3)
        self.assertFalse(collector.eval_retryable(self.row("c")))
        out, called = self.run_eval("c", ev)
        self.assertEqual(out, {"skipped": "deprioritized"})
        self.assertFalse(called)

    def test_retry_with_a_permanent_verdict_is_final(self):
        self.cand("c", "rejected", "not_permitted:denied_robots:robots_error", {"fail": "denied_robots"})
        ev = evaluate.Evaluation("rejected", "not_permitted:denied_robots:robots_disallow", {"fail": "denied_robots"}, {}, {}, 1, [], [])
        self.run_eval("c", ev)
        r = self.row("c")
        self.assertEqual(r["reason"], "not_permitted:denied_robots:robots_disallow")
        self.assertFalse(collector.eval_retryable(r))
        self.assertEqual(collector.eval_retry_candidates(self.svc, "2027-01-01T00:00:00Z"), [])

    def test_first_evaluation_failure_starts_the_counter(self):
        self.cand("n", "new", None, {}, evaluated_at=None)
        ev = evaluate.Evaluation("deprioritized", "entry_unusable:timeout", {"error_class": "timeout", "fail": "timeout"}, {}, {}, 1, [], [])
        self.run_eval("n", ev, via=None)
        self.assertEqual(json.loads(self.row("n")["score_json"])["eval_attempts"], 1)

    def test_non_retry_job_still_skips_evaluated_candidates(self):
        self.cand("c", "deprioritized", "entry_unusable:error", {"error_class": "URLError"})
        out, called = self.run_eval("c", None, via=None)
        self.assertEqual(out, {"skipped": "deprioritized"})
        self.assertFalse(called)

    def test_retry_that_succeeds_registers(self):
        self.cand("c", "deprioritized", "entry_unusable:error", {"error_class": "URLError"})
        url = "https://c.example/"
        from pbdata.collect import parse
        doc = parse.parse_html("<html><head><title>계간 문학</title></head><body><p>x</p></body></html>".encode("utf-8"), url)
        ev = evaluate.Evaluation("registered", "ok", {"relevance": 0.8}, {url: FetchResult(url, url, 200, "text/html", b"", "ok")}, {url: doc}, 1, [], [])
        out, called = self.run_eval("c", ev)
        self.assertEqual(out["state"], "registered")
        r = self.row("c")
        self.assertEqual(r["state"], "registered")
        self.assertIsNotNone(r["source_id"])
        self.assertEqual(json.loads(r["score_json"])["eval_attempts"], 1)


if __name__ == "__main__":
    unittest.main()
