"""Per-visitor request limits: who the visitor is behind Cloudflare and Render, and when they are limited.

The module under test imports only the standard library, so these tests drive it as a plain ASGI app.
"""
import asyncio
import logging
import os
import unittest

os.environ.setdefault("TESTING", "1")

from web.middleware.visitor_limits import (
    VisitorLimitMiddleware,
    VisitorLimits,
    VisitorTracker,
    clean_user_agent,
    is_exempt_path,
    resolve_visitor,
    visitor_key_for_request,
)

CF_EDGE = "162.158.10.20"          # inside 162.158.0.0/15
CF_EDGE_V6 = "2400:cb00:2049::1"   # inside 2400:cb00::/32
VISITOR = "49.36.120.7"
RENDER_INTERNAL = "10.24.42.109"


class FakeClock:
    def __init__(self, now: float = 1000.0):
        self.now = now

    def __call__(self) -> float:
        return self.now


class TestResolveVisitor(unittest.TestCase):
    def test_cloudflare_edge_trusts_cf_connecting_ip(self):
        v = resolve_visitor({"x-forwarded-for": f"{VISITOR}, {CF_EDGE}", "cf-connecting-ip": VISITOR},
                            RENDER_INTERNAL)
        self.assertEqual((v.ip, v.key, v.via), (VISITOR, VISITOR, "cloudflare"))

    def test_cloudflare_ipv6_edge(self):
        v = resolve_visitor({"x-forwarded-for": CF_EDGE_V6, "cf-connecting-ip": VISITOR}, RENDER_INTERNAL)
        self.assertEqual(v.via, "cloudflare")
        self.assertEqual(v.ip, VISITOR)

    def test_spoofed_cf_header_on_direct_origin_request_is_ignored(self):
        # Someone calls the Render address directly and makes up a CF-Connecting-IP.
        v = resolve_visitor({"x-forwarded-for": "52.66.10.9", "cf-connecting-ip": "8.8.8.8"}, RENDER_INTERNAL)
        self.assertEqual((v.ip, v.via), ("52.66.10.9", "direct"))

    def test_spoofed_left_xff_entries_do_not_win(self):
        # A client-supplied X-Forwarded-For sits to the left; the right-most public hop is the real peer.
        v = resolve_visitor({"x-forwarded-for": f"1.2.3.4, 5.6.7.8, {CF_EDGE}", "cf-connecting-ip": VISITOR},
                            RENDER_INTERNAL)
        self.assertEqual(v.ip, VISITOR)
        v = resolve_visitor({"x-forwarded-for": "1.2.3.4, 34.93.20.77"}, RENDER_INTERNAL)
        self.assertEqual(v.ip, "34.93.20.77")

    def test_private_hops_and_junk_are_skipped(self):
        v = resolve_visitor({"x-forwarded-for": f"{CF_EDGE}, garbage, 10.0.0.5, 100.64.1.1",
                             "cf-connecting-ip": VISITOR}, RENDER_INTERNAL)
        self.assertEqual((v.ip, v.via), (VISITOR, "cloudflare"))

    def test_no_forwarding_header_uses_client_address(self):
        v = resolve_visitor({}, "49.207.1.3")
        self.assertEqual((v.ip, v.via), ("49.207.1.3", "direct"))

    def test_unparseable_cf_header_falls_back_to_edge(self):
        v = resolve_visitor({"x-forwarded-for": CF_EDGE, "cf-connecting-ip": "not-an-ip"}, RENDER_INTERNAL)
        self.assertEqual((v.ip, v.via), (CF_EDGE, "direct"))

    def test_ipv6_visitors_share_their_64(self):
        a = resolve_visitor({"x-forwarded-for": CF_EDGE, "cf-connecting-ip": "2401:4900:1c2a:1::10"}, None)
        b = resolve_visitor({"x-forwarded-for": CF_EDGE, "cf-connecting-ip": "2401:4900:1c2a:1:ffff::99"}, None)
        self.assertEqual(a.key, "2401:4900:1c2a:1::/64")
        self.assertEqual(a.key, b.key)
        self.assertNotEqual(a.ip, b.ip)

    def test_port_suffixes_are_tolerated(self):
        v = resolve_visitor({"x-forwarded-for": "49.207.1.3:443"}, None)
        self.assertEqual(v.ip, "49.207.1.3")
        v = resolve_visitor({"x-forwarded-for": "[2001:db9::1]:443"}, None)
        self.assertIsNotNone(v)

    def test_unknown_visitor_returns_none(self):
        self.assertIsNone(resolve_visitor({}, "testclient"))
        self.assertIsNone(resolve_visitor({"x-forwarded-for": "10.1.1.1"}, None))


class TestTracker(unittest.TestCase):
    def setUp(self):
        self.clock = FakeClock()
        self.tracker = VisitorTracker(VisitorLimits(max_in_flight=3, burst_requests=5, burst_window_seconds=10,
                                                    pdf_requests=2, pdf_window_seconds=600, pdf_max_in_flight=1),
                                      clock=self.clock)

    def test_in_flight_cap_and_release(self):
        for _ in range(3):
            self.assertEqual(self.tracker.admit("a", False), (None, 0))
        self.assertEqual(self.tracker.admit("a", False)[0], "too_many_at_once")
        self.tracker.release("a", False)
        self.assertEqual(self.tracker.admit("a", False), (None, 0))

    def test_burst_window_and_retry_after(self):
        for _ in range(5):
            self.assertIsNone(self.tracker.admit("a", False)[0])
            self.tracker.release("a", False)
            self.clock.now += 1
        reason, retry = self.tracker.admit("a", False)
        self.assertEqual(reason, "burst")
        self.assertEqual(retry, 5)  # oldest request at t=1000, window ends at 1010, now 1005
        self.clock.now = 1010.5
        self.assertIsNone(self.tracker.admit("a", False)[0])

    def test_visitors_are_counted_separately(self):
        for _ in range(3):
            self.tracker.admit("a", False)
        self.assertIsNone(self.tracker.admit("b", False)[0])

    def test_pdf_limits(self):
        self.assertIsNone(self.tracker.admit("a", True)[0])
        self.assertEqual(self.tracker.admit("a", True)[0], "pdf_at_once")
        self.tracker.release("a", True)
        self.assertIsNone(self.tracker.admit("a", True)[0])
        self.tracker.release("a", True)
        reason, retry = self.tracker.admit("a", True)
        self.assertEqual(reason, "pdf_rate")
        self.assertEqual(retry, 600)
        # Ordinary pages are still allowed while PDFs are limited.
        self.assertIsNone(self.tracker.admit("a", False)[0])

    def test_refused_pdf_does_not_use_up_budget(self):
        self.tracker.admit("a", True)
        for _ in range(3):
            self.assertEqual(self.tracker.admit("a", True)[0], "pdf_at_once")
        self.tracker.release("a", True)
        self.assertIsNone(self.tracker.admit("a", True)[0])

    def test_tracked_visitor_cap_prunes_idle_visitors(self):
        tracker = VisitorTracker(VisitorLimits(max_tracked_visitors=3), clock=self.clock)
        tracker.admit("busy", False)  # stays in flight
        for key in ("x", "y", "z", "w"):
            tracker.admit(key, False)
            tracker.release(key, False)
        self.assertLessEqual(len(tracker), 3)
        self.assertEqual(tracker.admit("busy", False), (None, 0))
        self.assertEqual(tracker._states["busy"].in_flight, 2)

    def test_warning_is_throttled(self):
        self.tracker.admit("a", False)
        self.assertTrue(self.tracker.should_warn("a"))
        self.assertFalse(self.tracker.should_warn("a"))
        self.clock.now += 10
        self.assertTrue(self.tracker.should_warn("a"))


class TestHelpers(unittest.TestCase):
    def test_exempt_paths(self):
        for path in ("/health", "/healthz", "/api/health/mailers", "/static/css/style.css", "/favicon.ico",
                     "/robots.txt", "/sitemap.xml", "/api/billing/webhook", "/api/webhooks/resend"):
            with self.subTest(path=path):
                self.assertTrue(is_exempt_path(path))
        for path in ("/", "/dossier/TCS", "/api/pdf/debt/INE001A07RQ3", "/healthcheck", "/api/healthz"):
            with self.subTest(path=path):
                self.assertFalse(is_exempt_path(path))

    def test_clean_user_agent(self):
        self.assertEqual(clean_user_agent("Bot/1.0\r\nInjected: yes"), "Bot/1.0 Injected: yes")
        self.assertEqual(clean_user_agent(""), "-")
        self.assertTrue(clean_user_agent("x" * 500).endswith("..."))
        self.assertLessEqual(len(clean_user_agent("x" * 500)), 203)

    def test_slowapi_key_uses_visitor(self):
        class Req:
            scope = {"client": (RENDER_INTERNAL, 1234),
                     "headers": [(b"x-forwarded-for", f"{VISITOR}, {CF_EDGE}".encode()),
                                 (b"cf-connecting-ip", VISITOR.encode())]}

        self.assertEqual(visitor_key_for_request(Req()), VISITOR)

        class TestReq:
            scope = {"client": ("testclient", 50000), "headers": []}

        self.assertEqual(visitor_key_for_request(TestReq()), "testclient")

    def test_bad_env_values_fall_back(self):
        old = {k: os.environ.get(k) for k in ("VISITOR_MAX_IN_FLIGHT", "VISITOR_LIMITS_ENABLED")}
        try:
            os.environ["VISITOR_MAX_IN_FLIGHT"] = "lots"
            os.environ["VISITOR_LIMITS_ENABLED"] = "0"
            with self.assertLogs("equity_research.web.visitors", level="WARNING"):
                limits = VisitorLimits.from_env()
            self.assertEqual(limits.max_in_flight, 8)
            self.assertFalse(limits.enabled)
        finally:
            for k, v in old.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v


def _scope(path, headers=None, client=(RENDER_INTERNAL, 5555), query=b"token=secret"):
    return {
        "type": "http",
        "method": "GET",
        "path": path,
        "query_string": query,
        "client": client,
        "headers": [(k.encode(), v.encode()) for k, v in (headers or {}).items()],
    }


def _cf_headers(ip=VISITOR, ua="TestBot/2.0"):
    return {"x-forwarded-for": f"{ip}, {CF_EDGE}", "cf-connecting-ip": ip, "user-agent": ua}


class TestMiddleware(unittest.TestCase):
    def setUp(self):
        self.calls = 0
        self.gate = None

        async def app(scope, receive, send):
            self.calls += 1
            if self.gate is not None:
                await self.gate.wait()
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b"ok"})

        self.app = app

    async def _call(self, mw, scope):
        sent = []

        async def receive():
            return {"type": "http.request", "body": b""}

        async def send(message):
            sent.append(message)

        await mw(scope, receive, send)
        start = next(m for m in sent if m["type"] == "http.response.start")
        return start["status"], dict(start.get("headers") or [])

    def test_burst_gets_429_with_retry_after(self):
        mw = VisitorLimitMiddleware(self.app, VisitorLimits(burst_requests=3, log_requests=False))

        async def run():
            results = [await self._call(mw, _scope("/dossier/TCS", _cf_headers())) for _ in range(4)]
            other = await self._call(mw, _scope("/dossier/TCS", _cf_headers(ip="49.36.120.8")))
            return results, other

        results, other = asyncio.run(run())
        self.assertEqual([r[0] for r in results], [200, 200, 200, 429])
        self.assertIn(b"retry-after", results[3][1])
        self.assertEqual(results[3][1][b"cache-control"], b"no-store")
        self.assertEqual(self.calls, 4)  # 3 admitted + the other visitor; the 429 never reached the app
        self.assertEqual(other[0], 200)

    def test_concurrent_requests_capped_and_released(self):
        mw = VisitorLimitMiddleware(self.app, VisitorLimits(max_in_flight=2, log_requests=False))

        async def run():
            self.gate = asyncio.Event()
            first = [asyncio.create_task(self._call(mw, _scope("/dossier/A", _cf_headers()))) for _ in range(2)]
            await asyncio.sleep(0)
            third = await self._call(mw, _scope("/dossier/B", _cf_headers()))
            self.gate.set()
            done = await asyncio.gather(*first)
            fourth = await self._call(mw, _scope("/dossier/C", _cf_headers()))
            return third, done, fourth

        third, done, fourth = asyncio.run(run())
        self.assertEqual(third[0], 429)
        self.assertEqual([d[0] for d in done], [200, 200])
        self.assertEqual(fourth[0], 200)

    def test_release_happens_when_app_raises(self):
        async def broken(scope, receive, send):
            raise RuntimeError("boom")

        mw = VisitorLimitMiddleware(broken, VisitorLimits(max_in_flight=1, log_requests=False))

        async def run():
            for _ in range(2):
                with self.assertRaises(RuntimeError):
                    await self._call(mw, _scope("/x", _cf_headers()))

        asyncio.run(run())
        self.assertEqual(mw.tracker._states[VISITOR].in_flight, 0)

    def test_exempt_and_unknown_visitors_are_never_limited(self):
        mw = VisitorLimitMiddleware(self.app, VisitorLimits(burst_requests=1, log_requests=False))

        async def run():
            health = [await self._call(mw, _scope("/health", _cf_headers())) for _ in range(5)]
            unknown = [await self._call(mw, _scope("/dossier/A", {}, client=("testclient", 1))) for _ in range(5)]
            return health, unknown

        health, unknown = asyncio.run(run())
        self.assertTrue(all(s == 200 for s, _ in health + unknown))

    def test_disabled_limits_still_pass_everything(self):
        mw = VisitorLimitMiddleware(self.app, VisitorLimits(enabled=False, burst_requests=1, log_requests=False))

        async def run():
            return [await self._call(mw, _scope("/dossier/A", _cf_headers())) for _ in range(5)]

        self.assertTrue(all(s == 200 for s, _ in asyncio.run(run())))

    def test_non_http_scopes_pass_through(self):
        seen = []

        async def app(scope, receive, send):
            seen.append(scope["type"])

        mw = VisitorLimitMiddleware(app, VisitorLimits(log_requests=False))
        asyncio.run(mw({"type": "lifespan"}, None, None))
        self.assertEqual(seen, ["lifespan"])

    def test_request_log_line_has_visitor_but_not_query_string(self):
        mw = VisitorLimitMiddleware(self.app, VisitorLimits(burst_requests=1))
        with self.assertLogs("visitor_requests", level="INFO") as req_logs, \
                self.assertLogs("equity_research.web.visitors", level="WARNING") as warn_logs:
            asyncio.run(self._call(mw, _scope("/api/pdf/debt/INE001A07RQ3", _cf_headers(ua="Scraper/9 (+x)"))))
            asyncio.run(self._call(mw, _scope("/api/pdf/debt/INE001A07RQ3", _cf_headers(ua="Scraper/9 (+x)"))))
        out = "\n".join(req_logs.output)
        self.assertIn(f"ip={VISITOR}", out)
        self.assertIn("via=cloudflare", out)
        self.assertIn("path=/api/pdf/debt/INE001A07RQ3", out)
        self.assertIn("status=200", out)
        self.assertIn("status=429", out)
        self.assertIn("ua=Scraper/9 (+x)", out)
        self.assertNotIn("secret", out)
        self.assertIn("reason=burst", "\n".join(warn_logs.output))

    def test_request_log_does_not_propagate_to_root(self):
        self.assertFalse(logging.getLogger("visitor_requests").propagate)


if __name__ == "__main__":
    unittest.main()
