"""sync_shopify against a real Postgres: sync_runs, failed_records and one commit per run.

Shopify is faked (no network); the database is real, so the SQL in
core/sync_log.py and the savepoints in core/writer.py run for real.
Each test gets a fresh schema built from db/schema.sql and dropped afterwards.

Skipped unless psycopg is installed and ORDER_SYNC_TEST_DSN is set, e.g.:
    ORDER_SYNC_TEST_DSN=postgresql://localhost/order_sync_test python3 -m unittest -v
"""

import os
import unittest
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

from core.models import RawOrder
from sync.sync_shopify import sync_shopify

try:
    import psycopg
except ImportError:  # pragma: no cover
    psycopg = None

DSN = os.environ.get("ORDER_SYNC_TEST_DSN")
SCHEMA_SQL = (Path(__file__).resolve().parent.parent / "db" / "schema.sql").read_text()
T0 = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)


def raw(n, minutes=0, financial="PAID", amount="19.99"):
    updated = T0 + timedelta(minutes=minutes)
    node = {
        "id": f"gid://shopify/Order/{n}",
        "name": f"#{n}",
        "createdAt": "2026-11-30T10:00:00Z",
        "updatedAt": updated.isoformat(),
        "displayFinancialStatus": financial,
        "displayFulfillmentStatus": "UNFULFILLED",
        "totalPriceSet": {"shopMoney": {"amount": amount, "currencyCode": "USD"}},
    }
    return RawOrder("shopify", node["id"], updated, node)


class FakeShopify:
    def __init__(self, orders=(), error=None):
        self.orders = list(orders)
        self.error = error

    def fetch_orders(self, since):
        if self.error:
            raise self.error
        return list(self.orders)


@unittest.skipUnless(psycopg and DSN, "set ORDER_SYNC_TEST_DSN (and install psycopg) to run")
class SyncPostgresTests(unittest.TestCase):

    def setUp(self):
        self.schema = f"test_{uuid.uuid4().hex[:12]}"
        self.conn = psycopg.connect(DSN)
        self.conn.execute(f"CREATE SCHEMA {self.schema}")
        self.conn.execute(f"SET search_path TO {self.schema}")
        self.conn.execute(SCHEMA_SQL)
        self.conn.commit()

    def tearDown(self):
        self.conn.rollback()
        self.conn.execute(f"DROP SCHEMA {self.schema} CASCADE")
        self.conn.commit()
        self.conn.close()

    def one(self, sql, params=()):
        return self.conn.execute(sql, params).fetchone()

    def all(self, sql, params=()):
        return self.conn.execute(sql, params).fetchall()

    def test_clean_run_writes_one_ok_row(self):
        result = sync_shopify(self.conn, FakeShopify([raw(1), raw(2, minutes=5)]))
        run = self.one("SELECT status, fetched, inserted, updated, skipped, failed, error,"
                       " finished_at IS NOT NULL FROM sync_runs WHERE id = %s", (result.run_id,))
        self.assertEqual(run, ("ok", 2, 2, 0, 0, 0, None, True))
        self.assertEqual(self.one("SELECT count(*) FROM failed_records")[0], 0)

    def test_bad_order_is_dead_lettered_and_rest_is_kept(self):
        result = sync_shopify(self.conn, FakeShopify([
            raw(1), raw(2, minutes=1, financial="SOMETHING_NEW"), raw(3, minutes=2),
        ]))
        self.assertEqual(result.status, "partial")
        self.assertEqual([r[0] for r in self.all("SELECT source_order_id FROM orders ORDER BY 1")],
                         ["gid://shopify/Order/1", "gid://shopify/Order/3"])
        failed = self.one("SELECT source, source_order_id, sync_run_id, raw_payload->>'name',"
                          " error, resolved_at FROM failed_records")
        self.assertEqual(failed[:4], ("shopify", "gid://shopify/Order/2", result.run_id, "#2"))
        self.assertIn("SOMETHING_NEW", failed[4])
        self.assertIsNone(failed[5])
        self.assertEqual(self.one("SELECT status, failed FROM sync_runs")[0:2], ("partial", 1))
        self.assertEqual(self.one("SELECT last_synced_at FROM watermarks")[0],
                         T0 + timedelta(minutes=2))

    def test_same_bad_order_refetched_is_not_dead_lettered_twice(self):
        # The 15-minute overlap fetches it again on the next run
        bad = raw(2, financial="SOMETHING_NEW")
        sync_shopify(self.conn, FakeShopify([raw(1), bad]))
        sync_shopify(self.conn, FakeShopify([raw(1), bad]))
        self.assertEqual(self.one("SELECT count(*) FROM failed_records")[0], 1)
        self.assertEqual([r[0] for r in self.all("SELECT failed FROM sync_runs ORDER BY id")],
                         [1, 1])

    def test_failed_run_keeps_nothing_but_its_log_row(self):
        sync_shopify(self.conn, FakeShopify([raw(1)]))
        with self.assertRaises(RuntimeError):
            sync_shopify(self.conn, FakeShopify(error=RuntimeError("Shopify still throttled")))
        runs = self.all("SELECT status, error FROM sync_runs ORDER BY id")
        self.assertEqual(runs[0], ("ok", None))
        self.assertEqual(runs[1][0], "failed")
        self.assertIn("Shopify still throttled", runs[1][1])
        self.assertEqual(self.one("SELECT last_synced_at FROM watermarks")[0], T0)

    def test_database_error_mid_run_rolls_back_orders_failures_and_watermark(self):
        # Order 1 can't be mapped, then the database fails on the write:
        # neither the order, nor the failed record, nor the watermark is kept
        self.conn.execute("ALTER TABLE orders DROP COLUMN tracking")
        self.conn.commit()
        with self.assertRaises(psycopg.errors.UndefinedColumn):
            sync_shopify(self.conn, FakeShopify([raw(1, financial="SOMETHING_NEW"), raw(2)]))
        self.assertEqual(self.one("SELECT count(*) FROM failed_records")[0], 0)
        self.assertEqual(self.one("SELECT count(*) FROM watermarks")[0], 0)
        self.assertEqual(self.one("SELECT status, fetched FROM sync_runs"), ("failed", 2))


@unittest.skipUnless(psycopg and DSN, "set ORDER_SYNC_TEST_DSN (and install psycopg) to run")
class SchemaUpgradeTests(unittest.TestCase):
    """A database built before this change gets the new columns by re-running schema.sql."""

    OLD_TABLES = """
    CREATE TABLE sync_runs (
        id BIGSERIAL PRIMARY KEY, source TEXT NOT NULL,
        started_at TIMESTAMPTZ NOT NULL DEFAULT now(), finished_at TIMESTAMPTZ,
        fetched INT NOT NULL DEFAULT 0, inserted INT NOT NULL DEFAULT 0,
        updated INT NOT NULL DEFAULT 0, skipped INT NOT NULL DEFAULT 0,
        failed INT NOT NULL DEFAULT 0
    );
    CREATE TABLE failed_records (
        id BIGSERIAL PRIMARY KEY, source TEXT NOT NULL, raw_payload JSONB NOT NULL,
        error TEXT NOT NULL, failed_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        resolved_at TIMESTAMPTZ
    );
    INSERT INTO sync_runs (source) VALUES ('shopify');
    INSERT INTO failed_records (source, raw_payload, error) VALUES ('shopify', '{}', 'old');
    """

    def setUp(self):
        self.schema = f"test_{uuid.uuid4().hex[:12]}"
        self.conn = psycopg.connect(DSN)
        self.conn.execute(f"CREATE SCHEMA {self.schema}")
        self.conn.execute(f"SET search_path TO {self.schema}")
        self.conn.execute(self.OLD_TABLES)
        self.conn.commit()

    def tearDown(self):
        self.conn.rollback()
        self.conn.execute(f"DROP SCHEMA {self.schema} CASCADE")
        self.conn.commit()
        self.conn.close()

    def test_rerunning_schema_upgrades_old_log_tables(self):
        self.conn.execute(SCHEMA_SQL)
        self.conn.execute(SCHEMA_SQL)  # and running it again is still fine
        self.conn.commit()
        self.assertEqual(self.conn.execute("SELECT status, error FROM sync_runs").fetchone(),
                         ("running", None))
        self.assertEqual(self.conn.execute(
            "SELECT source_order_id, sync_run_id FROM failed_records").fetchone(), (None, None))
        result = sync_shopify(self.conn, FakeShopify([raw(1, financial="SOMETHING_NEW")]))
        self.assertEqual(result.status, "partial")


if __name__ == "__main__":
    unittest.main()
