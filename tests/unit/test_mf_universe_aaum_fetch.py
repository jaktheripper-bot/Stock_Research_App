"""AMFI scheme-wise AAUM fetch: unusable payloads must not end the period search or be cached.

Regression for the Dec 16 2026 close-run, where AMFI answered the newest period with a
non-empty payload that ranked no Direct-Growth schemes and the monthly MF sync stopped with
"AMFI AUM universe unavailable".
"""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from core.ingestion import mf_universe
from core.ingestion.mf_portfolio_ingest import get_monthly_mf_universe

GOOD = [
    {"Mfname": "Alpha Mutual Fund", "SchemeCat_Desc": "Equity Scheme - Flexi Cap Fund", "schemes": [
        {"SchemeNAVName": "Alpha Flexi Fund - Direct Plan - Growth", "AMFI_Code": 101,
         "AverageAumForTheMonth": {"ExcludingFundOfFundsDomesticButIncludingFundOfFundsOverseas": 500000.0}},
    ]},
]
# Non-empty but unusable: only a category total and a block without schemes.
TOTALS_ONLY = [
    {"Mfname": "", "SchemeCat_Desc": "Total", "schemes": [],
     "totalAUM": {"ExcludingFundOfFundsDomesticButIncludingFundOfFundsOverseas": 1.0}},
    {"Mfname": "Alpha Mutual Fund", "SchemeCat_Desc": "Equity Scheme - Flexi Cap Fund", "schemes": []},
]
PERIODS = {1: [{"id": 1, "period": "July - September 2026"}, {"id": 2, "period": "April - June 2026"}], 2: []}


def _url_period(url: str) -> int:
    return int(url.split("periodId=")[1].split("&")[0])


class TestAaumFetchRejectsUnusablePayloads(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cache_dir = Path(self.tmp.name)
        patches = [
            patch.object(mf_universe, "CACHE_DIR", self.cache_dir),
            patch.object(mf_universe, "_list_periods", side_effect=lambda fy: PERIODS[fy]),
            patch.object(mf_universe.time, "sleep"),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(self.tmp.cleanup)

    def _serve(self, responses):
        """responses: {period_id: [payload for 1st call, payload for 2nd call, ...]}"""
        calls = {}

        def fake(url, timeout=90):
            pid = _url_period(url)
            n = calls.get(pid, 0)
            calls[pid] = n + 1
            seq = responses[pid]
            return {"data": seq[min(n, len(seq) - 1)]}

        return patch.object(mf_universe, "_http_get_json", side_effect=fake), calls

    def test_unusable_newest_period_falls_through_to_older_period(self):
        p, calls = self._serve({1: [TOTALS_ONLY], 2: [GOOD]})
        with p:
            data = mf_universe.fetch_scheme_aaum_raw(force_refresh=True)
        self.assertEqual(data, GOOD)
        self.assertEqual(calls, {1: 2, 2: 1})  # newest period fetched twice, then the older one
        cached = json.loads((self.cache_dir / "amfi_aaum_schemewise.json").read_text())
        self.assertEqual(cached, GOOD)

    def test_unusable_payload_is_refetched_once_for_same_period(self):
        p, calls = self._serve({1: [TOTALS_ONLY, GOOD], 2: [GOOD]})
        with p:
            data = mf_universe.fetch_scheme_aaum_raw(force_refresh=True)
        self.assertEqual(data, GOOD)
        self.assertEqual(calls, {1: 2})

    def test_all_unusable_returns_empty_and_caches_nothing(self):
        p, _ = self._serve({1: [TOTALS_ONLY], 2: [TOTALS_ONLY]})
        with p:
            data = mf_universe.fetch_scheme_aaum_raw(force_refresh=True)
        self.assertEqual(data, [])
        self.assertFalse((self.cache_dir / "amfi_aaum_schemewise.json").exists())

    def test_unusable_cache_is_not_served(self):
        (self.cache_dir / "amfi_aaum_schemewise.json").write_text(json.dumps(TOTALS_ONLY))
        p, calls = self._serve({1: [GOOD], 2: [GOOD]})
        with p:
            data = mf_universe.fetch_scheme_aaum_raw()
        self.assertEqual(data, GOOD)
        self.assertEqual(calls, {1: 1})

    def test_monthly_universe_still_fails_closed_when_nothing_usable(self):
        p, _ = self._serve({1: [TOTALS_ONLY], 2: [TOTALS_ONLY]})
        with p:
            with self.assertRaisesRegex(RuntimeError, "AMFI AUM universe unavailable"):
                get_monthly_mf_universe()


if __name__ == "__main__":
    unittest.main()
