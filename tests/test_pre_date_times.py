"""Pre-date deadline times (e.g. '11:59 p.m. EST on Friday, Feb. 5, 2027', '17:00 Friday 8 January 2027')."""
import unittest

from pbdata.collect.dates import find_dates
from pbdata.collect.parse import Doc, Segment
from pbdata.profiles import pitchboard as prof


def closes(text):
    exts = [e for e in prof.extract(Doc("html", segments=[Segment(0, "p", text)])) if e.field == "deadline.closes_on"]
    return exts[0].value if exts else None


class PreDateTimeTests(unittest.TestCase):
    def test_en_ampm_with_tz_before_date(self):
        cases = [
            ("All nominations must be submitted online no later than 11:59 p.m. EST on Friday, Feb. 5, 2027.",
             "2027-02-05", "23:59", "explicit", -5.0),
            ("Deadline: 6pm GMT on Friday 29 January 2027",
             "2027-01-29", "18:00", "explicit", 0.0),
            ("Please contact us before the 6pm GMT deadline on Friday 29 January 2027.",
             "2027-01-29", "18:00", "explicit", 0.0),
            ("The submission deadline is 5:00 p.m. (PST) on Friday, November 20, 2026.",
             "2026-11-20", "17:00", "explicit", -8.0),
            ("Applications are due by 11:59 PM MST on January 8, 2027.",
             "2027-01-08", "23:59", "explicit", -7.0),
            ("Deadline: entries must be submitted online (11:59 pm EST) or postmarked by April 30, 2027.",
             "2027-04-30", "23:59", "explicit", -5.0),
        ]
        for text, day, tm, tzs, off in cases:
            with self.subTest(text=text):
                v = closes(text)
                self.assertIsNotNone(v)
                self.assertEqual(v["date"], day)
                self.assertEqual(v.get("time"), tm)
                self.assertEqual(v["tz_source"], tzs)
                self.assertEqual(v.get("utc_offset_hours"), off)

    def test_pre_date_without_explicit_tz_abbreviation(self):
        cases = [
            ("Submission Deadline : 17:00 Friday 8 January 2027 (Korean Standard Time)", "2027-01-08", "17:00"),
            ("The submissions portal closes at 11:59 pm Eastern Time on December 15, 2026.", "2026-12-15", "23:59"),
            ("Incomplete applications received after the deadline of 5pm on Tuesday 14 April 2026.", "2026-04-14", "17:00"),
            ("Registration Deadline for State Subsidy, 5pm | May 30, 2024", "2024-05-30", "17:00"),
        ]
        for text, day, tm in cases:
            with self.subTest(text=text):
                v = closes(text)
                self.assertIsNotNone(v)
                self.assertEqual(v["date"], day)
                self.assertEqual(v.get("time"), tm)
                self.assertEqual(v["tz_source"], "unknown")

    def test_pre_date_24h_with_post_date_tz(self):
        v = closes("Submission Deadline : 17:00 Friday 8 January 2027 (KST)")
        self.assertEqual(v["date"], "2027-01-08")
        self.assertEqual(v.get("time"), "17:00")
        self.assertEqual(v["tz_source"], "explicit")
        self.assertEqual(v.get("utc_offset_hours"), 9.0)

    def test_post_date_time_still_wins(self):
        hits = find_dates("Doors open at 5:00 pm; submissions close May 15, 2027 at 11:59 pm EST")
        self.assertEqual(hits[0].time, "23:59")
        self.assertEqual(hits[0].tz, "EST")

    def test_range_start_time_does_not_leak_to_end_date(self):
        hits = find_dates("접수 기간 : 2026. 9. 14.(월) 10:00 ~ 10. 16.(금)")
        self.assertEqual([h.iso for h in hits], ["2026-09-14", "2026-10-16"])
        self.assertEqual(hits[0].time, "10:00")
        self.assertIsNone(hits[1].time)

    def test_prior_sentence_time_does_not_leak(self):
        for text in (
            "Office hours end at 5:00 pm. Submissions close May 15, 2027.",
            "Workshop runs 14:00-16:00; applications due June 1, 2027.",
            "2026-09-14 10:00 to 2026-09-16",
        ):
            with self.subTest(text=text):
                hits = find_dates(text)
                self.assertIsNone(hits[-1].time)

    def test_excerpt_reparse_reproduces_pre_date_time(self):
        text = "All nominations must be submitted online no later than 11:59 p.m. EST on Friday, Feb. 5, 2027."
        e = [x for x in prof.extract(Doc("html", segments=[Segment(0, "p", text)])) if x.field == "deadline.closes_on"][0]
        again = [x for x in prof.extract(Doc("html", segments=[Segment(0, "p", e.excerpt)])) if x.field == "deadline.closes_on"][0]
        self.assertEqual(e.value, again.value)


if __name__ == "__main__":
    unittest.main()
