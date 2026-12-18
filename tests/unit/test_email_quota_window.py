"""The email quota line must count only the last 24 hours, and flag usage near or over the daily cap."""
import unittest
import uuid
from datetime import datetime, timedelta, timezone

from core.analytics.provider_quotas import _email_quota_status, get_all_provider_constraints
from core.db.connection import get_connection, get_placeholder, init_db


def _exec(sql, params=()):
    conn = get_connection()
    cur = conn.cursor()
    cur.execute(sql.replace("?", get_placeholder()), params)
    conn.commit()
    cur.close()
    conn.close()


def _sent_24h() -> int:
    email = next(p for p in get_all_provider_constraints()["providers"] if p["id"] == "email_provider")
    return int(email["primary_metric"].split(" / ")[0])


def _ts(delta: timedelta) -> str:
    return (datetime.now(timezone.utc) + delta).strftime("%Y-%m-%d %H:%M:%S")


class TestEmailQuotaWindow(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        init_db()

    def setUp(self):
        self.ids = []

    def tearDown(self):
        for did in self.ids:
            _exec("DELETE FROM digest_dispatches WHERE id = ?", (did,))

    def _dispatch(self, delivered: int, age: timedelta):
        did = f"dsp_{uuid.uuid4().hex[:12]}"
        self.ids.append(did)
        _exec(
            "INSERT INTO digest_dispatches (id, edition_date, subject, recipients_count, delivered_count, failed_count, status, edition_kind, created_at) VALUES (?, '2031-01-01', 's', ?, ?, 0, 'COMPLETED', 'MARKET_CLOSE', ?)",
            (did, delivered, delivered, _ts(-age)),
        )

    def test_old_sends_do_not_count_toward_today(self):
        before = _sent_24h()
        self._dispatch(5000, timedelta(days=3))
        self.assertEqual(_sent_24h(), before)

    def test_recent_sends_count(self):
        before = _sent_24h()
        self._dispatch(7, timedelta(hours=1))
        self.assertEqual(_sent_24h(), before + 7)

    def test_status_follows_usage(self):
        self.assertEqual(_email_quota_status(False, 0, 100), "UNCONFIGURED")
        self.assertEqual(_email_quota_status(True, 4, 100), "HEALTHY")
        self.assertEqual(_email_quota_status(True, 80, 100), "WARNING")
        self.assertEqual(_email_quota_status(True, 100, 100), "DEGRADED")
        self.assertEqual(_email_quota_status(True, 145, 100), "DEGRADED")


if __name__ == "__main__":
    unittest.main()
