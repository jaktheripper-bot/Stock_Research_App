"""PDF builds skip the Gemini scrip-code lookup, and names it cannot find are not asked again.

Regression cover for 2026-12-19: once the website's AI calls reached Vertex (PR #8), each bond
PDF asked Gemini for a BSE code for ~15 issuer and peer names in a row (about 2 seconds each),
so /api/pdf/debt builds overran their 25-second deadline and answered 504. While Google refused
the calls they failed in milliseconds, which is why this did not show before.
"""
import asyncio
import os
import sys
import types
import unittest
from unittest.mock import MagicMock, patch

os.environ.setdefault("TESTING", "1")

from core.runtime import slow_ai_lookups_allowed
from web.pdf_jobs import PdfJobRunner


class TestPdfJobsTurnOffSlowLookups(unittest.TestCase):
    def test_flag_is_off_inside_a_pdf_job_and_on_outside(self):
        runner = PdfJobRunner(max_concurrent=1, queue_wait_seconds=0.2, retry_after_seconds=15)
        inside = asyncio.run(runner.run("test", slow_ai_lookups_allowed, timeout=5))
        self.assertFalse(inside)
        self.assertTrue(slow_ai_lookups_allowed())


def _fake_genai(reply_text):
    chat = MagicMock()
    chat.send_message.return_value = MagicMock(text=reply_text)
    client = MagicMock()
    client.chats.create.return_value = chat
    genai = types.ModuleType("google.genai")
    genai.Client = MagicMock(return_value=client)
    genai.types = MagicMock()
    google = types.ModuleType("google")
    google.genai = genai
    synthesis = types.ModuleType("core.analysis.dossier_report_synthesis")
    synthesis._resolve_vertex_kwarg = lambda key: {"vertexai": True}
    modules = {"google": google, "google.genai": genai, "core.analysis.dossier_report_synthesis": synthesis}
    return modules, client


class TestGeminiScripLookupBudget(unittest.TestCase):
    def setUp(self):
        import bse_master

        self.bse = bse_master
        bse_master._JIT_MISSES.clear()
        self._env = patch.dict(os.environ, {"TESTING": "0"})
        self._env.start()

    def tearDown(self):
        self._env.stop()
        self.bse._JIT_MISSES.clear()

    def _lookup(self, query, reply="N/A"):
        modules, client = _fake_genai(reply)
        with patch.dict(sys.modules, modules), patch(
            "core.config.get_secret", return_value="AQ.MockVertexKey"
        ), patch("bse_master._get_active_flash_model", return_value="gemini-3.5-flash-lite"):
            result = self.bse.resolve_scrip_via_gemini_jit(query)
        return result, client

    def test_not_found_name_is_asked_once(self):
        first, client_one = self._lookup("SOME UNLISTED NBFC")
        second, client_two = self._lookup("SOME UNLISTED NBFC")
        self.assertIsNone(first)
        self.assertIsNone(second)
        self.assertEqual(client_one.chats.create.call_count, 1)
        self.assertEqual(client_two.chats.create.call_count, 0)

    def test_lookup_is_skipped_when_slow_lookups_are_off(self):
        from core.runtime import SLOW_AI_LOOKUPS_ALLOWED

        token = SLOW_AI_LOOKUPS_ALLOWED.set(False)
        try:
            result, client = self._lookup("ANY NAME")
        finally:
            SLOW_AI_LOOKUPS_ALLOWED.reset(token)
        self.assertIsNone(result)
        self.assertEqual(client.chats.create.call_count, 0)


if __name__ == "__main__":
    unittest.main()
