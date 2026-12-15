"""RBI auction ingester: parsers (real release text), degraded inputs, persistence and end-to-end flow."""
import os
import re
import unittest
from datetime import date
from pathlib import Path

from core.db.connection import get_db_connection, init_db
from core.db.sovereign import (
    get_sovereign_curve_history,
    get_sovereign_sdl_matrix,
    get_sovereign_yield_curve,
    parse_rbi_current_rates,
    save_sdl_observation,
    save_verified_benchmark_observation,
)
from core.ingestion import rbi_auctions as r

FIX = Path(__file__).parent / "fixtures"
TODAY = date(2026, 11, 27)


def _body(name):
    return r.release_body((FIX / name).read_text(encoding="utf-8"))


class TestParsers(unittest.TestCase):
    def test_tbill_real_release(self):
        pts = r.parse_tbill_result(_body("rbi_tbill_result_2026-11-25.txt"), TODAY)
        self.assertEqual({p["tenor_label"]: p["cut_off_yield"] for p in pts},
                         {"91D_TBILL": 5.8846, "182D_TBILL": 6.5288, "364D_TBILL": 6.6387})
        self.assertTrue(all(p["auction_date"] == "2026-11-25" and "RBI Press Release 2026-2027/1561" in p["source_ref"] for p in pts))

    def test_gsec_real_release_maps_only_exact_tenors(self):
        pts = r.parse_gsec_cutoff(_body("rbi_gsec_cutoff_2026-11-20.txt"), TODAY)
        self.assertEqual({p["tenor_label"]: p["cut_off_yield"] for p in pts}, {"5Y_GSEC": 7.1116, "40Y_GSEC": 7.8083})

    def test_sdl_real_release_reconciles_and_picks_tenor_nearest_10y(self):
        rows = {x["state_name"]: x for x in r.parse_sdl_result(_body("rbi_sdl_result_2026-11-23.txt"), TODAY)}
        self.assertEqual(len(rows), 13)
        self.assertNotIn("Chhattisgarh", rows)  # accepted nothing
        self.assertNotIn("Jharkhand", rows)
        self.assertEqual((rows["Assam"]["tenor_years"], rows["Assam"]["cut_off_yield"]), (10.0, 7.9615))
        self.assertEqual((rows["Tamil Nadu"]["tenor_years"], rows["Tamil Nadu"]["cut_off_yield"]), (10.0, 7.93))

    def test_degraded_variants_fail_closed(self):
        tb = _body("rbi_tbill_result_2026-11-25.txt")
        gs = _body("rbi_gsec_cutoff_2026-11-20.txt")
        sd = _body("rbi_sdl_result_2026-11-23.txt")
        self.assertEqual(r.parse_tbill_result("", TODAY), [])
        self.assertEqual(r.parse_tbill_result(tb.replace("182-Day", "180-Day"), TODAY), [])
        self.assertEqual(r.parse_tbill_result(tb.replace("5.8846", "58.846"), TODAY), [])  # out of range
        self.assertEqual(r.parse_tbill_result(tb.replace("Nov 25, 2026", "Dec 31, 2026"), TODAY), [])  # future date
        self.assertEqual(r.parse_tbill_result(tb.replace("(YTM: 6.5288%)", ""), TODAY), [])  # missing pair
        self.assertEqual(r.parse_gsec_cutoff(gs.replace("97.66/7.1116%", ""), TODAY), [])  # count mismatch
        self.assertEqual(r.parse_gsec_cutoff(gs.replace("7.1116", "71.116"), TODAY), [])
        self.assertEqual(r.parse_sdl_result(sd.replace("Total 31950 29717.507", "Total 31950 29000.000"), TODAY), [])
        self.assertEqual(r.parse_sdl_result(sd.replace("98.00/7.9615", "98.00/79.615"), TODAY), [])
        self.assertEqual(r.parse_sdl_result("<html>Site under maintenance</html>", TODAY), [])

    def test_classification_and_non_canonical_gsec_skipped(self):
        gs = _body("rbi_gsec_cutoff_2026-11-20.txt").replace("6.53% GS 2031", "6.53% GS 2032")  # residual 6y
        self.assertEqual([p["tenor_label"] for p in r.parse_gsec_cutoff(gs, TODAY)], ["40Y_GSEC"])
        self.assertEqual(r.classify_release("Date : Nov 25, 2026 RBI Bulletin - November 2026"), r.CAT_OTHER)

    def test_interpolation_never_extrapolates_or_uses_stale_points(self):
        pts = [(5.0, 7.0, "2026-11-20"), (30.0, 8.0, "2026-11-27")]
        self.assertAlmostEqual(r.interpolate_gsec_yield(10.0, pts, date(2026, 11, 23)), 7.2, places=6)
        self.assertIsNone(r.interpolate_gsec_yield(3.0, pts, date(2026, 11, 23)))   # below range
        self.assertIsNone(r.interpolate_gsec_yield(10.0, pts, date(2026, 12, 25)))  # too old

    def test_rss_parser(self):
        xml = "<rss><channel><item><title><![CDATA[A]]></title><link>x?prid=64055</link></item></channel></rss>"
        self.assertEqual(r.parse_rss(xml), [{"prid": 64055, "title": "A"}])

    def test_rbi_corridor_parser_requires_complete_ordered_set(self):
        ok = "<p>Policy Repo Rate : 5.50%</p><p>Standing Deposit Facility Rate : 5.25%</p><p>Marginal Standing Facility Rate : 5.75%</p>"
        self.assertEqual(parse_rbi_current_rates(ok), {"repo_rate": 5.5, "sdf_rate": 5.25, "msf_rate": 5.75})
        self.assertEqual(parse_rbi_current_rates(ok.replace("Policy Repo Rate", "Policy Rate")), {})
        self.assertEqual(parse_rbi_current_rates(ok.replace("5.25%", "6.25%")), {})   # inverted
        self.assertEqual(parse_rbi_current_rates(ok.replace("5.50%", "55.0%")), {})   # out of range
        self.assertEqual(parse_rbi_current_rates("Unauthorised Access"), {})


class TestPersistenceAndFlow(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        init_db()

    def setUp(self):
        conn = get_db_connection()
        cur = conn.cursor()
        for t in ("sovereign_benchmarks", "sovereign_sdl_spreads", "sovereign_curve_history", "sovereign_ingest_log"):
            cur.execute(f"DELETE FROM {t}")
        conn.commit()
        cur.close()
        conn.close()

    def _obs(self, tenor="10Y_GSEC", y=7.3, d="2026-11-20"):
        return {"tenor_label": tenor, "instrument_type": "G_SEC", "maturity_years": 10.0, "cut_off_yield": y,
                "auction_date": d, "source": "RBI_AUCTION_CUTOFF", "security_name": "x", "source_ref": "RBI Press Release t"}

    def test_older_observation_never_replaces_newer_and_refusals(self):
        self.assertTrue(save_verified_benchmark_observation(self._obs(y=7.4, d="2026-11-27")))
        self.assertFalse(save_verified_benchmark_observation(self._obs(y=7.0, d="2026-11-20")))
        self.assertEqual(get_sovereign_yield_curve()[0]["cut_off_yield"], 7.4)
        self.assertFalse(save_verified_benchmark_observation(dict(self._obs(), source_ref="")))
        self.assertFalse(save_verified_benchmark_observation(dict(self._obs(), source="STATIC_BASELINE_REFERENCE")))
        self.assertFalse(save_verified_benchmark_observation(dict(self._obs(), auction_date="today")))

    def test_sdl_unverified_rows_hidden_and_live_rows_have_no_fiscal_claims(self):
        from core.db.sovereign import save_sovereign_sdl_item

        save_sovereign_sdl_item({"state_name": "Seedland", "state_code": "SL", "cut_off_yield": 7.5,
                                 "spread_over_gsec_bps": 30, "fiscal_tier": "TIER_1_PRUDENT"})
        self.assertEqual(get_sovereign_sdl_matrix(), [])
        self.assertEqual(len(get_sovereign_sdl_matrix(verified_only=False)), 1)
        self.assertTrue(save_sdl_observation({"state_name": "Assam", "tenor_years": 10.0, "cut_off_yield": 7.96,
                                              "spread_over_gsec_bps": 12.5, "observed_date": "2026-11-23",
                                              "source": "RBI_AUCTION_CUTOFF", "source_ref": "RBI Press Release t"}))
        live = get_sovereign_sdl_matrix()
        self.assertEqual([x["state_name"] for x in live], ["Assam"])
        self.assertEqual(live[0]["fiscal_tier"], "NOT_SOURCED")

    def test_end_to_end_with_fake_feed_and_idempotency(self):
        pages = {
            r.RSS_URL: '<rss><item><title><![CDATA[x]]></title><link>?prid=3</link></item></rss>',
            r.RELEASE_URL.format(prid=1): (FIX / "rbi_tbill_result_2026-11-25.txt").read_text(encoding="utf-8"),
            r.RELEASE_URL.format(prid=2): (FIX / "rbi_gsec_cutoff_2026-11-20.txt").read_text(encoding="utf-8"),
            r.RELEASE_URL.format(prid=3): (FIX / "rbi_sdl_result_2026-11-23.txt").read_text(encoding="utf-8"),
        }
        calls = []

        def fake(url):
            calls.append(url)
            return pages.get(url)

        old = os.environ.get("SOVEREIGN_LIVE_INGEST")
        try:
            os.environ["SOVEREIGN_LIVE_INGEST"] = "0"
            self.assertEqual(r.ingest_rbi_auctions(today=TODAY, fetch=fake, pause=0)["scanned"], 0)
            self.assertEqual(calls, [])  # inert without the flag
            os.environ["SOVEREIGN_LIVE_INGEST"] = "1"
            # make the fake feed's prids reachable: watermark logic scans [max-60, max]
            summary = r.ingest_rbi_auctions(today=TODAY, fetch=fake, pause=0)
            self.assertEqual(summary["benchmarks"], 5)  # 3 T-bills + 5Y + 40Y
            curve = {p["tenor_label"]: p for p in get_sovereign_yield_curve()}
            self.assertEqual(curve["5Y_GSEC"]["cut_off_yield"], 7.1116)
            self.assertIn("RBI Press Release", curve["91D_TBILL"]["source_ref"])
            # SDL spreads need a bracketing G-Sec (5Y..40Y brackets every SDL tenor here); all 13 states should land
            self.assertEqual(summary["sdl"], 13)
            # second run re-fetches nothing already logged (apart from the 5-prid overlap window)
            n_before = len(calls)
            again = r.ingest_rbi_auctions(today=TODAY, fetch=fake, pause=0)
            self.assertEqual(again["benchmarks"], 0)
            refetched = [u for u in calls[n_before:] if any(u.endswith(f"prid={i}") for i in (1, 2, 3))]
            self.assertEqual(refetched, [])  # already-logged releases are never re-fetched
        finally:
            if old is None:
                os.environ.pop("SOVEREIGN_LIVE_INGEST", None)
            else:
                os.environ["SOVEREIGN_LIVE_INGEST"] = old

    def test_feed_down_writes_nothing(self):
        old = os.environ.get("SOVEREIGN_LIVE_INGEST")
        os.environ["SOVEREIGN_LIVE_INGEST"] = "1"
        try:
            s = r.ingest_rbi_auctions(today=TODAY, fetch=lambda url: None, pause=0)
        finally:
            if old is None:
                os.environ.pop("SOVEREIGN_LIVE_INGEST", None)
            else:
                os.environ["SOVEREIGN_LIVE_INGEST"] = old
        self.assertFalse(s["rss_ok"])
        self.assertEqual(get_sovereign_yield_curve(), [])

    def test_history_is_keyed_by_observation_date(self):
        from core.db.sovereign import save_sovereign_curve_snapshot

        save_verified_benchmark_observation(self._obs(d="2026-11-20"))
        self.assertEqual(save_sovereign_curve_snapshot("2030-01-01"), 1)  # run date is ignored
        self.assertEqual(len(get_sovereign_curve_history("2026-11-20")), 1)
        self.assertEqual(get_sovereign_curve_history("2030-01-01"), [])


if __name__ == "__main__":
    unittest.main()


class TestNewIssueGsec(unittest.TestCase):
    """A first-time G-Sec issue carries no coupon ("New GS <year>") and a yield-only cut-off."""
    BODY = ("Date : Dec 11, 2026 Government Stock - Auction Results: Cut-off New GS 2036 "
            "I. Notified Amount ₹34,000 crore II. Cut off Yield 7.21% III. Amount accepted in the auction "
            "₹34,000 crore IV. Devolvement on Primary Dealers NIL Press Release: 2026-2027/1700 2026")
    DAY = date(2026, 12, 15)

    def test_new_issue_maps_to_exact_tenor(self):
        pts = r.parse_gsec_cutoff(self.BODY, self.DAY)
        self.assertEqual([(p["tenor_label"], p["cut_off_yield"], p["security_name"]) for p in pts],
                         [("10Y_GSEC", 7.21, "New GS 2036")])
        self.assertEqual(pts[0]["auction_date"], "2026-12-11")

    def test_new_issue_degraded_fails_closed(self):
        self.assertEqual(r.parse_gsec_cutoff(self.BODY.replace("7.21%", ""), self.DAY), [])
        self.assertEqual(r.parse_gsec_cutoff(self.BODY.replace("7.21%", "72.1%"), self.DAY), [])
        self.assertEqual(r.parse_gsec_cutoff(self.BODY.replace("New GS 2036", "New GS 2036 New GS 2041"), self.DAY), [])
        # A mixed header (coupon issue beside a new one) is not guessed at.
        self.assertEqual(r.parse_gsec_cutoff(self.BODY.replace("New GS 2036", "6.53% GS 2031 New GS 2036"), self.DAY), [])
        self.assertEqual([p["tenor_label"] for p in r.parse_gsec_cutoff(
            self.BODY.replace("GS 2036", "GS 2037"), self.DAY)], [])  # residual 11y: skipped
