"""Gap classification must still see the labels/cues of a page whose newest fetch was an unchanged refetch.

Unchanged refetches store no pb_label / pb_extraction rows, so the newest raw row of a stable page is unlabeled.
Before this fix every gap on such a site fell into not_extracted ("never inspected")."""
import unittest

from pbdata.collect import gaps, store
from pbdata.profiles import pitchboard as prof

from helpers import NOW, add_outlet, add_source, service

EXEC = "exec-1+" + prof.EXTRACTOR_VERSION + "+parse-1"


class GapUnchangedLabelsTest(unittest.TestCase):
    def setUp(self):
        self.svc = service()
        self.outlet = add_outlet(self.svc, "Stable Review")
        self.src = add_source(self.svc, "https://stable.example/submit", outlet=self.outlet)

    def raw(self, change, text_hash="t1", exec_version=EXEC, url="https://stable.example/submit", fetched_at=NOW):
        return store.insert_raw(self.svc, fetched_at, source_id=self.src, url=url, kind="html", fetch_method="html",
                                outcome="ok", change_state=change, text_hash=text_hash, extractor_version=exec_version, fetched_at=fetched_at)

    def label(self, raw_id, label="rules", status="n/a", version=None):
        self.svc.execute("INSERT INTO pb_label(label_id,raw_id,label,basis,status,labeler_version,created_at) VALUES(?,?,?,?,?,?,?)",
                         ("lab_" + raw_id + label, raw_id, label, "claim", status, version or prof.LABELER_VERSION, NOW))

    def cue(self, raw_id, pred):
        self.svc.execute("INSERT INTO pb_extraction(extraction_id,raw_id,field,value_state,value_json,excerpt,extractor,extractor_version,created_at)"
                         " VALUES(?,?,?,?,?,?,?,?,?)",
                         ("ext_" + raw_id + pred, raw_id, "signal.cue", "not_inspected", '{"for": "%s"}' % pred, "deadline", "rules",
                          prof.EXTRACTOR_VERSION, NOW))

    def classes(self):
        gaps.compute_gaps(self.svc, self.outlet, "us-en-lit", NOW)
        return {r["predicate"]: r["gap_class"] for r in self.svc.execute("SELECT predicate, gap_class FROM pb_gap WHERE state='open'")}

    def test_unchanged_refetch_inherits_relevant_label_and_gap_is_absent(self):
        first = self.raw("new")
        self.label(first, "rules")
        self.raw("unchanged", fetched_at="2026-10-28T00:00:00Z")
        cls = self.classes()
        self.assertTrue(cls)
        self.assertEqual(set(cls.values()), {"absent_in_source"})

    def test_unchanged_refetch_inherits_cue_and_gap_stays_not_extracted(self):
        first = self.raw("new")
        self.label(first, "rules")
        self.cue(first, "deadline.closes_on")
        self.raw("unchanged", fetched_at="2026-10-28T00:00:00Z")
        cls = self.classes()
        self.assertEqual(cls["deadline.closes_on"], "not_extracted")
        self.assertEqual(cls["fee.submission"], "absent_in_source")

    def test_changed_content_does_not_inherit(self):
        first = self.raw("new", text_hash="t1")
        self.label(first, "rules")
        self.raw("changed", text_hash="t2", fetched_at="2026-10-28T00:00:00Z")
        self.assertEqual(set(self.classes().values()), {"not_extracted"})

    def test_twin_from_older_labeler_is_not_used(self):
        first = self.raw("new")
        self.label(first, "rules", version="pb-labels-3")
        self.raw("unchanged", fetched_at="2026-10-28T00:00:00Z")
        self.assertEqual(set(self.classes().values()), {"not_extracted"})

    def test_twin_from_other_executor_version_is_not_used(self):
        first = self.raw("new", exec_version="exec-1+pb-rules-7+parse-1")
        self.label(first, "rules")
        self.raw("unchanged", fetched_at="2026-10-28T00:00:00Z")
        self.assertEqual(set(self.classes().values()), {"not_extracted"})

    def test_non_relevant_label_on_twin_keeps_not_extracted(self):
        first = self.raw("new")
        self.label(first, "results")
        self.raw("unchanged", fetched_at="2026-10-28T00:00:00Z")
        self.assertEqual(set(self.classes().values()), {"not_extracted"})


if __name__ == "__main__":
    unittest.main()
