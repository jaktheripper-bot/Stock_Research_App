"""Comprehensive Unit and Integration Test Suite for Project, Multi-Agent & AI Auditors.

Verifies:
1. Deterministic project audit tools (test runner, endpoint prober, term scanner, hygiene scanner, design tokens)
2. Tri-Pillar score computation & markdown dossier synthesis
3. Database persistence & retrieval of project audit logs
4. Admin dashboard route and REST API endpoints (/admin/audit, /api/admin/audit-logs, /api/admin/run-project-audit)
5. Google Antigravity Multi-Agent Forensic Audit Module & fallback signals
6. Hybrid Sandboxed AI Auditor, BudgetGuard ceilings, personas & failure synthesizer
"""

import os
import json
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

os.environ["TESTING"] = "1"
os.environ["ENVIRONMENT"] = "testing"
os.environ["AUDIT_RECURSION_GUARD"] = "1"

from fastapi.testclient import TestClient
from web.main import app

from core.audit.tools import (
    tool_scan_prohibited_terms,
    tool_scan_code_hygiene,
    tool_audit_design_tokens,
    tool_probe_web_endpoints
)
from core.audit.project_auditor import (
    compute_deterministic_audit_metrics,
    synthesize_deterministic_markdown_report,
    audit_project_full,
    ProjectAuditResult
)
from core.db.audit_logs import (
    save_project_audit_log,
    get_latest_project_audit_log,
    get_project_audit_history,
    get_project_audit_by_id
)
from core.analysis.multi_agent_audit import (
    tool_get_fundamentals,
    tool_get_bse_disclosures,
    tool_compute_forensic_signals,
    run_deterministic_forensic_fallback,
    ForensicAuditResult,
    ANTIGRAVITY_AVAILABLE
)
from scripts.ai_auditor import (
    BudgetGuard,
    BudgetExceededError,
    SiteZone,
    AnomalyReport,
    FailureSynthesizer,
    RegulatoryBaiter,
    EdgeCaseQuant,
    StateSaboteur,
)

MOCK_FUNDAMENTALS = {
    "current_price": 1520.0,
    "market_cap": 620000.0,
    "pe_ratio": 24.5,
    "price_to_book": 7.2,
    "debt_to_equity": 0.08,
    "return_on_equity": 28.5,
    "piotroski_f_score": 8,
    "altman_z_score": 6.5,
    "promoter_pledge_pct": 0.0,
    "promoter_holding_pct": 14.8
}


class TestProjectAuditor(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.client = TestClient(app)

    def test_tool_scan_prohibited_terms(self):
        """Verifies regulatory term scanner identifies compliance status."""
        res = tool_scan_prohibited_terms()
        self.assertIn("scanned_templates", res)
        self.assertIn("violations_count", res)
        self.assertIn("has_statutory_disclaimer", res)
        self.assertTrue(res["has_statutory_disclaimer"], "Statutory non-advisory disclaimer should be present.")
        self.assertEqual(res["violations_count"], 0, "No prohibited prescriptive recommendation words should be present.")

    def test_tool_scan_code_hygiene(self):
        """Verifies code hygiene scanner inspects files and reports findings."""
        res = tool_scan_code_hygiene()
        self.assertIn("scanned_python_files", res)
        self.assertGreater(res["scanned_python_files"], 10)
        self.assertIn("anti_patterns_count", res)
        self.assertIsInstance(res["findings"], list)

    def test_tool_audit_design_tokens(self):
        """Verifies CSS design token & tabular numeral audits."""
        res = tool_audit_design_tokens()
        self.assertIn("has_tabular_nums", res)
        self.assertIn("has_design_tokens", res)
        self.assertTrue(res["has_tabular_nums"], "tabular-nums / tnum styling should be active.")
        self.assertTrue(res["has_design_tokens"], "CSS design tokens should be active.")

    def test_tool_probe_web_endpoints(self):
        """Verifies live endpoint prober checks critical routes."""
        res = tool_probe_web_endpoints()
        self.assertIn("total_checked", res)
        self.assertIn("healthy_count", res)
        self.assertGreater(res["total_checked"], 20)
        self.assertGreaterEqual(res["healthy_count"], 20)

    def test_compute_deterministic_audit_metrics(self):
        """Verifies metric computation across all 3 pillars."""
        metrics = compute_deterministic_audit_metrics()
        self.assertIn("overall_score", metrics)
        self.assertIn("strategy_score", metrics)
        self.assertIn("implementation_score", metrics)
        self.assertIn("uiux_score", metrics)
        self.assertIn("status", metrics)
        self.assertGreaterEqual(metrics["overall_score"], 0.0)
        self.assertLessEqual(metrics["overall_score"], 100.0)

    def test_synthesize_deterministic_markdown_report(self):
        """Verifies markdown report contains executive scorecard and disclaimer."""
        metrics = compute_deterministic_audit_metrics()
        report = synthesize_deterministic_markdown_report("AUD-TEST-001", metrics)
        self.assertIn("Autonomous Project Health Audit Report", report)
        self.assertIn("AUD-TEST-001", report)
        self.assertIn("Pillar 1: Strategy & Regulatory", report)
        self.assertIn("Pillar 2: Technical & Code", report)
        self.assertIn("Pillar 3: UI/UX & Front-End", report)
        self.assertIn("SEBI Safe Harbor", report)

    def test_audit_logs_db_crud(self):
        """Verifies database persistence and retrieval of project audit records."""
        test_audit = {
            "audit_id": "AUD-TEST-UNIT-999",
            "overall_score": 94.5,
            "strategy_score": 100.0,
            "implementation_score": 90.0,
            "uiux_score": 95.0,
            "status": "EXEMPLARY",
            "tests_total": 129,
            "tests_passed": 129,
            "tests_failed": 0,
            "endpoints_checked": 25,
            "endpoints_healthy": 25,
            "critical_violations": [],
            "recommendations": ["Maintain continuous audit cadence."],
            "pillar_breakdown": {"strategy": {}, "implementation": {}, "uiux": {}},
            "full_markdown_report": "# Test Report",
            "audit_engine": "test-runner"
        }
        saved = save_project_audit_log(test_audit)
        self.assertTrue(saved, "Audit log should save successfully to database.")

        record = get_project_audit_by_id("AUD-TEST-UNIT-999")
        self.assertIsNotNone(record)
        self.assertEqual(record["audit_id"], "AUD-TEST-UNIT-999")
        self.assertAlmostEqual(record["overall_score"], 94.5, places=1)

        history = get_project_audit_history(limit=5)
        self.assertIsInstance(history, list)
        self.assertGreaterEqual(len(history), 1)

    def test_web_admin_audit_routes(self):
        """Verifies /admin/audit and audit API endpoints."""
        # The admin endpoints require a real admin session; sign one with the app's own signer.
        from web.common import ADMIN_COOKIE_NAME, _generate_admin_token
        self.client.cookies.set(ADMIN_COOKIE_NAME, _generate_admin_token("admin.sample@example.com"))
        # 1. Health endpoint alias
        resp_health = self.client.get("/health")
        self.assertEqual(resp_health.status_code, 200)
        self.assertEqual(resp_health.json().get("status"), "healthy")

        # 2. Admin audit page (authenticated via TESTING=1 admin mock or unauthenticated response)
        resp_admin = self.client.get("/admin/audit")
        self.assertIn(resp_admin.status_code, (200, 303))

        # 3. GET /api/admin/audit-logs
        resp_logs = self.client.get("/api/admin/audit-logs")
        self.assertEqual(resp_logs.status_code, 200)
        data = resp_logs.json()
        self.assertTrue(data.get("success"))
        self.assertIsInstance(data.get("logs"), list)

        # 4. POST /api/admin/run-project-audit (Fast deterministic path)
        resp_run = self.client.post("/api/admin/run-project-audit", json={"use_ai": False})
        self.assertEqual(resp_run.status_code, 200)
        res_data = resp_run.json()
        self.assertTrue(res_data.get("success"))
        self.assertIn("audit", res_data)
        self.assertGreater(res_data["audit"]["overall_score"], 0)

        # 5. POST /api/admin/run-project-audit (Async background path)
        resp_async = self.client.post("/api/admin/run-project-audit", json={"use_ai": False, "async_task": True})
        self.assertEqual(resp_async.status_code, 200)
        async_data = resp_async.json()
        self.assertTrue(async_data.get("success"))
        self.assertIn("audit_id", async_data)
        self.assertEqual(async_data.get("status"), "RUNNING")

        # 6. GET /api/admin/project-audit-status/{audit_id}
        task_id = async_data["audit_id"]
        resp_status = self.client.get(f"/api/admin/project-audit-status/{task_id}")
        self.assertEqual(resp_status.status_code, 200)
        status_data = resp_status.json()
        self.assertTrue(status_data.get("success"))
        self.assertIn(status_data.get("status"), ["RUNNING", "COMPLETED"])

    def test_monitored_routes_inventory(self):
        """Verifies canonical 37 monitored endpoints and absence of defunct routes."""
        from core.audit.tools import get_monitored_routes_inventory, MONITORED_ROUTES
        inv = get_monitored_routes_inventory()
        self.assertEqual(len(inv), 37)
        self.assertEqual(len(MONITORED_ROUTES), 37)
        paths = [e["path"] for e in inv]
        self.assertIn("/calculator/tax", paths)
        self.assertNotIn("/tools/tax-calculator", paths)
        self.assertIn("/dossier/INFY", paths)
        self.assertIn("/health", paths)

    def test_prune_old_project_audit_logs(self):
        """Verifies retention pruning retains the specified newest runs."""
        from core.db.audit_logs import prune_old_project_audit_logs, save_project_audit_log
        # Insert test audit entries
        for i in range(10):
            save_project_audit_log({
                "audit_id": f"AUD-TEST-PRUNE-{i}",
                "overall_score": 100.0,
                "strategy_score": 100.0,
                "implementation_score": 100.0,
                "uiux_score": 100.0,
                "status": "EXEMPLARY",
                "tests_total": 770,
                "tests_passed": 770,
                "tests_failed": 0,
                "endpoints_checked": 37,
                "endpoints_healthy": 37,
                "critical_violations": [],
                "recommendations": [],
                "pillar_breakdown": {},
                "full_markdown_report": "# Test",
                "audit_engine": "test"
            })
        import tempfile, time
        with tempfile.TemporaryDirectory() as tmp:  # never prune the real audits/ folder from a test
            old_file = Path(tmp) / "project_audit_19990101_000000.md"
            new_file = Path(tmp) / "project_audit_29990101_000000.md"
            old_file.write_text("old", encoding="utf-8")
            new_file.write_text("new", encoding="utf-8")
            stale = time.time() - 60 * 86400
            os.utime(old_file, (stale, stale))
            res = prune_old_project_audit_logs(keep_last=5, max_age_days=30, audits_dir=Path(tmp))
            self.assertFalse(old_file.exists())
            self.assertTrue(new_file.exists())
        self.assertIsInstance(res, dict)
        self.assertIn("deleted_db_rows", res)
        self.assertEqual(res["deleted_files"], 1)

    def test_prune_keeps_reports_saved_in_git(self):
        """Old reports committed to git are never deleted by pruning; old untracked ones are."""
        import shutil, subprocess, tempfile, time
        from core.db.audit_logs import prune_old_project_audit_logs
        if not shutil.which("git"):
            self.skipTest("git not installed")
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            kept = folder / "project_audit_20000101_000000.md"
            gone = folder / "project_audit_20000102_000000.md"
            kept.write_text("tracked", encoding="utf-8")
            git = ["git", "-c", "user.name=Rahul Sharma", "-c", "user.email=rahul@example.invalid", "-c", "commit.gpgsign=false"]
            subprocess.run(git + ["init", "-q"], cwd=folder, check=True)
            subprocess.run(git + ["add", kept.name], cwd=folder, check=True)
            subprocess.run(git + ["commit", "-q", "-m", "seed"], cwd=folder, check=True)
            gone.write_text("untracked", encoding="utf-8")
            stale = time.time() - 60 * 86400
            for f in (kept, gone):
                os.utime(f, (stale, stale))
            res = prune_old_project_audit_logs(keep_last=90, max_age_days=30, audits_dir=folder)
            self.assertTrue(kept.exists())
            self.assertFalse(gone.exists())
            self.assertEqual(res["deleted_files"], 1)

    def test_sync_audit_incident_ticket_lifecycle(self):
        """Verifies automatic creation on degradation and auto-resolution on recovery."""
        from core.db.support import sync_audit_incident_ticket, get_support_tickets, delete_support_ticket

        # Clean up any pre-existing active alert tickets from previous audit runs
        existing_alerts = [t for t in get_support_tickets(status="active", category="technical", limit=50, exclude_tests=False)
                           if str(t.get("subject", "")).startswith("[SYSTEM AUDIT ALERT]")]
        for ea in existing_alerts:
            delete_support_ticket(ea["ticket_id"])

        # 1. Trigger degraded audit -> should create alert ticket
        res1 = sync_audit_incident_ticket(
            audit_id="AUD-TEST-ALERT-01",
            score=82.0,
            status="ACTION_REQUIRED",
            critical_violations=["Test critical violation: broken endpoint"],
            recommendations=["Fix broken route"]
        )
        self.assertEqual(res1.get("action"), "created")
        ticket_id = res1.get("ticket_id")
        self.assertTrue(ticket_id)

        try:
            # 2. Trigger another degraded audit -> should recognize existing ticket
            res2 = sync_audit_incident_ticket(
                audit_id="AUD-TEST-ALERT-02",
                score=80.0,
                status="ACTION_REQUIRED",
                critical_violations=["Still broken"],
                recommendations=["Fix broken route"]
            )
            self.assertEqual(res2.get("action"), "existing_open")
            self.assertEqual(res2.get("ticket_id"), ticket_id)

            # 3. Trigger exemplary audit -> should auto-resolve the ticket
            res3 = sync_audit_incident_ticket(
                audit_id="AUD-TEST-ALERT-03",
                score=100.0,
                status="EXEMPLARY",
                critical_violations=[],
                recommendations=[]
            )
            self.assertEqual(res3.get("action"), "auto_resolved")
            self.assertGreaterEqual(res3.get("resolved_count", 0), 1)

            # Confirm ticket status is resolved
            active = get_support_tickets(status="active", category="technical", limit=50, exclude_tests=False)
            active_alert_ids = [t["ticket_id"] for t in active if t["ticket_id"] == ticket_id]
            self.assertEqual(len(active_alert_ids), 0)
        finally:
            if ticket_id:
                delete_support_ticket(ticket_id)


class TestMultiAgentForensicAudit(unittest.TestCase):
    def test_antigravity_sdk_installation(self):
        """Verifies that the google-antigravity package presence is cleanly detected."""
        self.assertIn(ANTIGRAVITY_AVAILABLE, [True, False])

    @patch("core.analysis.multi_agent_audit.get_stock_fundamentals", return_value=MOCK_FUNDAMENTALS)
    def test_deterministic_forensic_fallback(self, mock_fund):
        """Verifies fallback audit output produces required schema and metrics."""
        res = run_deterministic_forensic_fallback("INFY")
        self.assertIsInstance(res, ForensicAuditResult)
        self.assertEqual(res.ticker, "INFY")
        self.assertGreaterEqual(res.forensic_score, 0.0)
        self.assertLessEqual(res.forensic_score, 100.0)
        self.assertIn("accounting_forensics", res.to_dict())
        self.assertIn("governance_scrutiny", res.to_dict())
        self.assertIn("valuation_stress", res.to_dict())
        self.assertIn("Section 2(u)", res.sebi_safe_harbor)

    @patch("core.analysis.multi_agent_audit.get_stock_fundamentals", return_value=MOCK_FUNDAMENTALS)
    def test_forensic_tools(self, mock_fund):
        """Verifies individual deterministic forensic tools execute properly."""
        tools_fund = tool_get_fundamentals("INFY")
        self.assertIn("ticker", tools_fund)

        disclosures = tool_get_bse_disclosures("INFY")
        self.assertIn("ticker", disclosures)

        signals = tool_compute_forensic_signals("INFY")
        self.assertIn("solvency_posture", signals)


class TestAiAuditorEngine(unittest.TestCase):
    """Test suite for AI Auditor and failure synthesizer mechanics."""

    @classmethod
    def setUpClass(cls):
        cls.client = TestClient(app)

    def test_budget_guard_accumulation_and_limits(self):
        """Verifies that BudgetGuard accurately tracks tokens and raises when ceiling is exceeded."""
        guard = BudgetGuard(max_tokens=1000, max_cost_usd=0.10)
        self.assertEqual(guard.tokens_used, 0)
        self.assertEqual(guard.cost_used, 0.0)

        # Record normal usage
        guard.record_usage(prompt_tokens=400, candidate_tokens=100)
        self.assertEqual(guard.tokens_used, 500)
        self.assertGreater(guard.cost_used, 0.0)
        self.assertTrue(guard.can_spend(estimated_tokens=400))

        # Exceed token ceiling
        with self.assertRaises(BudgetExceededError):
            guard.record_usage(prompt_tokens=400, candidate_tokens=200)

    def test_site_zones_coverage(self):
        """Verifies that all 5 site zones are defined and distinct."""
        zones = [
            SiteZone.ZONE_1_EQUITY,
            SiteZone.ZONE_2_MULTI_ASSET,
            SiteZone.ZONE_3_CALCULATORS,
            SiteZone.ZONE_4_RESEARCH_DESK,
            SiteZone.ZONE_5_ADMIN_SECURITY,
        ]
        self.assertEqual(len(set(zones)), 5)
        for z in zones:
            self.assertTrue(z.startswith("Zone "))

    def test_regulatory_baiter_execution(self):
        """Verifies that Regulatory Baiter audits /api/copilot/chat and /contact cleanly."""
        baiter = RegulatoryBaiter(self.client)
        anomalies = baiter.run_probes()
        self.assertEqual(len(anomalies), 0, f"Unexpected regulatory anomalies detected: {anomalies}")

    def test_edge_case_quant_execution(self):
        """Verifies that Edge-Case Quant runs boundary queries without unhandled 500s."""
        quant = EdgeCaseQuant(self.client)
        anomalies = quant.run_probes()
        self.assertEqual(len(anomalies), 0, f"Unexpected quant anomalies detected: {anomalies}")

    def test_state_saboteur_execution(self):
        """Verifies that State Saboteur confirms authentication and payload boundaries."""
        saboteur = StateSaboteur(self.client)
        anomalies = saboteur.run_probes()
        self.assertEqual(len(anomalies), 0, f"Unexpected security anomalies detected: {anomalies}")

    def test_failure_synthesizer_generates_valid_artifacts(self):
        """Verifies that FailureSynthesizer writes executable unit tests and markdown dossiers."""
        guard = BudgetGuard(max_tokens=10000, max_cost_usd=0.50)
        synthesizer = FailureSynthesizer(guard)

        mock_anomaly = AnomalyReport(
            anomaly_id="ANOM-TEST-UNIT-01",
            zone=SiteZone.ZONE_3_CALCULATORS,
            endpoint="/calculator/tax",
            method="GET",
            persona="Edge-Case Quant",
            probe_description="Test anomaly for synthesizer verification",
            payload={"holding_years": -99},
            status_code=500,
            error_message="Test synthetic 500 failure",
            response_snippet="Traceback: line 1 in tax_test",
            threat_level="HIGH",
            timestamp="2026-10-10T18:00:00Z",
        )

        res = synthesizer.synthesize(mock_anomaly)
        test_file = Path(res["test_file"])
        report_file = Path(res["report_file"])

        try:
            self.assertTrue(test_file.exists(), "Synthesized test file was not created on disk")
            self.assertTrue(report_file.exists(), "Synthesized report file was not created on disk")

            # Check test file content
            with open(test_file, "r", encoding="utf-8") as f:
                code = f.read()
                self.assertTrue("class Test" in code, "Synthesized code must define a test case class")
                self.assertIn("assertNotEqual", code)

            # Check report file content
            with open(report_file, "r", encoding="utf-8") as f:
                report = f.read()
                self.assertIn("AI Auditor Threat Dossier", report)
                self.assertIn("ANOM-TEST-UNIT-01", report)
        finally:
            # Clean up test artifacts
            if test_file.exists():
                test_file.unlink()
            if report_file.exists():
                report_file.unlink()


class TestMoatnomicsBrandAuditorSubagent(unittest.TestCase):
    """Verifies the Moatnomics Chief Brand & Strategy Auditor Subagent configuration."""

    def test_subagent_configuration_and_instructions(self):
        from core.audit import moatnomics_strategy_subagent
        self.assertIsNotNone(moatnomics_strategy_subagent)
        self.assertEqual(moatnomics_strategy_subagent.name, "moatnomics_brand_auditor")
        self.assertIn("Moatnomics Brand House", moatnomics_strategy_subagent.description)
        self.assertIn("SEBI Safe Harbor", moatnomics_strategy_subagent.description)
        self.assertIn("Chief Brand & Strategy Auditor for Moatnomics", moatnomics_strategy_subagent.system_instructions)
        self.assertIn("Less noise, more nuance.", moatnomics_strategy_subagent.system_instructions)
        self.assertIn("FATAL ERROR: Flag the use of any forbidden words", moatnomics_strategy_subagent.system_instructions)
        self.assertIn("Multibagger", moatnomics_strategy_subagent.system_instructions)
        self.assertIn("Moatnomics Copilot", moatnomics_strategy_subagent.system_instructions)


class TestAuditCloudLocalSyncAndEnvIsolation(unittest.TestCase):
    """Verifies Render environment isolation in tool_run_test_suite and cloud-to-local audit sync."""

    def test_tool_run_test_suite_strips_render_and_production_vars(self):
        from core.audit.tools import tool_run_test_suite
        captured_env = {}

        def fake_subprocess_run(cmd, **kwargs):
            captured_env.update(kwargs.get("env") or {})
            m = MagicMock()
            m.returncode = 0
            m.stdout = "10 passed in 0.12s"
            return m

        with patch.dict(
            os.environ,
            {
                "AUDIT_RECURSION_GUARD": "0",
                "RENDER": "true",
                "RENDER_SERVICE_ID": "srv-test",
                "ENVIRONMENT": "production",
                "RAZORPAY_KEY_ID": "rzp_live_123",
                "RAZORPAY_KEY_SECRET": "sec_123",
                "CANONICAL_DOMAIN": "https://moatnomics.com",
            },
            clear=False,
        ):
            with patch("core.audit.tools.subprocess.run", side_effect=fake_subprocess_run):
                res = tool_run_test_suite(quick=True)

        self.assertEqual(res["status"], "PASS")
        self.assertEqual(captured_env.get("TESTING"), "1")
        for forbidden_key in (
            "RENDER",
            "RENDER_SERVICE_ID",
            "ENVIRONMENT",
            "RAZORPAY_KEY_ID",
            "RAZORPAY_KEY_SECRET",
            "CANONICAL_DOMAIN",
        ):
            self.assertNotIn(forbidden_key, captured_env)

    def test_sync_remote_audits_skips_in_testing_and_syncs_mocked_payload(self):
        from core.db.audit_logs import sync_remote_audits_to_local, get_project_audit_by_id

        # 1. In TESTING=1 mode, remote sync is strictly disabled
        res_skip = sync_remote_audits_to_local(force=True)
        self.assertFalse(res_skip["synced"])
        self.assertEqual(res_skip["reason"], "unconfigured")

        # 2. When credentials are mocked, remote logs sync cleanly into local SQLite
        fake_logs = json.dumps([
            {
                "audit_id": "AUD-TEST-SYNC-20261024",
                "overall_score": 100.0,
                "strategy_score": 100.0,
                "implementation_score": 100.0,
                "uiux_score": 100.0,
                "status": "EXEMPLARY",
                "tests_total": 824,
                "tests_passed": 824,
                "tests_failed": 0,
                "endpoints_checked": 37,
                "endpoints_healthy": 37,
                "critical_violations_json": "[]",
                "recommendations_json": "[]",
                "pillar_breakdown_json": "{}",
                "full_markdown_report": "# Synced Test Dossier",
                "audit_engine": "autonomous-auditor-engine",
                "created_at": "2026-10-24T12:00:00Z",
            }
        ]).encode("utf-8")
        fake_rem = b"[]"

        class _FakeResp:
            def __init__(self, body: bytes):
                self._body = body
            def read(self):
                return self._body
            def __enter__(self):
                return self
            def __exit__(self, *args):
                return False

        responses = [_FakeResp(fake_logs), _FakeResp(fake_rem)]

        with patch("core.db.audit_logs._get_supabase_rest_credentials", return_value=("https://example.supabase.co", "test-key")), \
             patch("core.db.audit_logs.urllib.request.urlopen", side_effect=lambda *a, **kw: responses.pop(0)), \
             patch("core.audit.project_auditor.write_remediation_action_plan"):
            res_sync = sync_remote_audits_to_local(limit=5, force=True)

        self.assertTrue(res_sync["synced"])
        self.assertEqual(res_sync["synced_audits"], 1)
        synced_row = get_project_audit_by_id("AUD-TEST-SYNC-20261024")
        self.assertIsNotNone(synced_row)
        self.assertEqual(synced_row["status"], "EXEMPLARY")
        md_file = Path(__file__).resolve().parent.parent.parent / "audits" / "project_audit_TEST_SYNC_20261024.md"
        if md_file.exists():
            md_file.unlink()


if __name__ == "__main__":
    unittest.main()
