"""Site entry URLs that were never attempted (no raw row) get one first-fetch job; failed or fetched ones do not."""
import json
import unittest

from helpers import NOW, add_source, service
from pbdata import db
from pbdata.collect import collector, store

RNOW = "2026-12-14T00:00:00Z"


class FirstFetchSiteRootTests(unittest.TestCase):
    def setUp(self):
        self.svc = service()
        self.inf = db.connect(":memory:")
        self.addCleanup(self.svc.close)
        self.addCleanup(self.inf.close)
        db.migrate(self.inf, "infra")
        self.ctx = collector.Ctx(self.svc, self.inf, None, None, {"targets": []}, "run_ff", "ff", lambda: RNOW)

    def raw(self, sid, outcome):
        url = self.svc.execute("SELECT canonical_url FROM pb_source WHERE source_id=?", (sid,)).fetchone()[0]
        store.insert_raw(self.svc, NOW, source_id=sid, url=url, kind="html", fetch_method="html", outcome=outcome,
                         change_state="new" if outcome == "ok" else "failed", fetched_at=NOW)

    def jobs(self):
        return [(json.loads(r["payload"]), r) for r in self.inf.execute("SELECT * FROM job ORDER BY rowid")]

    def test_only_unattempted_site_roots_are_queued(self):
        fresh = store.register_site(self.svc, "https://fresh.example", "Fresh", NOW, target_id="t1")
        tried = store.register_site(self.svc, "https://tried.example", "Tried", NOW, target_id="t1")
        done = store.register_site(self.svc, "https://done.example", "Done", NOW, target_id="t1")
        self.raw(tried, "error")
        self.raw(done, "ok")
        add_source(self.svc, "https://fresh.example/page")          # a child page is not a site root
        self.assertEqual(collector.enqueue_first_fetches(self.ctx), 1)
        (p, row), = self.jobs()
        self.assertEqual(p["url"], self.svc.execute("SELECT canonical_url FROM pb_source WHERE source_id=?", (fresh,)).fetchone()[0])
        self.assertEqual((p["site_source_id"], p["via"], p["depth"]), (fresh, "first", 0))
        self.assertEqual((row["kind"], row["budget_class"], row["priority"]), ("fetch_page", "freshness", collector.FIRST_FETCH_PRIORITY))
        self.assertEqual(collector.enqueue_first_fetches(self.ctx), 0)     # idempotent

    def test_retired_deprioritized_and_non_public_are_skipped(self):
        for i, (col, val) in enumerate((('retired_reason', 'binary_asset'), ('deprioritized_reason', 'off_topic_path'))):
            sid = store.register_site(self.svc, "https://skip%d.example" % i, "S%d" % i, NOW, target_id="t1")
            self.svc.execute("UPDATE pb_source SET %s=? WHERE source_id=?" % col, (val, sid))
        blocked = store.register_site(self.svc, "https://blocked.example", "B", NOW, target_id="t1")
        self.svc.execute("UPDATE pb_source SET permission='not_collectable' WHERE source_id=?", (blocked,))
        self.assertEqual(collector.never_attempted_site_roots(self.svc), [])

    def test_limit(self):
        for i in range(3):
            store.register_site(self.svc, "https://n%d.example" % i, "N%d" % i, NOW, target_id="t1")
        self.assertEqual(collector.enqueue_first_fetches(self.ctx, limit=2), 2)
        self.assertEqual(collector.enqueue_first_fetches(self.ctx, limit=0), 0)


if __name__ == "__main__":
    unittest.main()
