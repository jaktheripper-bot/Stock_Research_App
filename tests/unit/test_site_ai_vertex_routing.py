"""The website's AI calls must reach Vertex with the synced AQ.* key, like the cron jobs do.

Background (2026-12-19): the Render web service holds its own GEMINI_API_KEY but never had
GOOGLE_GENAI_USE_VERTEXAI in its env, so the self-heal in core.config never fired there and every
on-site AI call went to the AI Studio endpoint with a key Google refuses (403). Some clients also
skipped the key-prefix vertexai kwarg, so even an AQ.* key would have been sent to the wrong endpoint.
"""

import ast
import os
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]


def _db_settings(values):
    def _lookup(key):
        return values.get(key)

    return _lookup


class TestConfigVertexSelfHealUsesSyncedFlag(unittest.TestCase):
    def setUp(self):
        import core.config as cfg

        self.cfg = cfg
        cfg._DB_SECRETS_CACHE.clear()

    def tearDown(self):
        self.cfg._DB_SECRETS_CACHE.clear()

    def _resolve(self, env, db_values):
        with patch.dict(os.environ, env, clear=False), patch(
            "core.config._is_test_runtime", return_value=False
        ), patch("core.db.settings.get_system_setting", side_effect=_db_settings(db_values)):
            if "GOOGLE_GENAI_USE_VERTEXAI" not in env:
                os.environ.pop("GOOGLE_GENAI_USE_VERTEXAI", None)
            resolved = self.cfg.get_secret("GEMINI_API_KEY")
            env_after = {
                "GEMINI_API_KEY": os.environ.get("GEMINI_API_KEY"),
                "GOOGLE_GENAI_USE_VERTEXAI": os.environ.get("GOOGLE_GENAI_USE_VERTEXAI"),
            }
        return resolved, env_after

    def test_synced_flag_promotes_vertex_key_when_host_env_has_no_flag(self):
        resolved, env_after = self._resolve(
            {"GEMINI_API_KEY": "AIzaSyStaleWebServiceKey"},
            {"GEMINI_API_KEY": "AQ.MockVertexExpressKey", "GOOGLE_GENAI_USE_VERTEXAI": "true"},
        )
        self.assertEqual(resolved, "AQ.MockVertexExpressKey")
        self.assertEqual(env_after["GEMINI_API_KEY"], "AQ.MockVertexExpressKey")
        self.assertEqual(env_after["GOOGLE_GENAI_USE_VERTEXAI"], "true")

    def test_explicit_false_on_host_keeps_host_key(self):
        resolved, _ = self._resolve(
            {"GEMINI_API_KEY": "AIzaSyHostKey", "GOOGLE_GENAI_USE_VERTEXAI": "false"},
            {"GEMINI_API_KEY": "AQ.MockVertexExpressKey", "GOOGLE_GENAI_USE_VERTEXAI": "true"},
        )
        self.assertEqual(resolved, "AIzaSyHostKey")

    def test_no_vertex_flag_anywhere_keeps_host_key(self):
        resolved, _ = self._resolve(
            {"GEMINI_API_KEY": "AIzaSyHostKey"},
            {"GEMINI_API_KEY": "AQ.MockVertexExpressKey"},
        )
        self.assertEqual(resolved, "AIzaSyHostKey")

    def test_flag_on_but_no_synced_vertex_key_keeps_host_key(self):
        resolved, _ = self._resolve(
            {"GEMINI_API_KEY": "AIzaSyHostKey"},
            {"GOOGLE_GENAI_USE_VERTEXAI": "true"},
        )
        self.assertEqual(resolved, "AIzaSyHostKey")


class TestEveryGenaiClientPassesVertexKwarg(unittest.TestCase):
    """Each google-genai Client(...) built from GEMINI_API_KEY must route by key prefix."""

    TARGETS = [
        "bse_master.py",
        "core/agents/copilot/admin_copilot.py",
        "core/agents/copilot/research_desk.py",
        "core/audit/project_auditor.py",
        "core/analysis/dossier_report_synthesis.py",
        "core/analysis/delta.py",
        "core/analysis/fund_overlap_auditor.py",
    ]

    def test_clients_spread_resolve_vertex_kwarg(self):
        checked = 0
        for rel in self.TARGETS:
            tree = ast.parse((ROOT / rel).read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call):
                    continue
                func = node.func
                name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
                if name != "Client":
                    continue
                if not any(kw.arg == "api_key" for kw in node.keywords):
                    continue
                checked += 1
                spreads = [
                    kw
                    for kw in node.keywords
                    if kw.arg is None
                    and isinstance(kw.value, ast.Call)
                    and getattr(kw.value.func, "id", "") == "_resolve_vertex_kwarg"
                ]
                self.assertTrue(
                    spreads,
                    f"{rel}:{node.lineno} builds a genai Client without **_resolve_vertex_kwarg(api_key)",
                )
        self.assertGreaterEqual(checked, len(self.TARGETS))


if __name__ == "__main__":
    unittest.main()
