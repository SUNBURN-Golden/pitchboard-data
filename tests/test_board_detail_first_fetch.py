"""Never-fetched board detail pages (new Korean call posts) queued as backfill link fetches sat behind sitemap and
gap_fill work: LTI korea bbsIdx=16062 was queued 2026-12-08 and still unfetched on 2026-12-23."""
import json
import os
import tempfile
import unittest

from pbdata import db
from pbdata.collect import scheduler
from helpers import add_source

NOW = "2026-12-23T00:00:00Z"
POST = "https://www.ltikorea.or.kr/kr/board/notice/boardView.do?bbsIdx=16062&pageIndex=1&searchCondition=&searchKeyword="


class BoardDetailFirstFetchTests(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.svc = db.open_service(os.path.join(self.root, "s.sqlite3"))
        self.infra = db.open_infra(os.path.join(self.root, "i.sqlite3"))

    def enqueue(self, url, prio, via="link", budget="backfill"):
        return scheduler.enqueue(self.infra, "fetch_page", budget, {"url": url, "site_source_id": "src_x", "depth": 3, "via": via},
                                 "fetch|%s|%s|%s" % (url, via, prio), prio, NOW)

    def prio(self, jid):
        return self.infra.execute("SELECT priority FROM job WHERE job_id=?", (jid,)).fetchone()[0]

    def fetched(self, url):
        add_source(self.svc, 'https://www.ltikorea.or.kr/')
        sid = self.svc.execute("SELECT source_id FROM pb_source LIMIT 1").fetchone()[0]
        self.svc.execute("INSERT INTO pb_raw_ref(raw_id,source_id,url,kind,fetch_method,outcome,change_state,fetched_at) "
                         "VALUES('raw_1',?,?,'html','html','ok','new',?)", (sid, url, NOW))

    def test_unfetched_board_post_is_lifted_above_backfill_backlog(self):
        post = self.enqueue(POST, 0.33)
        sitemap = self.enqueue("https://example.org/sitemap-page", 0.38, via="sitemap")
        n = scheduler.prioritize_unfetched_board_details(self.infra, self.svc, NOW)
        self.assertEqual(n, 1)
        self.assertEqual(self.prio(post), scheduler.BOARD_DETAIL_FIRST_FETCH_PRIORITY)
        self.assertGreater(self.prio(post), self.prio(sitemap))
        self.assertLess(self.prio(post), scheduler.LIVE_CALL_REFRESH_PRIORITY)
        first = scheduler.lease_next(self.infra, NOW, ["backfill"])
        self.assertEqual(first["job_id"], post)

    def test_already_fetched_board_post_is_not_lifted(self):
        self.fetched(POST)
        post = self.enqueue(POST, 0.33)
        self.assertEqual(scheduler.prioritize_unfetched_board_details(self.infra, self.svc, NOW), 0)
        self.assertEqual(self.prio(post), 0.33)

    def test_non_board_links_and_other_lanes_untouched(self):
        plain = self.enqueue("https://www.ltikorea.or.kr/kr/contents/business_trans_1_4/view.do", 0.3)
        listing = self.enqueue("https://www.arko.or.kr/board/list/4053", 0.3)
        fresh = self.enqueue("https://www.arko.or.kr/board/view/4053?cid=1", 0.145, via="refresh", budget="freshness")
        self.assertEqual(scheduler.prioritize_unfetched_board_details(self.infra, self.svc, NOW), 0)
        self.assertEqual([self.prio(j) for j in (plain, listing, fresh)], [0.3, 0.3, 0.145])

    def test_idempotent(self):
        self.enqueue(POST, 0.33)
        self.assertEqual(scheduler.prioritize_unfetched_board_details(self.infra, self.svc, NOW), 1)
        self.assertEqual(scheduler.prioritize_unfetched_board_details(self.infra, self.svc, NOW), 0)


if __name__ == "__main__":
    unittest.main()
