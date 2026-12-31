"""Off-site call detail links (2027-01-01). ARKO's 문예진흥기금 공모 board (arko.or.kr/board/list/4013) links each call
card only to ARKO's grant platform artnuri.or.kr (e.g. 2027년 공연예술창작산실(대본공모), 2027.01.05 ~ 2027.01.28), which
the same-site-only follow rule dropped, so Korean open calls stayed 0. Only allowlisted host+path pairs may be followed."""
import datetime as dt
import types
import unittest

from pbdata.collect import collector, parse, scheduler
from pbdata.profiles import pitchboard as prof

LIST = "https://www.arko.or.kr/board/list/4013?bid=463&sf_icon_category=cw00000019&page=3"
DETAIL = "https://artnuri.or.kr/crawler/info/view.do?key=2301170002&encData=abc%2Bdef"
SITE = {"target_id": "pitchboard", "site_outlet": "out_arko", "source_id": "src_arko", "origin": "https://www.arko.or.kr",
        "canonical_url": "https://www.arko.or.kr/", "owner_name": "한국문화예술위원회"}

LIST_HTML = """<html><head><title>문예진흥기금 공모</title></head><body>
<a href="https://artnuri.or.kr/">문화예술 지원사업</a>
<a href="https://example.com/crawler/info/view.do?id=1">2027년 외부 공모 2027.01.05 ~ 2027.01.28</a>
<ul class="cardBdList"><li><a href="%s" target="_blank" title="2027년 공연예술창작산실(대본공모) 새창열림">
<span class="state green">예정</span><span class="tit">2027년 공연예술창작산실(대본공모)</span>
<span class="con">연극, 창작뮤지컬, 창작오페라 분야 우수 작품 발굴</span>
<span class="date">2027.01.05 ~ 2027.01.28</span><span class="btn blank">상세보기</span></a></li></ul>
</body></html>""" % DETAIL.replace("&", "&amp;")

DETAIL_HTML = """<html><head><title>아트누리 | 지원사업 찾기</title></head><body>
<a href="https://artnuri.or.kr/crawler/info/list.do?page=2">2027년 지원사업 공모 목록 다음</a>
<a href="https://artnuri.or.kr/crawler/info/view.do?key=2301170002&amp;encData=zzz">2027년 다른 공모 지원사업</a>
<h2>2027년 공연예술창작산실(대본공모)</h2>
<p>주관기관 한국문화예술위원회</p><p>지원대상 개인</p><p>신청기간 2027-01-05 ~ 2027-01-28</p>
<p>분야 연극 뮤지컬 음악</p>
<a href="https://artnuri.or.kr/files/2027_daebon_gonggo.pdf">(공고문) 공연예술창작산실(대본공모).pdf</a>
</body></html>"""


class _Ctx:
    limits = {}
    run_tag = "t"
    infra = None
    svc = None


class OffsiteDetailTests(unittest.TestCase):
    def follow(self, html, url):
        enq = []
        orig_enqueue, orig_sns = collector.scheduler.enqueue, collector._sns_lead
        collector.scheduler.enqueue = lambda infra, kind, lane, payload, *a, **k: enq.append(payload)
        collector._sns_lead = lambda *a, **k: None
        try:
            r = types.SimpleNamespace(doc=parse.parse_html(html.encode(), url), exts=[], url=url)
            collector._follow(_Ctx(), r, SITE, "src_arko", url, 1, "2027-01-01T00:00:00Z", 0)
        finally:
            collector.scheduler.enqueue, collector._sns_lead = orig_enqueue, orig_sns
        return enq

    def test_allowlist_is_host_and_path_specific(self):
        ok = collector.offsite_detail_ok
        self.assertTrue(ok(DETAIL, LIST))
        self.assertTrue(ok(DETAIL.replace("://artnuri", "://www.artnuri"), "https://arko.or.kr/board/list/4013"))
        self.assertFalse(ok("https://artnuri.or.kr/", LIST))                                   # nav link to the platform root
        self.assertFalse(ok("https://artnuri.or.kr/crawler/info/list.do", LIST))               # other paths on the host
        self.assertFalse(ok("https://example.com/crawler/info/view.do?id=1", LIST))           # other hosts
        self.assertFalse(ok(DETAIL, "https://www.sfac.or.kr/opensquare/notice/notice_list.do"))  # host is tied to its source
        self.assertFalse(ok("javascript:void(0)", LIST))

    def test_arko_list_follows_artnuri_detail_only(self):
        urls = [p["url"] for p in self.follow(LIST_HTML, LIST)]
        self.assertIn(DETAIL, urls)
        self.assertNotIn("https://artnuri.or.kr/", urls)
        self.assertFalse([u for u in urls if "example.com" in u])
        payload = next(p for p in self.follow(LIST_HTML, LIST) if p["url"] == DETAIL)
        self.assertEqual((payload["site_source_id"], payload["via"]), ("src_arko", "link"))   # belongs to the ARKO site

    def test_offsite_detail_page_follows_attachments_only(self):
        enq = self.follow(DETAIL_HTML, DETAIL)
        self.assertEqual([p["via"] for p in enq], ["attachment"])
        self.assertTrue(enq[0]["url"].endswith("2027_daebon_gonggo.pdf"))

    def test_same_site_follow_unchanged(self):
        html = '<html><body><a href="/board/view/4053?cid=1">2027 문학 공모 안내</a></body></html>'
        urls = [p["url"] for p in self.follow(html, "https://www.arko.or.kr/board/list/4053")]
        self.assertTrue(any("/board/view/4053" in u for u in urls))

    def test_detail_page_yields_open_writing_call(self):
        doc = parse.parse_html(DETAIL_HTML.encode(), DETAIL)
        exts = prof.extract(doc)
        self.assertIn("2027-01-28", {e.value["date"] for e in exts if e.field == "deadline.closes_on" and e.value})
        labels = prof.label_doc(doc, exts, dt.date(2027, 1, 1))
        self.assertTrue(any(l.label == "recruitment" and l.open_call_eligible for l in labels))

    def test_artnuri_detail_gets_board_detail_first_fetch(self):
        self.assertTrue(scheduler.BOARD_DETAIL_RE.search(DETAIL))
        self.assertFalse(scheduler.BOARD_DETAIL_RE.search("https://artnuri.or.kr/crawler/info/list.do"))


if __name__ == "__main__":
    unittest.main()
