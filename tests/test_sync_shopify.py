"""Tests for load_watermark, save_watermark and sync_shopify.

No database and no network: FakeConn stands in for a psycopg 3 connection
and keeps the watermarks and orders tables in dicts; FakeShopify returns canned orders.
The real upsert SQL is tested against Postgres in test_writer_postgres.py.

Run from the project root:
    python3 -m unittest -v
"""

import copy
import json
import unittest
from datetime import datetime, timedelta, timezone

from core.models import RawOrder
from sync.sync_shopify import OVERLAP, load_watermark, save_watermark, sync_shopify

T0 = datetime(2026, 11, 26, 12, 0, tzinfo=timezone.utc)


class FakeResult:
    def __init__(self, row):
        self._row = row

    def fetchone(self):
        return self._row


class FakeConn:
    """Understands only the SQL the sync sends, and behaves like one transaction.

    Writes go to a pending copy of the tables; commit() keeps them, rollback()
    throws them away, and savepoints undo just one row. watermarks, orders,
    sync_runs and failed_records show what's committed, like a second reader would.
    """

    def __init__(self, watermarks=None, fail_order_write=False, bad_row_ids=()):
        self._committed = {"watermarks": dict(watermarks or {}), "orders": {},
                           "sync_runs": {}, "failed_records": []}
        self._pending = copy.deepcopy(self._committed)
        self._savepoint = None
        self.commits = 0
        self.rollbacks = 0
        self.writes = 0
        self.fail_order_write = fail_order_write
        # Orders whose INSERT fails like a Postgres data error (SQLSTATE 22003)
        self.bad_row_ids = set(bad_row_ids)

    @property
    def watermarks(self):
        return self._committed["watermarks"]

    @property
    def orders(self):
        return self._committed["orders"]

    @property
    def sync_runs(self):
        return self._committed["sync_runs"]

    @property
    def failed_records(self):
        return self._committed["failed_records"]

    def execute(self, sql, params=None):
        sql = " ".join(sql.split())
        state = self._pending
        if sql == "SAVEPOINT write_order":
            self._savepoint = copy.deepcopy(state["orders"])
            return FakeResult(None)
        if sql == "ROLLBACK TO SAVEPOINT write_order":
            state["orders"] = self._savepoint
            return FakeResult(None)
        if sql == "RELEASE SAVEPOINT write_order":
            self._savepoint = None
            return FakeResult(None)
        if sql.startswith("SELECT last_synced_at FROM watermarks"):
            (source,) = params
            value = state["watermarks"].get(source)
            return FakeResult((value,) if value is not None else None)
        if sql.startswith("INSERT INTO watermarks"):
            source, last_synced_at = params
            state["watermarks"][source] = last_synced_at
            self.writes += 1
            return FakeResult(None)
        if sql.startswith("INSERT INTO orders"):
            if self.fail_order_write:
                raise RuntimeError("database down")
            source, source_order_id = params[0], params[1]
            if source_order_id in self.bad_row_ids:
                raise FakeDataError("bigint out of range")
            inserted = (source, source_order_id) not in state["orders"]
            state["orders"][(source, source_order_id)] = params
            return FakeResult((inserted,))
        if sql.startswith("INSERT INTO sync_runs"):
            run_id = len(state["sync_runs"]) + 1
            state["sync_runs"][run_id] = {"source": params[0], "status": "running"}
            return FakeResult((run_id,))
        if sql.startswith("UPDATE sync_runs"):
            status, error, fetched, inserted, updated, skipped, failed, run_id = params
            state["sync_runs"][run_id].update(
                status=status, error=error, fetched=fetched, inserted=inserted,
                updated=updated, skipped=skipped, failed=failed)
            return FakeResult(None)
        if sql.startswith("INSERT INTO failed_records"):
            state["failed_records"].append(dict(params))
            return FakeResult(None)
        raise AssertionError(f"unexpected SQL: {sql}")

    def commit(self):
        self.commits += 1
        self._committed = copy.deepcopy(self._pending)

    def rollback(self):
        self.rollbacks += 1
        self._pending = copy.deepcopy(self._committed)


class FakeDataError(Exception):
    sqlstate = "22003"


class FakeShopify:
    def __init__(self, orders):
        self.orders = orders
        self.calls = []

    def fetch_orders(self, since):
        self.calls.append(since)
        return list(self.orders)


def order(n, updated_at):
    node = {
        "id": f"gid://shopify/Order/{n}",
        "name": f"#{n}",
        "createdAt": "2026-11-20T10:00:00Z",
        "updatedAt": updated_at.isoformat(),
        "displayFinancialStatus": "PAID",
        "displayFulfillmentStatus": "UNFULFILLED",
        "totalPriceSet": {"shopMoney": {"amount": "19.99", "currencyCode": "USD"}},
    }
    return RawOrder("shopify", node["id"], updated_at, node)


class LoadWatermarkTests(unittest.TestCase):

    def test_returns_none_when_no_row(self):
        self.assertIsNone(load_watermark(FakeConn(), "shopify"))

    def test_returns_stored_value(self):
        conn = FakeConn({"shopify": T0})
        self.assertEqual(load_watermark(conn, "shopify"), T0)

    def test_reads_only_its_own_source(self):
        conn = FakeConn({"tiktok": T0})
        self.assertIsNone(load_watermark(conn, "shopify"))


class SaveWatermarkTests(unittest.TestCase):

    def test_inserts_new_row_and_commits(self):
        conn = FakeConn()
        save_watermark(conn, "shopify", T0)
        self.assertEqual(conn.watermarks["shopify"], T0)
        self.assertEqual(conn.commits, 1)

    def test_overwrites_existing_row(self):
        conn = FakeConn({"shopify": T0})
        later = T0 + timedelta(hours=1)
        save_watermark(conn, "shopify", later)
        self.assertEqual(conn.watermarks["shopify"], later)


class SyncShopifyTests(unittest.TestCase):

    def test_first_run_does_full_sync_and_saves_max(self):
        conn = FakeConn()
        shopify = FakeShopify([order(1, T0), order(2, T0 + timedelta(minutes=5))])
        sync_shopify(conn, shopify)
        self.assertEqual(shopify.calls, [None])
        self.assertEqual(conn.watermarks["shopify"], T0 + timedelta(minutes=5))

    def test_rewinds_15_minutes_from_stored_watermark(self):
        conn = FakeConn({"shopify": T0})
        shopify = FakeShopify([])
        sync_shopify(conn, shopify)
        self.assertEqual(shopify.calls, [T0 - OVERLAP])

    def test_advances_to_latest_updated_at_regardless_of_order(self):
        conn = FakeConn({"shopify": T0})
        latest = T0 + timedelta(minutes=30)
        shopify = FakeShopify([
            order(1, T0 + timedelta(minutes=10)),
            order(2, latest),
            order(3, T0 + timedelta(minutes=20)),
        ])
        sync_shopify(conn, shopify)
        self.assertEqual(conn.watermarks["shopify"], latest)

    def test_overlap_orders_never_move_watermark_backwards(self):
        # Orders inside the 15-minute rewind are older than the stored watermark.
        conn = FakeConn({"shopify": T0})
        shopify = FakeShopify([order(1, T0 - timedelta(minutes=10))])
        sync_shopify(conn, shopify)
        self.assertEqual(conn.watermarks["shopify"], T0)
        self.assertEqual(conn.writes, 0)

    def test_first_run_with_no_orders_saves_nothing(self):
        conn = FakeConn()
        sync_shopify(conn, FakeShopify([]))
        self.assertNotIn("shopify", conn.watermarks)
        self.assertEqual(conn.writes, 0)

    def test_no_new_orders_skips_the_write(self):
        conn = FakeConn({"shopify": T0})
        sync_shopify(conn, FakeShopify([order(1, T0)]))
        self.assertEqual(conn.writes, 0)

    def test_fetch_failure_leaves_watermark_untouched(self):
        class Boom(FakeShopify):
            def fetch_orders(self, since):
                raise RuntimeError("Shopify down")

        conn = FakeConn({"shopify": T0})
        with self.assertRaises(RuntimeError):
            sync_shopify(conn, Boom([]))
        self.assertEqual(conn.watermarks["shopify"], T0)
        self.assertEqual(conn.writes, 0)

    def test_writes_every_fetched_order_including_overlap_duplicates(self):
        conn = FakeConn({"shopify": T0})
        shopify = FakeShopify([
            order(1, T0 - timedelta(minutes=10)),   # inside the rewind, already written last run
            order(2, T0 + timedelta(minutes=5)),
        ])
        sync_shopify(conn, shopify)
        self.assertEqual(set(conn.orders), {
            ("shopify", "gid://shopify/Order/1"),
            ("shopify", "gid://shopify/Order/2"),
        })

    def test_order_write_failure_leaves_watermark_untouched(self):
        conn = FakeConn({"shopify": T0}, fail_order_write=True)
        with self.assertRaises(RuntimeError):
            sync_shopify(conn, FakeShopify([order(1, T0 + timedelta(minutes=5))]))
        self.assertEqual(conn.watermarks["shopify"], T0)
        self.assertEqual(conn.writes, 0)
        self.assertEqual(conn.rollbacks, 1)

    # --- SEC-007: one bad order is set aside, the rest go on ------------------

    def test_unknown_shopify_status_goes_to_failed_records_and_rest_is_written(self):
        bad = order(2, T0 + timedelta(minutes=5))
        bad.payload["displayFinancialStatus"] = "SOMETHING_NEW"
        conn = FakeConn({"shopify": T0})
        result = sync_shopify(conn, FakeShopify([order(1, T0 + timedelta(minutes=1)), bad]))
        self.assertEqual(set(conn.orders), {("shopify", "gid://shopify/Order/1")})
        self.assertEqual(len(conn.failed_records), 1)
        failed = conn.failed_records[0]
        self.assertEqual(failed["source_order_id"], "gid://shopify/Order/2")
        self.assertIn("SOMETHING_NEW", failed["error"])
        self.assertEqual(json.loads(failed["raw_payload"]), bad.payload)
        self.assertEqual(failed["run_id"], result.run_id)
        # The watermark moves past the bad order; it's kept in failed_records
        self.assertEqual(conn.watermarks["shopify"], T0 + timedelta(minutes=5))
        self.assertEqual(result.status, "partial")

    def test_row_the_database_rejects_goes_to_failed_records(self):
        conn = FakeConn(bad_row_ids={"gid://shopify/Order/2"})
        result = sync_shopify(conn, FakeShopify([
            order(1, T0), order(2, T0 + timedelta(minutes=1)), order(3, T0 + timedelta(minutes=2)),
        ]))
        self.assertEqual(set(conn.orders), {
            ("shopify", "gid://shopify/Order/1"),
            ("shopify", "gid://shopify/Order/3"),
        })
        self.assertEqual([f["source_order_id"] for f in conn.failed_records],
                         ["gid://shopify/Order/2"])
        self.assertIn("bigint out of range", conn.failed_records[0]["error"])
        self.assertEqual((result.counts.inserted, result.counts.failed), (2, 1))

    # --- SEC-007: every run is logged in sync_runs ------------------------------

    def test_clean_run_is_logged_ok_with_counts(self):
        conn = FakeConn()
        result = sync_shopify(conn, FakeShopify([order(1, T0), order(2, T0)]))
        run = conn.sync_runs[result.run_id]
        self.assertEqual(run["status"], "ok")
        self.assertEqual((run["fetched"], run["inserted"], run["updated"],
                          run["skipped"], run["failed"]), (2, 2, 0, 0, 0))
        self.assertIsNone(run["error"])
        self.assertEqual(conn.failed_records, [])

    def test_partial_run_is_logged_with_failed_count(self):
        bad = order(2, T0)
        bad.payload["totalPriceSet"]["shopMoney"]["amount"] = "not a number"
        conn = FakeConn()
        result = sync_shopify(conn, FakeShopify([order(1, T0), bad]))
        run = conn.sync_runs[result.run_id]
        self.assertEqual((run["status"], run["fetched"], run["inserted"], run["failed"]),
                         ("partial", 2, 1, 1))

    def test_fetch_failure_is_logged_as_failed_run(self):
        class Boom(FakeShopify):
            def fetch_orders(self, since):
                raise RuntimeError("Shopify down")

        conn = FakeConn({"shopify": T0})
        with self.assertRaises(RuntimeError):
            sync_shopify(conn, Boom([]))
        (run,) = conn.sync_runs.values()
        self.assertEqual(run["status"], "failed")
        self.assertIn("Shopify down", run["error"])

    def test_database_failure_keeps_nothing_from_the_run(self):
        # Not a problem with one row, so nothing is set aside: the whole run stops
        conn = FakeConn({"shopify": T0}, fail_order_write=True)
        with self.assertRaises(RuntimeError):
            sync_shopify(conn, FakeShopify([order(1, T0 + timedelta(minutes=5))]))
        self.assertEqual(conn.failed_records, [])
        self.assertEqual(conn.watermarks["shopify"], T0)
        (run,) = conn.sync_runs.values()
        self.assertEqual((run["status"], run["fetched"]), ("failed", 1))
        self.assertIn("database down", run["error"])


if __name__ == "__main__":
    unittest.main()
