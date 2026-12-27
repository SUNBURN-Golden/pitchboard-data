"""Grant agreement period (2026-12-28): ARKO cid=1811403 prints "나. 협약기간 : 협약체결일로부터 ~ 2029.3.31.까지".
That end date is how long the agreement runs, not an application deadline; the notice's own 제출기한 was 2026-12-01,
yet the 2029 date kept the call listed as open."""
import datetime as dt
import unittest

from pbdata.collect.parse import parse_html
from pbdata.profiles import pitchboard as prof

TODAY = dt.date(2026, 12, 28)

AGREEMENT = "나. 협약기간 : 협약체결일로부터 ~ 2029.3.31.까지 ※ 협약 기간 종료일까지 담당 보조사업 정산 미완료 시 검토 후 협약기간 연장"


def page(body, title="2026년 보조사업 정산보고서 검증기관 모집 공고"):
    html = "<html><head><title>한국문화예술위원회</title></head><body><h2>%s</h2>%s</body></html>" % (
        title, "".join("<p>%s</p>" % b for b in body))
    doc = parse_html(html.encode(), "https://www.arko.or.kr/board/view/4053?cid=1811403")
    exts = prof.extract(doc)
    labs = [l for l in prof.label_doc(doc, exts, TODAY) if l.label == "recruitment"]
    closes = sorted({e.value["date"] for e in exts if e.field == "deadline.closes_on"})
    return closes, (labs[0] if labs else None)


class AgreementPeriodTests(unittest.TestCase):
    def test_agreement_period_end_is_not_a_deadline(self):
        closes, _ = page(["문학 관련 보조사업 정산 검증기관을 모집합니다.", AGREEMENT])
        self.assertNotIn("2029-03-31", closes)

    def test_passed_submission_deadline_is_kept_and_call_is_not_current(self):
        closes, lab = page([
            "문학 관련 보조사업 정산 검증기관을 모집합니다.",
            AGREEMENT,
            "가. 제출기한 : 2026년 12월 1일(화) 15:00까지 접수 분",
            "가. 모집공고 및 접수 : 2026. 11. 18.(수) ~ 2026. 12. 1(화) 15:00까지",
            "나. 접수마감 : 2026. 12. 1(화) 15:00까지 접수 분",
        ])
        self.assertEqual(["2026-12-01"], closes)
        self.assertIsNotNone(lab)
        self.assertFalse(lab.open_call_eligible)

    def test_agreement_line_that_states_a_submission_deadline_is_kept(self):
        closes, _ = page(["문학 작가 지원 공모입니다.", "협약기간 : 협약 체결 후 1년, 신청서 접수 마감 2027. 3. 5.(금)"])
        self.assertIn("2027-03-05", closes)

    def test_plain_korean_deadline_unaffected(self):
        closes, lab = page(["문학 작가를 위한 창작 지원 공모입니다.", "원고 접수 마감 : 2027년 1월 15일(금) 18:00까지"], title="2027 문학 창작 지원 공모")
        self.assertEqual(["2027-01-15"], closes)
        self.assertTrue(lab.open_call_eligible)


if __name__ == "__main__":
    unittest.main()
