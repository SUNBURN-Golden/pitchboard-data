#!/usr/bin/env python3
"""Weekly renewal of the live crawler's public_document approvals (approved default #3, standing permission 2026-10-28).

For every URL whose newest `public` policy expires within --horizon hours: skip the never-collect domains
(config/blocked_hosts.txt), re-check anonymously (robots.txt allows our UA, plain GET returns 200 with no login wall),
then call the crawler's own InboxStore.approve_public() for 7 days. Backs up the crawler DB first (sqlite online backup).
Never restarts or signals the crawler daemon. URLs that fail the check are NOT renewed and are listed in the report.
"""
import argparse
from contextlib import closing, nullcontext
import ipaddress
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import time
import urllib.error
import urllib.request
import urllib.robotparser
from urllib.parse import urljoin, urlsplit

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "src"))
from pbdata.collect import egress
from pbdata.collect.net import MAX_REDIRECTS, NoRedirect, ROBOTS_MAX_BYTES, ROBOTS_REDIRECTS, origin_of, robots_text
from pbdata.handoff.status import atomic_json

UA = "PitchboardBot/0.1 (+https://pitchboard.soulbound.co.kr; research collector; honors robots.txt)"


def blocked():
    out = set()
    for line in (Path(HERE).parent / "config/blocked_hosts.txt").read_text().splitlines():
        line = line.split("#")[0].strip().lower()
        if line:
            out.add(line)
    return out


def is_blocked(host, bl):
    host = host.lower().split(":")[0].rstrip(".")
    return any(host == b or host.endswith("." + b) for b in bl)


def permitted_target(url, bl):
    """Check the initial URL and each redirect before making any request to that host."""
    try:
        p = urlsplit(url)
        if (p.scheme not in ("http", "https") or not p.hostname or p.username is not None
                or p.port not in (None, 80, 443) or "%" in p.netloc or "\\" in p.netloc):
            return False
        host = p.hostname.encode("idna").decode("ascii").rstrip(".")
        if not host or is_blocked(host, bl) or host == "localhost" or host.endswith((".localhost", ".internal", ".local")):
            return False
        try:
            return ipaddress.ip_address(host).is_global
        except ValueError:
            # Reject abbreviated and alternate numeric IP spellings before DNS.
            return not all(re.fullmatch(r"0x[0-9a-f]+|\d+", part) for part in host.split("."))
    except ValueError:
        return False


class RobotsRedirect(urllib.request.HTTPRedirectHandler):
    max_redirections = ROBOTS_REDIRECTS
    max_repeats = 1

    def __init__(self, bl):
        self.bl = bl

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not permitted_target(newurl, self.bl):
            return None
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _request(url, timeout, handler):
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    try:
        return closing(egress.urlopen(req, timeout=timeout, redirect_handler=handler))
    except urllib.error.HTTPError as exc:
        # On Python 3.9 closing an HTTPError with no response stream raises KeyError.
        return closing(exc) if exc.fp is not None else nullcontext(exc)


def _rules(origin, bl):
    with _request(origin + "/robots.txt", 15, RobotsRedirect(bl)) as r:
        if r.status in (404, 410):
            return None, None
        if 400 <= r.status < 500:
            return None, "robots_%d" % r.status
        if r.status >= 500:
            return None, "robots_5xx"
        if r.status != 200:
            return None, "robots_error"
        raw = r.read(ROBOTS_MAX_BYTES + 1)
        if egress.configured_proxy():
            egress.log_traffic(len(raw), urlsplit(origin).hostname or "")
        text = robots_text(r.headers, raw)
        if text is None:
            return None, "invalid_robots"
        rp = urllib.robotparser.RobotFileParser()
        rp.parse(text.splitlines())
        return rp, None


def anon_ok(url, bl=None):
    bl = blocked() if bl is None else bl
    rules, seen = {}, set()
    for _ in range(MAX_REDIRECTS + 1):
        if not permitted_target(url, bl):
            return False, "blocked_target"
        if url in seen:
            return False, "redirect_loop"
        seen.add(url)
        origin = origin_of(url)
        try:
            if origin not in rules:
                rp, error = _rules(origin, bl)
                if error:
                    return False, error
                rules[origin] = rp
            if rules[origin] and not rules[origin].can_fetch(UA, url):
                return False, "robots_disallow"
        except Exception as exc:
            return False, "robots_error:%s" % type(exc).__name__
        try:
            with _request(url, 20, NoRedirect()) as r:
                if r.status in (301, 302, 303, 307, 308):
                    location = next((v.strip() for k, v in r.headers.items() if k.lower() == "location"), "")
                    if not location:
                        return False, "redirect_missing_location"
                    url = urljoin(url, location).partition("#")[0]
                    continue
                if r.status != 200:
                    return False, "http_%d" % r.status
                raw = r.read(800000)
            if egress.configured_proxy():
                egress.log_traffic(len(raw), urlsplit(url).hostname or "")
            body = raw.decode("utf-8", "replace").lower()
            if ("type=\"password\"" in body or "type='password'" in body) and len(body) < 20000:
                return False, "login_wall"
            return True, "ok"
        except Exception as exc:
            return False, "fetch_error:%s" % type(exc).__name__
    return False, "too_many_redirects"


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--crawler", default="/workspace/pitchboard/crawler")
    ap.add_argument("--root", default=os.environ.get("PB_DATA_ROOT", "/workspace/pitchboard/data-root"))
    ap.add_argument("--horizon", type=float, default=48.0, help="renew when newest approval expires within N hours")
    ap.add_argument("--days", type=int, default=7)
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args(argv)
    dbp = os.path.join(a.crawler, "var", "inbox.sqlite3")
    now = time.time()
    ro = sqlite3.connect("file:%s?mode=ro" % dbp, uri=True)
    rows = ro.execute("SELECT url, max(expires), (SELECT data FROM policy_registry p2 WHERE p2.kind='public' AND p2.url=p.url ORDER BY expires DESC LIMIT 1) "
                      "FROM policy_registry p WHERE kind='public' GROUP BY url").fetchall()
    ro.close()
    bl = blocked()
    due = [(u, exp, json.loads(d or "{}")) for u, exp, d in rows if exp < now + a.horizon * 3600]
    checked = time.localtime(now)
    report = {"checked_at": time.strftime("%Y-%m-%dT%H:%M:%S%z", checked), "urls_total": len(rows),
              "due": len(due), "renewed": [], "skipped_blocked": [], "not_renewed": [], "dry_run": a.dry_run}
    if due and not a.dry_run:
        os.makedirs(os.path.join(a.root, "backups"), exist_ok=True)
        bk = os.path.join(a.root, "backups", "inbox_before_renewal_%s.sqlite3" % time.strftime("%Y%m%dT%H%M%S"))
        src, dst = sqlite3.connect(dbp, timeout=30), sqlite3.connect(bk)
        src.backup(dst); dst.close(); src.close()
        report["backup"] = bk
        sys.path.insert(0, a.crawler)
        from inbox_pipeline import InboxStore
        store = InboxStore(dbp)
    for u, exp, data in due:
        host = urlsplit(u).hostname or ""
        if is_blocked(host, bl):
            report["skipped_blocked"].append(u); continue
        ok, why = anon_ok(u, bl)
        if not ok:
            report["not_renewed"].append({"url": u, "reason": why}); continue
        if a.dry_run:
            report["renewed"].append({"url": u, "dry_run": True}); continue
        pid = store.approve_public(u, "operator:weekly-renewal-%s" % time.strftime("%Y-%m-%d"), data.get("sections", []), expires_in=a.days * 86400)
        report["renewed"].append({"url": u, "policy_id": pid})
        time.sleep(1)
    exports = Path(a.root) / "exports"
    if a.dry_run:
        exports /= "dry-run"  # keep simulated results out of monitor's renewal_*.json glob
    atomic_json(exports / ("renewal_%s.json" % time.strftime("%Y%m%d", checked)), report)
    print(json.dumps({k: (len(v) if isinstance(v, list) else v) for k, v in report.items()}, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
