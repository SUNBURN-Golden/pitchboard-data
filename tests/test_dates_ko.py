"""Korean deadline phrasing: application-period labels, ranges whose start carries a 24h time, '18:00까지' times."""
import unittest

from pbdata.collect.dates import find_dates
from pbdata.collect.parse import Doc, Segment
from pbdata.profiles import pitchboard as prof


def deadlines(text):
    exts = prof.extract(Doc("html", segments=[Segment(0, "p", text)]))
    return {e.field: e.value for e in exts if e.field.startswith("deadline.")}


class KoreanDeadlineTests(unittest.TestCase):
    def test_application_period_label_with_range(self):
        d = deadlines("신청기간 | 2026. 9. 14.(월) ~ 10. 16.(금) 23:59:59 (한국 표준시간 기준)")
        self.assertEqual(d["deadline.opens_on"]["date"], "2026-09-14")
        self.assertEqual(d["deadline.closes_on"]["date"], "2026-10-16")
        self.assertEqual(d["deadline.closes_on"]["time"], "23:59")
        self.assertEqual(d["deadline.closes_on"]["tz_source"], "unknown")   # '한국 표준시간' is not guessed into an offset

    def test_jiwon_jeopsu_with_explicit_kst(self):
        d = deadlines("지원접수 | 2026. 9. 14.(월) ~ 10. 16.(금) 23:59:59 (KST)")
        self.assertEqual(d["deadline.closes_on"]["date"], "2026-10-16")
        self.assertEqual(d["deadline.closes_on"]["tz_source"], "explicit")
        self.assertEqual(d["deadline.closes_on"]["utc_offset_hours"], 9.0)

    def test_range_start_with_time_before_separator(self):
        hits = find_dates("◦ 입력 기간 : 2026. 8. 31.(월) 10:00 ~ 9. 18.(금) 17:00 (한국 시간)")
        self.assertEqual([h.iso for h in hits], ["2026-08-31", "2026-09-18"])
        self.assertEqual(hits[0].time, "10:00")
        self.assertEqual(hits[1].time, "17:00")
        self.assertFalse(hits[1].year_explicit)

    def test_bare_label_followed_by_date(self):
        d = deadlines("신청 2026. 9. 15.(화) ~ 9. 28.(월) 13:00 / QR코드 또는 신청 링크")
        self.assertEqual(d["deadline.closes_on"]["date"], "2026-09-28")
        self.assertEqual(d["deadline.closes_on"]["time"], "13:00")

    def test_kkaji_24h_time(self):
        d = deadlines("원고 마감: 2026년 11월 30일(월) 18:00까지 이메일 접수")
        self.assertEqual(d["deadline.closes_on"], {"date": "2026-11-30", "tz_source": "unknown", "time": "18:00"})

    def test_korean_hour_times(self):
        cases = {
            "원고 마감: 2026년 12월 15일(화) 18시까지 우편 접수": "18:00",
            "접수 마감 2026. 12. 15. 오후 3시": "15:00",
            "2026.12.15 오후 6시 30분까지 도착분에 한함": "18:30",
            "2027년 1월 7일(목) 자정(밤 11시 59분, 한국시간)에 마감": "23:59",
            "2026년 10월 1일 오전 10시부터 선착순 접수": "10:00",
            "2026년 10월 1일 오전 12시 마감": "00:00",
        }
        for text, want in cases.items():
            with self.subTest(text=text):
                self.assertEqual(find_dates(text)[0].time, want)

    def test_korean_hour_not_guessed(self):
        for text in ("마감 2026년 12월 15일 5시까지",          # bare 5시: morning or afternoon
                     "마감 2026년 12월 15일 밤 12시",           # midnight of which day
                     "2026년 12월 15일 마감, 시 5편 이상",       # 시 = poem
                     "2026년 12월 15일 마감 (분량 2시간 이내 영상)",
                     "2026년 12월 15일 16시상식"):
            with self.subTest(text=text):
                self.assertIsNone(find_dates(text)[0].time)

    def test_korean_hour_not_taken_from_next_date(self):
        hits = find_dates("접수 2026. 12. 1. ~ 12. 15. 오후 5시")
        self.assertIsNone(hits[0].time)
        self.assertEqual(hits[1].time, "17:00")

    def test_weekday_places_yearless_korean_date(self):
        cases = [("접수 기간 11. 13.(금) ~ 11. 30.(월) 18:00까지", [2026], ["2026-11-13", "2026-11-30"]),
                 ("12/18(금) 마감", [2026], ["2026-12-18"]),
                 ("발송 마감일 : 9월 22일(화) 낮 12시", [2026], ["2026-09-22"]),
                 ("대본공모 2027.1.5.(화)~1.28.(목) 15:00까지", None, ["2027-01-05", "2027-01-28"]),
                 ("마감 1월 8일(금요일)", [2026], ["2027-01-08"]),          # posted in 2026, closes early next year
                 ("접수 마감 11. 30.(월)", [2027], ["2026-11-30"])]          # '2027 레지던시' recruited in 2026
        for text, refs, want in cases:
            with self.subTest(text=text):
                hits = find_dates(text, refs)
                self.assertEqual([h.iso for h in hits], want)
                self.assertFalse(hits[-1].year_explicit)

    def test_weekday_date_not_guessed(self):
        for text, refs in (("12/18(금) 마감", None),                  # no year anywhere: never placed
                           ("12/18(화) 마감", [2026]),                # 2025-12-18 Thu, 2026 Fri, 2027 Sat: no Tuesday
                           ("12/18(금) 마감", [2025, 2027]),          # both references agree on 2026 -> placed once
                           ("지난 10월 7일(수)부터 11일(일)까지 열린 도서전", [2026]),   # past-event report
                           ("9월 11일(금)부터 20일(일)까지 축제를 개최했다", [2026]),     # lone start
                           ("셋째 날인 10월 23일(금)에는 문화유산을 찾았다", [2026])):  # no period cue
            with self.subTest(text=text):
                got = [h.iso for h in find_dates(text, refs)]
                if refs == [2025, 2027]:
                    self.assertEqual(got, ["2026-12-18"])
                else:
                    self.assertEqual(got, [])

    def test_weekday_date_ambiguous_refs(self):
        # 2020-12-18 and 2026-12-18 are both Fridays; references 2020 and 2026 would place it twice -> not placed
        self.assertEqual(find_dates("12/18(금) 마감", [2020, 2026]), [])

    def test_weekday_date_extracted_with_page_year(self):
        doc = Doc("html", title="2026 신인 공모", segments=[Segment(0, "p", "원고 마감: 12/18(금) 오후 6시까지")])
        closes = [e.value for e in prof.extract(doc) if e.field == "deadline.closes_on"]
        self.assertEqual(closes[0]["date"], "2026-12-18")
        self.assertEqual(closes[0]["time"], "18:00")

    def test_time_range_is_not_a_date_range(self):
        hits = find_dates("일시 2026. 9. 30.(수) 14:00–18:00")
        self.assertEqual([h.iso for h in hits], ["2026-09-30"])
        self.assertEqual(hits[0].time, "14:00")

    def test_not_deadlines(self):
        self.assertEqual(deadlines("신청 방법은 홈페이지 참조, 2026.10.01 게시"), {})
        self.assertEqual(deadlines("선정발표 : 2026년 10월 12일(월) 문자 및 이메일 개별 안내"), {})
        self.assertEqual(deadlines("지원 기간 석사 2년, 박사 3년"), {})
        self.assertEqual(deadlines("신청: ~ 9. 28.(월) 13:00까지"), {})          # no explicit year -> nothing

    def test_ratio_like_numbers_are_not_times(self):
        hits = find_dates("마감 2026.11.30 ① 해외출판사와 1:1 저작권 면담")
        self.assertIsNone(hits[0].time)

    def test_english_am_pm_unchanged(self):
        d = deadlines("Deadline: November 15, 2026, 11:59 p.m. EST")
        self.assertEqual(d["deadline.closes_on"]["time"], "23:59")
        self.assertEqual(d["deadline.closes_on"]["utc_offset_hours"], -5.0)

    def test_excerpt_reparse_reproduces_value(self):
        # the deterministic verifier re-runs the rules on the stored excerpt; the new cues must reproduce on it
        text = "지원접수 | 2026. 9. 14.(월) ~ 10. 16.(금) 23:59:59 (KST)"
        e = [x for x in prof.extract(Doc("html", segments=[Segment(0, "p", text)])) if x.field == "deadline.closes_on"][0]
        again = [x for x in prof.extract(Doc("html", segments=[Segment(0, "p", e.excerpt)])) if x.field == "deadline.closes_on"][0]
        self.assertEqual(e.value, again.value)


if __name__ == "__main__":
    unittest.main()
