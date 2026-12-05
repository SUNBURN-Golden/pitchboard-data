"""signal.cue precision (12-06): a cue keeps a gap classed not_extracted and re-queued for gap_fill, so it needs the
submission/entry sense of the word. UI chrome and unrelated senses ("× Close Menu", "International Programs",
"pays tribute", "Tuition & Fees", "Ai Weiwei", "University President") must not be cues."""
import unittest

from pbdata.collect.parse import Doc, Segment
from pbdata.profiles import pitchboard as prof


def cues(*texts):
    segs = [Segment(i, "p", t) for i, t in enumerate(texts)]
    return sorted({e.value["for"] for e in prof.extract(Doc("html", segments=segs)) if e.field == "signal.cue"})


def seen(text):
    """Fields the page is known to talk about: read by a rule, or flagged by a cue for a rule to miss."""
    exts = prof.extract(Doc("html", segments=[Segment(0, "p", text)]))
    return {e.value["for"] if e.field == "signal.cue" else e.field for e in exts}


class FieldCueNoiseTests(unittest.TestCase):
    def test_ui_chrome_and_other_senses_are_not_cues(self):
        for t in ("× Close Menu", "Open mobile menuClose mobile menu", "Search this site Close the search box × Search",
                  "to hold each moment close as a sand flea", "International Admissions", "APSA-PSA International Partnerships Award",
                  "University President", "Senior Vice President for Academic Affairs", "Griffith Review pays respect to the Elders",
                  "The march pays tribute to those killed", "Billing & Payment Home Page", "Tuition & Fees", "Admission Fee",
                  "Ai Weiwei was arrested in Beijing", "AI Hub", "Seagraves leads national charge in AI-powered real estate innovation",
                  "Submissions are currently closed.", "Entries feed", "The event is free and open to the public."):
            self.assertEqual(cues(t), [], t)


class FieldCueRecallTests(unittest.TestCase):
    def check(self, text, pred):
        self.assertIn(pred, seen(text), text)

    def test_deadline(self):
        for t in ("Submissions close on May 1.", "Entries will close at midnight.", "Nominations open Sep. 16 and close Sep. 30.",
                  "We may close before the end of the period if we receive more than 500 stories.",
                  "Interviews will be held shortly after the close of the application window.", "The deadline is soon.", "접수 마감 안내"):
            self.check(t, "deadline.closes_on")

    def test_fee(self):
        for t in ("There is no submission fee.", "Geist offers no-fee general submissions for Black writers.",
                  "A non-refundable entry and review fee of 25 USD is required.", "Submissions require a $25 fee.", "응모료 없음"):
            self.check(t, "fee.submission")

    def test_compensation(self):
        for t in ("We pay $50 per poem.", "We pay all our contributors.", "At this time, we cannot offer payment for your work.",
                  "If your work is accepted, we are able to pay fees to both the writer and translator.", "Payment on publication.", "원고료 지급"):
            self.check(t, "compensation.rate")

    def test_policy_ai(self):
        for t in ("No AI-generated work.", "You must not have used AI to generate any of the writing.",
                  "We do not accept work created with generative tools.", "책임있는 AI 활용에 대한 안내", "생성형 AI 사용 금지"):
            self.check(t, "policy.ai")

    def test_eligibility_region(self):
        for t in ("Open to writers worldwide.", "This prize is for British citizens or British residents.",
                  "Students must reside in the Greater Lafayette area.", "open to India-based translators only", "응모 자격: 국내 거주자"):
            self.check(t, "eligibility.region")


if __name__ == "__main__":
    unittest.main()
