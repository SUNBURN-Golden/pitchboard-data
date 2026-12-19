import io
import json
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
import urllib.error
from unittest.mock import Mock, patch

from helpers import NOW, service
from pbdata import db, timeutil
from pbdata.collect import collector, net, scheduler, store
from scripts import renew_public_document as renew

URL = "https://example.org/submit"


def response(status, data=b"", **headers):
    return Mock(status=status, headers=headers, read=Mock(return_value=data))


def robots(body):
    return response(200, body, **{"Content-Type": "text/plain; charset=utf-8"})


class PolitenessTests(unittest.TestCase):
    def setUp(self):
        self.infra = db.open_infra(":memory:")
        self.addCleanup(self.infra.close)
        self.now = timeutil.iso_to_epoch(NOW) + 0.25
        self.f = net.Fetcher(self.infra, clock=lambda: self.now, sleep=Mock())
        self.f._check_url = Mock(return_value=(True, ""))
        self.f.proxy = None
        self.open = self.f.opener.open = Mock()

    def test_cached_redirect_refetched_and_denied(self):
        self.infra.execute("INSERT INTO host_state(host,robots_status,robots_fetched_at) VALUES('example.org',301,?)", (self.now,))
        self.open.side_effect = [response(301, location="/rules"),
                                 robots(b"User-agent: PitchboardBot\nDisallow: /submit")]
        for _ in range(2):
            self.assertEqual(self.f.fetch(URL).outcome, "denied_robots")
        self.assertEqual([c.args[0].full_url for c in self.open.call_args_list],
                         ["https://example.org/robots.txt", "https://example.org/rules"])

    def test_redirect_across_hosts_and_allow(self):
        self.open.side_effect = [response(301, Location="https://other.org/rules"),
                                 robots(b"User-agent: *\nAllow: /"), response(200, b"page")]
        self.assertTrue(self.f.fetch(URL).ok)
        self.assertEqual(self.infra.execute("SELECT origin,status FROM robots_cache").fetchone()[:],
                         ("https://example.org", 200))
        self.assertEqual(self.f._host("other.org")["last_request_at"], self.now)

    def test_redirect_errors(self):
        for chain in ([response(302, Location="/robots.txt")], [response(307)],
                      [response(308, Location="/r%d" % i) for i in range(6)]):
            self.open.reset_mock()
            self.open.side_effect = chain
            self.assertEqual(self.f.fetch(URL).error_class, "robots_unreachable")
            self.assertEqual(self.open.call_count, len(chain))

    def test_rate_limit_short_cache_then_404(self):
        self.open.side_effect = [response(429), response(404), response(200, b"page")]
        for _ in range(2):
            result = self.f.fetch(URL)
            self.assertEqual((result.outcome, result.error_class), ("error", "robots_unreachable"))
        self.assertEqual(self.open.call_count, 1)
        self.now += 3601
        self.assertTrue(self.f.fetch(URL).ok)

    def test_unexpected_and_forbidden(self):
        statuses = (503, 202, 204, 101, 400, 401, 402, 403, 405, 451)
        for status in statuses:
            self.open.return_value = response(status)
            self.now += 86401
            for _ in range(2):
                result = self.f.fetch(URL)
                self.assertEqual(result.outcome, "denied_robots")
                self.assertEqual(result.error_class, "robots_forbidden" if 400 <= status < 500 else "robots_error")
        self.assertEqual(self.open.call_count, len(statuses))

    def test_invalid_robots_cannot_authorize_requests_even_from_cache(self):
        for bad in (robots(b""), robots(b"Access denied"), robots(b"User-agent: # missing"),
                    robots(b"User-agent: *\n<html>denied</html>"), robots(b"User-agent: *\0"),
                    robots(b"User-agent: *\n\xff"), robots(b"User-agent: *\n#" + b"x" * 500000),
                    response(200, b"User-agent: *", **{"Content-Type": "text/plain", "Content-Length": "200"}),
                    response(200, b"User-agent: *", **{"Content-Type": "text/html"}),
                    response(200, b"User-agent: *")):
            self.open.reset_mock()
            self.open.return_value = bad
            self.now += 86401
            for _ in range(2):
                self.assertEqual(self.f.fetch(URL).error_class, "invalid_robots")
            self.assertEqual(self.open.call_count, 1)

    def test_scheme_port_and_sitemap_caches_are_independent(self):
        self.open.side_effect = [robots(b"User-agent: *\nAllow: /\nSitemap: https://example.org/map"),
                                 robots(b"User-agent: *\nDisallow: /"), response(451), response(410)]
        for _ in range(2):
            self.assertTrue(self.f.allowed(URL)[0])
            self.assertFalse(self.f.allowed("http://example.org/submit")[0])
            self.assertFalse(self.f.allowed("https://example.org:80/submit")[0])
            self.assertTrue(self.f.allowed("http://example.org:443/submit")[0])
        self.assertEqual(self.open.call_count, 4)
        self.assertEqual(self.f.robots_sitemaps("https://example.org"), ["https://example.org/map"])
        self.assertEqual(self.f.robots_sitemaps("http://example.org"), [])

    def test_wait_reschedules_without_failure(self):
        svc = service()
        self.addCleanup(svc.close)
        site = store.register_site(svc, "https://example.org", "Review", NOW, target_id="t")
        ctx = collector.Ctx(svc, self.infra, self.f, Mock(calls=0), {"targets": []}, "run_test", "test", lambda: NOW)
        scheduler.enqueue(self.infra, "fetch_page", "backfill", {"url": URL, "site_source_id": site}, "job", 1, NOW)
        self.open.return_value = robots(b"User-agent: *\nCrawl-delay: 900000")
        stats = collector.run(ctx, max_jobs=2, log=None)
        job = self.infra.execute("SELECT * FROM job").fetchone()
        self.assertEqual(stats["host_wait_deferred"], 1)
        self.assertEqual((job["state"], job["attempts"], job["lease_expires"]), ("retry_wait", 0, None))
        self.assertGreaterEqual(timeutil.iso_to_epoch(job["next_at"]), self.now + 900000)
        self.assertEqual(svc.execute("SELECT count(*) FROM pb_raw_ref").fetchone()[0], 0)
        self.now += 86401
        self.assertEqual(self.f.fetch(URL).outcome, "host_wait")
        self.f.sleep.assert_not_called()
        self.assertEqual(self.open.call_count, 1)

    @patch.dict(os.environ, PB_MAX_HOST_WAIT_S="5")
    def test_short_wait_threshold(self):
        self.open.side_effect = [robots(b"User-agent: *\nCrawl-delay: 6"), response(200, b"page")]
        self.assertEqual(self.f.fetch(URL).retry_at, self.now + 6)
        self.now += 1
        self.assertTrue(self.f.fetch(URL).ok)
        self.f.sleep.assert_called_once_with(5)

    def test_renew_opener_redirect_limit(self):
        # Exercise urllib's actual redirect machinery with a local handler.
        class Redirects(urllib.request.BaseHandler):
            handler_order = 100
            requests = 0

            def https_open(self, req):
                self.requests += 1
                r = urllib.response.addinfourl(io.BytesIO(b""), {"location": "/%d" % self.requests},
                                               req.full_url, 301)
                r.msg = "redirect"
                return r

        redirects = Redirects()
        build = urllib.request.build_opener
        with patch.object(renew.egress, "configured_proxy", return_value=None), patch.object(
                urllib.request, "build_opener", side_effect=lambda *handlers: build(redirects, *handlers)):
            self.assertEqual(renew.anon_ok(URL), (False, "robots_error"))
        self.assertEqual(redirects.requests, 6)

    def test_renew_errors_stop_before_page(self):
        for code, reason in [(429, "robots_429"), (451, "robots_451"), (503, "robots_5xx"), (302, "robots_error")]:
            with patch.object(renew.egress, "urlopen", side_effect=urllib.error.HTTPError(URL, code, "", {}, None)) as op:
                self.assertEqual(renew.anon_ok(URL), (False, reason))
                self.assertEqual(op.call_count, 1)
                self.assertEqual(op.call_args.kwargs["redirect_handler"].max_redirections, 5)

    @patch.object(renew.egress, "configured_proxy", return_value=None)
    def test_renew_checks_every_page_redirect(self, _proxy):
        other = "https://other.org/offer"
        redirect = urllib.error.HTTPError(URL, 302, "", {"location": other}, None)
        with patch.object(renew.egress, "urlopen", side_effect=[
                response(404), redirect, robots(b"User-agent: *\nDisallow: /offer")]) as op:
            self.assertEqual(renew.anon_ok(URL), (False, "robots_disallow"))
            self.assertEqual([c.args[0].full_url for c in op.call_args_list],
                             ["https://example.org/robots.txt", URL, "https://other.org/robots.txt"])
            self.assertIsInstance(op.call_args_list[1].kwargs["redirect_handler"], net.NoRedirect)

        with patch.object(renew.egress, "urlopen", side_effect=[
                robots(b"User-agent: *\nDisallow: /private"), response(307, Location="/private")]) as op:
            self.assertEqual(renew.anon_ok(URL), (False, "robots_disallow"))
            self.assertEqual(op.call_count, 2)

        with patch.object(renew.egress, "urlopen", side_effect=[
                response(410), response(308, Location=other), response(404), response(200, b"ok")]) as op:
            self.assertEqual(renew.anon_ok(URL), (True, "ok"))
            self.assertEqual(op.call_args.args[0].full_url, other)

    def test_renew_blocklist_precedes_page_and_robots_requests(self):
        for dest in ("https://www.instagram.com./bad", "https://127.0.0.1/bad", "file:///bad"):
            with patch.object(renew.egress, "urlopen", side_effect=[response(404), response(302, Location=dest)]) as op:
                self.assertEqual(renew.anon_ok(URL), (False, "blocked_target"))
                self.assertEqual(op.call_count, 2)
            handler = renew.RobotsRedirect(renew.blocked())
            self.assertIsNone(handler.redirect_request(urllib.request.Request(URL), None, 302, "", {}, dest))

    def test_renew_zero_due_is_published_and_dry_runs_are_isolated(self):
        with TemporaryDirectory() as tmp, patch("sys.stdout"), patch.object(renew, "anon_ok", return_value=(True, "ok")) as check:
            root = Path(tmp)
            (root / "var").mkdir()
            conn = sqlite3.connect(root / "var/inbox.sqlite3")
            try:
                conn.execute("CREATE TABLE policy_registry(kind, url, expires, data)")
                args = ["--crawler", tmp, "--root", tmp]
                self.assertEqual(renew.main(args), 0)
                check.assert_not_called()
                self.assertFalse((root / "backups").exists())
                canonical, = (root / "exports").glob("renewal_????????.json")
                original = canonical.read_bytes()
                self.assertEqual(json.loads(original)["due"], 0)
                conn.execute("INSERT INTO policy_registry VALUES('public', ?, 1, '{}')", (URL,))
                conn.commit()
                self.assertEqual(renew.main(args + ["--dry-run"]), 0)
                self.assertEqual(canonical.read_bytes(), original)
                simulated = json.loads((canonical.parent / "dry-run" / canonical.name).read_bytes())
                self.assertTrue(simulated["dry_run"])
                self.assertEqual(simulated["renewed"], [{"url": URL, "dry_run": True}])
            finally:
                conn.close()
