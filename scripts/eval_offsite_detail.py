"""Off-site detail-link eval (ARKO 문예진흥기금 공모 board -> artnuri.or.kr detail pages).
Stage 'fetch': fetch list pages + every row's detail page once with the repo Fetcher (robots respected), cache to DIR.
Stage 'eval': replay cached pages through collector._follow (production follow decision) and the profile extractor/labeler.
A row counts as collected iff _follow enqueues its detail link AND the detail page yields deadline.closes_on == the row's list end date.
Open writing call = collected + a recruitment label with open_call_eligible."""
import datetime as dt, hashlib, html, json, os, re, sqlite3, sys, types
# usage: eval_offsite_detail.py fetch|eval CACHE_DIR [SRC_DIR]  (SRC_DIR: the pbdata tree to evaluate, default ../src)
sys.path.insert(0, sys.argv[3] if len(sys.argv) > 3 else os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src"))
from pbdata import db
from pbdata.collect import collector, parse, net
from pbdata.profiles import pitchboard as prof

DIR = sys.argv[2]
LISTS = ["https://www.arko.or.kr/board/list/4013?bid=463&sf_icon_category=cw00000019&page=%d" % p for p in range(1, 6)] + \
        ["https://www.arko.or.kr/board/list/4013?bid=463&sf_icon_category=cw00000019&searchField=title&searchValue=%EC%B0%BD%EC%9E%91%EC%82%B0%EC%8B%A4"]
TODAY = dt.date(2027, 1, 1)

def key(u): return hashlib.sha1(u.encode()).hexdigest()[:16]
def cache_get(u):
    p = os.path.join(DIR, key(u) + ".json")
    return json.load(open(p)) if os.path.exists(p) else None

def rows_of(body):
    out = []
    for m in re.finditer(r'<li>\s*<a href="(https?://[^"]+)"[^>]*title="([^"]*)"[\s\S]*?<span class="date">\s*([\d.]+)\s*~\s*([\d.]+)\s*</span>', body):
        out.append({"href": html.unescape(m.group(1)), "title": html.unescape(m.group(2)).replace(" 새창열림", ""),
                    "start": m.group(3).replace(".", "-"), "end": m.group(4).replace(".", "-")})
    return out

def fetch_stage():
    os.makedirs(DIR, exist_ok=True)
    inf = db.connect(os.path.join(DIR, "infra.sqlite3")); db.migrate(inf, "infra")
    f = net.Fetcher(inf)
    todo = list(LISTS)
    seen = set()
    while todo:
        u = todo.pop(0)
        if u in seen: continue
        seen.add(u)
        if cache_get(u) is None:
            r = f.fetch(u)
            json.dump({"url": u, "final_url": r.final_url, "outcome": r.outcome, "error": r.error_class, "body": r.body.decode("utf-8", "replace") if r.outcome == "ok" else ""},
                      open(os.path.join(DIR, key(u) + ".json"), "w"))
            print(u[:110], r.outcome, r.error_class, flush=True)
        c = cache_get(u)
        if u in LISTS:
            todo += [x["href"] for x in rows_of(c["body"])]

class FakeCtx:
    def __init__(self):
        self.limits = {}; self.run_tag = "eval"; self.infra = None
        self.svc = sqlite3.connect(":memory:"); db.migrate(self.svc, "service"); self.svc.row_factory = sqlite3.Row

def eval_stage():
    enq = []
    collector.scheduler.enqueue = lambda infra, kind, lane, payload, *a, **k: enq.append(payload)
    collector._sns_lead = lambda *a, **k: None
    site = {"target_id": "pitchboard", "site_outlet": "out_x", "source_id": "src_arko", "origin": "https://www.arko.or.kr", "owner_name": "ARKO",
            "canonical_url": "https://www.arko.or.kr/"}
    rows = {}
    for u in LISTS:
        c = cache_get(u)
        for r in rows_of(c["body"]):
            rows.setdefault(r["href"], r)
        doc = parse.parse_html(c["body"].encode(), u)
        res = types.SimpleNamespace(doc=doc, exts=[], url=u)
        collector._follow(FakeCtx(), res, site, "src_arko", u, 1, "2027-01-01T00:00:00Z", 0)
    followed = {p["url"] for p in enq}
    split = {"tuning": [], "heldout": []}
    for href, r in rows.items():
        # tuning: the known 창작산실 rows + half the rest by stable hash; held-out: the other half
        tun = "창작산실" in r["title"] or int(key(href), 16) % 2 == 0
        split["tuning" if tun else "heldout"].append(r)
    report = {}
    for name, rs in split.items():
        n = len(rs); fol = col = opn = open_rows = open_col = 0; examples = []
        for r in rs:
            is_open = r["end"] >= TODAY.isoformat()
            open_rows += is_open
            u = collector.page_url(r["href"]) or r["href"]
            if u not in followed and r["href"] not in followed:
                continue
            fol += 1
            c = cache_get(r["href"])
            if not c or c["outcome"] != "ok":
                continue
            doc = parse.parse_html(c["body"].encode(), c["final_url"])
            exts = prof.extract(doc)
            closes = {e.value["date"] for e in exts if e.field == "deadline.closes_on" and e.value}
            if r["end"] in closes:
                col += 1
                open_col += is_open
                labels = prof.label_doc(doc, exts, TODAY)
                if any(l.label == "recruitment" and l.open_call_eligible for l in labels):
                    opn += 1; examples.append(r["title"])
        report[name] = {"rows": n, "rows_open_now": open_rows, "followed": fol, "deadline_collected": col, "open_rows_deadline_collected": open_col,
                        "open_writing_calls": opn, "open_writing_call_titles": examples}
    print(json.dumps(report, ensure_ascii=False, indent=1))

fetch_stage() if sys.argv[1] == "fetch" else eval_stage()
