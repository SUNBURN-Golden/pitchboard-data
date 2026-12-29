"""University institutional statistics (IPEDS, institutional research) are not writing calls.
2026-12-30: never-fetched hope.edu graduation-rate reports remained in sources_never_fetched after empty OCR results."""
import unittest

from pbdata.collect import store
from pbdata.collect.net import off_topic_page_url


STATS = (
    "https://hope.edu/offices/data-assessment-accreditation/institutional-research/resources/external-surveys/ipeds/graduation-rate/2013-14-ipeds-graduation-rate",
    "https://example.edu/ir/2018-19_IPEDS_Graduation_Rates.pdf",
    "https://example.edu/office-of-institutional-research/factbook",
    "https://example.ac.uk/institutional-effectiveness/report.pdf",
    "https://example.edu/about/common-data-set/2026",
    "https://example.edu/data-assessment-accreditation/",
)


class InstitutionalStatisticsSources(unittest.TestCase):
    def test_university_statistics_are_off_topic(self):
        for u in STATS:
            self.assertEqual("off_topic_path", off_topic_page_url(u), u)

    def test_writing_and_unrelated_paths_are_kept(self):
        for u in (
            "https://example.edu/institutional-research/poetry-contest",
            "https://example.edu/ipeds/writing-fellowship",
            "https://example.edu/submissions",
            "https://www.arko.or.kr/board/list/4013?bid=463",
            "https://example.org/blog/what-ipeds-means",
            "https://example.edu/blog/research-about-ipeds",
            "https://example.edu/about?ref=ipeds",
            "https://example.org/institutional-research/open-call",
        ):
            self.assertIsNone(off_topic_page_url(u), u)

    def test_existing_never_fetched_sources_are_deprioritized_with_guards(self):
        from helpers import NOW, service
        svc = service()
        cols = "(source_id,canonical_url,host,source_type,authority,permission,permission_basis,permission_checked_on,max_epistemic,refresh_hours)"
        rows = [("src_stats", STATS[0], "hope.edu", "official_guidelines"),
                ("src_fetched", STATS[1], "example.edu", "official_guidelines"),
                ("src_manual", STATS[2], "example.edu", "manual_clip"),
                ("src_writing", "https://example.edu/ipeds/writing-fellowship", "example.edu", "official_guidelines")]
        for sid, url, host, typ in rows:
            svc.execute("INSERT INTO pb_source" + cols + " VALUES(?,?,?,?,'official_primary','allowed_public','t',?,'verified_fact',24)",
                        (sid, url, host, typ, NOW[:10]))
        svc.execute("UPDATE pb_source SET last_success_at=? WHERE source_id='src_fetched'", (NOW,))
        svc.commit()
        self.assertEqual(1, store.deprioritize_off_topic_sources(svc))
        got = dict(svc.execute("SELECT source_id, deprioritized_reason FROM pb_source WHERE source_id IN ('src_stats','src_fetched','src_manual','src_writing')").fetchall())
        self.assertEqual({"src_stats": "off_topic_path", "src_fetched": None, "src_manual": None, "src_writing": None}, got)
        self.assertEqual(0, store.deprioritize_off_topic_sources(svc))


if __name__ == "__main__":
    unittest.main()
