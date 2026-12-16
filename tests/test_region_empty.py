"""eligibility.region stayed EMPTY (never classified) when a stored region cue said nothing about region.

12-17: 38 of 90 outlet cells for eligibility.region had no fact at all. Their gaps were not_extracted because a stored
signal.cue for eligibility.region existed: bare "Eligibility"/"eligible"/"자격" headings, "worldwide" in unrelated prose,
"President of" (matched by "resident of"), or cues written by older, noisier cue rules (EXTRACTOR_VERSION was not bumped
when cues were tightened on 12-06). A gap classed not_extracted never records the honest 'not stated' fact."""
import unittest

from pbdata.collect import gaps, store
from pbdata.collect.parse import Doc, Segment
from pbdata.profiles import pitchboard as prof

from helpers import NOW, add_outlet, add_revision, add_source, service

EXEC = "exec-1+" + prof.EXTRACTOR_VERSION + "+parse-1"


def cues(text):
    return {e.value["for"] for e in prof.extract(Doc("html", segments=[Segment(0, "p", text)])) if e.field == "signal.cue"}


def region(text):
    return [(e.value_state, e.value) for e in prof.extract(Doc("html", segments=[Segment(0, "p", text)])) if e.field == "eligibility.region"]


class RegionCueSenseTests(unittest.TestCase):
    def test_non_region_eligibility_mentions_are_not_region_cues(self):
        for t in ("Eligibility", "Who is eligible for the the contest?", "2025 Award Eligibility Post",
                  "출품자격", "지원신청자격", "The Sarabande Open: Open to All",
                  "says Director and President of the Academy Museum of Motion Pictures",
                  "The Ireland-lensed movie is coming to the scream streamer's platforms worldwide, as well as U.S. theaters.",
                  "spotlights some of the genre's greatest entries from outside of the studio system"):
            self.assertNotIn("eligibility.region", cues(t), t)

    def test_geographic_mentions_stay_region_cues(self):
        for t in ("This prize is for British citizens or British residents.", "Students must reside in the Greater Lafayette area.",
                  "open to India-based translators only", "Open to writers worldwide.",
                  "Griffith Review Contributors Circle members who are Australian or New Zealand citizens or residents are eligible",
                  "For short stories, a maximum of 10,000 words for non-subscribers and non-Australian/New Zealand residents",
                  "Interzone is open to unsolicited submissions of fiction from everyone, whoever or wherever you are.",
                  "외국인 참가자는 추후 FilmFreeway 영어 페이지에서 소정의 참가비를 결제하고 접수 가능할 예정이며",
                  "응모 자격: 국내 거주자"):
            seen = cues(t) | {e.field for e in prof.extract(Doc("html", segments=[Segment(0, "p", t)]))}
            self.assertIn("eligibility.region", seen, t)


class WhereverWorldwideTests(unittest.TestCase):
    def test_whoever_or_wherever_you_are_is_worldwide(self):
        r = region("Interzone is open to unsolicited submissions of fiction from everyone, whoever or wherever you are.")
        self.assertEqual(r, [("explicitly_none", {"scope": "worldwide"})])

    def test_wherever_in_the_process_is_not_region(self):
        self.assertEqual(region("Submissions from everyone are read blind, wherever you are in the process."), [])


class StoredRegionCueTests(unittest.TestCase):
    def setUp(self):
        self.svc = service()
        self.outlet = add_outlet(self.svc, "Cue Review")
        self.src = add_source(self.svc, "https://cue.example/submit", outlet=self.outlet)
        self.raw = store.insert_raw(self.svc, NOW, source_id=self.src, url="https://cue.example/submit", kind="html",
                                    fetch_method="html", outcome="ok", change_state="new", text_hash="t1",
                                    extractor_version=EXEC, fetched_at=NOW)
        add_revision(self.svc, self.src, content_hash="t1")
        self.svc.execute("INSERT INTO pb_label(label_id,raw_id,label,basis,status,labeler_version,created_at) VALUES(?,?,?,?,?,?,?)",
                         ("lab_" + self.raw, self.raw, "rules", "claim", "n/a", prof.LABELER_VERSION, NOW))

    def ext(self, field, excerpt, pred=None, key=""):
        self.svc.execute("INSERT INTO pb_extraction(extraction_id,raw_id,field,value_state,value_json,excerpt,extractor,extractor_version,created_at)"
                         " VALUES(?,?,?,?,?,?,?,?,?)",
                         ("ext_" + self.raw + field + key, self.raw, field, "not_inspected" if field == "signal.cue" else "stated",
                          '{"for": "%s"}' % pred if pred else "{}", excerpt, "rules", prof.EXTRACTOR_VERSION, NOW))

    def region_gap(self):
        gaps.compute_gaps(self.svc, self.outlet, "us-en-lit", NOW)
        return self.svc.execute("SELECT gap_class FROM pb_gap WHERE subject_id=? AND predicate='eligibility.region'", (self.outlet,)).fetchone()[0]

    def region_fact(self):
        r = self.svc.execute("SELECT value_state FROM pb_fact WHERE subject_id=? AND predicate='eligibility.region' AND superseded_at IS NULL",
                             (self.outlet,)).fetchone()
        return r[0] if r else None

    def test_stale_or_non_region_cue_no_longer_blocks_not_stated(self):
        self.ext("signal.cue", "University President", "eligibility.region")
        self.assertEqual(self.region_gap(), "absent_in_source")
        self.assertEqual(self.region_fact(), "not_stated_in_inspected_scope")

    def test_bare_eligibility_heading_no_longer_blocks_not_stated(self):
        self.ext("signal.cue", "Eligibility", "eligibility.region")
        self.assertEqual(self.region_gap(), "absent_in_source")

    def test_geographic_cue_keeps_not_extracted(self):
        self.ext("signal.cue", "Eligibility: entrants must be British residents.", "eligibility.region")
        self.assertEqual(self.region_gap(), "not_extracted")
        self.assertIsNone(self.region_fact())

    def test_region_wording_stored_under_another_field_keeps_not_extracted(self):
        self.ext("signal.cue", "출품자격", "eligibility.region")
        self.ext("signal.cue", "외국인 참가자는 추후 FilmFreeway 영어 페이지에서 소정의 참가비를 결제하고 접수 가능할 예정이며", "fee.submission", "fee")
        self.assertEqual(self.region_gap(), "not_extracted")
        self.assertIsNone(self.region_fact())

    def test_other_predicates_still_count_stored_cues_as_before(self):
        self.ext("signal.cue", "× Close Menu", "deadline.closes_on")
        gaps.compute_gaps(self.svc, self.outlet, "us-en-lit", NOW)
        cls = {r["predicate"]: r["gap_class"] for r in self.svc.execute("SELECT predicate, gap_class FROM pb_gap WHERE state='open'")}
        self.assertEqual(cls.get("deadline.closes_on"), "not_extracted")


if __name__ == "__main__":
    unittest.main()
