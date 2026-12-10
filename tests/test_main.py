"""Tests for main.py: settings, wiring and the printed summary.

No database and no network: the connector, the connection and sync_shopify
are patched out. The real sync against Postgres is in test_sync_postgres.py.
"""

import io
import os
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

import main
from core.sync_log import RunCounts
from sync.sync_shopify import SyncResult

T0 = datetime(2026, 12, 8, 12, 0, tzinfo=timezone.utc)


class DatabaseUrlTests(unittest.TestCase):

    def test_returns_the_env_var(self):
        with patch.dict(os.environ, {"DATABASE_URL": "postgresql://localhost/x"}, clear=True):
            self.assertEqual(main.database_url(), "postgresql://localhost/x")

    def test_missing_env_var_exits_with_a_hint(self):
        with patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(SystemExit) as cm:
                main.database_url()
        self.assertIn("DATABASE_URL", str(cm.exception))

    def test_empty_env_var_counts_as_missing(self):
        with patch.dict(os.environ, {"DATABASE_URL": ""}, clear=True):
            with self.assertRaises(SystemExit):
                main.database_url()


class SummaryTests(unittest.TestCase):

    def test_counts_and_watermark(self):
        text = main.summary(SyncResult(7, "ok", RunCounts(fetched=9, inserted=9), T0))
        self.assertIn("sync run 7: ok", text)
        self.assertIn("fetched 9 orders: 9 inserted, 0 updated, 0 unchanged, 0 failed", text)
        self.assertIn("2026-12-08T12:00:00+00:00", text)

    def test_partial_run_shows_failed_count(self):
        text = main.summary(SyncResult(8, "partial", RunCounts(fetched=3, inserted=2, failed=1), T0))
        self.assertIn("sync run 8: partial", text)
        self.assertIn("2 inserted, 0 updated, 0 unchanged, 1 failed", text)

    def test_no_watermark_yet(self):
        self.assertIn("watermark: none", main.summary(SyncResult(1, "ok", RunCounts(), None)))


class MainTests(unittest.TestCase):

    def test_loads_shopify_settings_before_reading_database_url(self):
        # from_env() is what loads .env, so DATABASE_URL in .env is only
        # visible after it has run.
        calls = []
        shopify = object()

        def from_env():
            calls.append("from_env")
            os.environ["DATABASE_URL"] = "postgresql://localhost/from_dotenv"
            return shopify

        conn = MagicMock()
        conn.__enter__.return_value = conn
        result = SyncResult(1, "ok", RunCounts(fetched=2, inserted=2), T0)

        with patch.dict(os.environ, {}, clear=True), \
             patch.object(main.ShopifyConnector, "from_env", side_effect=from_env), \
             patch.object(main, "connect", return_value=conn) as connect, \
             patch.object(main, "sync_shopify", return_value=result) as sync, \
             redirect_stdout(io.StringIO()) as out:
            main.main()

        self.assertEqual(calls, ["from_env"])
        connect.assert_called_once_with("postgresql://localhost/from_dotenv")
        sync.assert_called_once_with(conn, shopify)
        conn.__exit__.assert_called_once()
        self.assertIn("fetched 2 orders: 2 inserted", out.getvalue())


if __name__ == "__main__":
    unittest.main()
