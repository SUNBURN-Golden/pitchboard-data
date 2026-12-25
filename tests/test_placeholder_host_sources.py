"""Placeholder hosts (2026-12-26): christs.cam.ac.uk links to "http://default/..." (a CMS placeholder host). 49 such
page sources were registered on 2026-12-25, every fetch failed robots_unreachable, and sources_never_fetched rose
152 -> 222. A dotless host name is not a public site, so these are deprioritized like other off-topic paths and are
not registered as new page sources."""
import unittest

from pbdata.collect import store
from pbdata.collect.net import off_topic_page_url


class PlaceholderHost(unittest.TestCase):
    def test_dotless_placeholder_host_is_off_topic(self):
        for u in ("http://default/event/college-open-day", "http://default/open-days-prospective-applicants/zoom-meetings",
                  "https://DEFAULT/news/third-court-library-opens", "http://default:8080/event/maths-open-day"):
            self.assertEqual("off_topic_path", off_topic_page_url(u), u)

    def test_real_hosts_and_ip_literals_kept(self):
        for u in ("https://www.christs.cam.ac.uk/about/contact", "https://munjang.or.kr/board.es?act=view&list_no=1",
                  "http://127.0.0.1:8080/submissions", "http://localhost/submissions", "https://poets.org/sites/default/files/x.pdf"):
            self.assertIsNone(off_topic_page_url(u), u)
        self.assertEqual("relative_url", off_topic_page_url("/sites/default/files/x.pdf"))

    def test_existing_placeholder_sources_are_deprioritized(self):
        from helpers import NOW, service
        svc = service()
        cols = "(source_id,canonical_url,host,source_type,authority,permission,permission_basis,permission_checked_on,max_epistemic,refresh_hours)"
        svc.execute("INSERT INTO pb_source" + cols + " VALUES('src_ph','http://default/event/college-open-day','default','official_guidelines','official_primary','allowed_public','t',?,'verified_fact',24)", (NOW[:10],))
        svc.execute("INSERT INTO pb_source" + cols + " VALUES('src_ok','https://www.christs.cam.ac.uk/about','www.christs.cam.ac.uk','official_guidelines','official_primary','allowed_public','t',?,'verified_fact',24)", (NOW[:10],))
        svc.commit()
        self.assertEqual(1, store.deprioritize_off_topic_sources(svc))
        got = dict(svc.execute("SELECT source_id, deprioritized_reason FROM pb_source WHERE source_id IN ('src_ph','src_ok')").fetchall())
        self.assertEqual("off_topic_path", got["src_ph"])
        self.assertIsNone(got["src_ok"])


if __name__ == "__main__":
    unittest.main()
