"""End-to-end test of sync_shopify against a real Postgres.

Shopify is faked (no network); everything else is real: the mapping, the
upsert SQL in core/writer.py and the watermark SQL in sync/sync_shopify.py,
run on tables built from db/schema.sql. This is what main.py does, minus the
Shopify API.

Skipped unless psycopg is installed and ORDER_SYNC_TEST_DSN points at a
database you're happy to create throwaway schemas in, e.g.:
    ORDER_SYNC_TEST_DSN=postgresql://localhost/order_sync_test python3 -m unittest -v
"""

import os
import unittest
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

from core.models import RawOrder
from sync.sync_shopify import OVERLAP, sync_shopify

try:
    import psycopg
except ImportError:  # pragma: no cover
    psycopg = None

DSN = os.environ.get("ORDER_SYNC_TEST_DSN")
SCHEMA_SQL = (Path(__file__).resolve().parent.parent / "db" / "schema.sql").read_text()
T0 = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)


def shopify_order(n, updated_at, financial="PAID", fulfillment="UNFULFILLED", cancelled_at=None):
    node = {
        "id": f"gid://shopify/Order/{n}",
        "name": f"#{n}",
        "createdAt": "2026-11-20T10:00:00Z",
        "updatedAt": updated_at.isoformat(),
        "processedAt": "2026-11-20T10:00:00Z",
        "cancelledAt": cancelled_at,
        "displayFinancialStatus": financial,
        "displayFulfillmentStatus": fulfillment,
        "totalPriceSet": {"shopMoney": {"amount": "19.99", "currencyCode": "USD"}},
        "fulfillments": [],
    }
    return RawOrder("shopify", node["id"], updated_at, node)


class FakeShopify:
    def __init__(self, orders):
        self.orders = orders
        self.calls = []

    def fetch_orders(self, since):
        self.calls.append(since)
        return list(self.orders)


@unittest.skipUnless(psycopg and DSN, "set ORDER_SYNC_TEST_DSN (and install psycopg) to run")
class SyncShopifyPostgresTests(unittest.TestCase):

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

    def rows(self):
        return self.conn.execute(
            "SELECT source_order_id, status, total_amount FROM orders ORDER BY source_order_id"
        ).fetchall()

    def watermark(self):
        row = self.conn.execute(
            "SELECT last_synced_at FROM watermarks WHERE source = 'shopify'"
        ).fetchone()
        return row[0] if row else None

    def test_first_run_writes_every_order_and_saves_watermark(self):
        latest = T0 + timedelta(minutes=5)
        result = sync_shopify(self.conn, FakeShopify([
            shopify_order(1, T0),
            shopify_order(2, latest, financial="REFUNDED", cancelled_at="2026-11-21T09:00:00Z"),
        ]))
        self.assertEqual((result.fetched, result.written.inserted), (2, 2))
        self.assertEqual(result.watermark, latest)
        self.assertEqual(self.rows(), [
            ("gid://shopify/Order/1", "PAID", 1999),
            ("gid://shopify/Order/2", "REFUNDED", 1999),
        ])
        self.assertEqual(self.watermark(), latest)

    def test_second_run_with_same_orders_changes_nothing(self):
        orders = [shopify_order(1, T0), shopify_order(2, T0 + timedelta(minutes=5))]
        sync_shopify(self.conn, FakeShopify(orders))
        before = self.rows()

        shopify = FakeShopify(orders)
        result = sync_shopify(self.conn, shopify)

        self.assertEqual(shopify.calls, [T0 + timedelta(minutes=5) - OVERLAP])
        self.assertEqual(result.written.skipped, 2)
        self.assertEqual((result.written.inserted, result.written.updated), (0, 0))
        self.assertEqual(self.rows(), before)

    def test_later_run_moves_an_order_forward(self):
        sync_shopify(self.conn, FakeShopify([shopify_order(1, T0)]))
        later = T0 + timedelta(hours=1)
        result = sync_shopify(self.conn, FakeShopify([
            shopify_order(1, later, fulfillment="FULFILLED"),
        ]))
        self.assertEqual(result.written.updated, 1)
        self.assertEqual(self.rows(), [("gid://shopify/Order/1", "SHIPPED", 1999)])
        self.assertEqual(self.watermark(), later)

    def test_failed_write_keeps_old_rows_and_watermark(self):
        sync_shopify(self.conn, FakeShopify([shopify_order(1, T0)]))
        bad = shopify_order(2, T0 + timedelta(minutes=5), financial="SOMETHING_NEW")
        with self.assertRaises(ValueError):
            sync_shopify(self.conn, FakeShopify([shopify_order(3, T0 + timedelta(minutes=1)), bad]))
        self.assertEqual(self.rows(), [("gid://shopify/Order/1", "PAID", 1999)])
        self.assertEqual(self.watermark(), T0)


if __name__ == "__main__":
    unittest.main()
