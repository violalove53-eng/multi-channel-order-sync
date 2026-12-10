from dataclasses import dataclass
from datetime import datetime, timedelta

from connectors.shopify_connector import ShopifyConnector
from connectors.shopify_mapping import map_shopify_order
from core.sync_log import RunCounts, finish_run, record_failures, start_run
from core.writer import FailedOrder, describe_error, is_record_error, write_orders

OVERLAP = timedelta(minutes=15)
SOURCE = "shopify"


@dataclass
class SyncResult:
    run_id: int
    status: str          # 'ok' or 'partial' (some records went to failed_records)
    counts: RunCounts
    watermark: datetime | None = None   # the watermark after this run (None: still no watermark)


def load_watermark(conn, source: str) -> datetime | None:
    # psycopg 3: conn.execute() opens a cursor internally and returns it, so .fetchone() can be chained
    row = conn.execute(
        "SELECT last_synced_at FROM watermarks WHERE source = %s",
        (source,),
    ).fetchone()
    return row[0] if row else None


def save_watermark(conn, source: str, last_synced_at: datetime, *, commit: bool = True) -> None:
    # EXCLUDED is the row we tried to insert, i.e. the new value
    conn.execute(
        """
        INSERT INTO watermarks (source, last_synced_at)
        VALUES (%s, %s)
        ON CONFLICT (source) DO UPDATE
            SET last_synced_at = EXCLUDED.last_synced_at
        """,
        (source, last_synced_at),
    )
    if commit:
        conn.commit()


def _close_failed_run(conn, run_id: int, counts: RunCounts, exc: BaseException) -> None:
    """Undo the run's writes and mark the run 'failed', as far as the database lets us."""
    try:
        conn.rollback()
        finish_run(conn, run_id, "failed", counts, describe_error(exc))
    except Exception:
        # The database itself is the problem (e.g. the connection dropped), so the
        # run row stays 'running'. The caller still gets the original error below.
        pass


def sync_shopify(conn, shopify: ShopifyConnector) -> SyncResult:
    """One Shopify sync run: watermark -> fetch -> map -> write -> new watermark.

    What happens when something goes wrong (SEC-007):
      - Rate limits, Shopify 5xx and dropped connections are retried with
        backoff inside the connector, one page at a time.
      - One order that can't be mapped or written goes to failed_records with
        its raw payload and the error; the rest of the batch is written.
      - Anything else (Shopify still failing after the retries, the database
        going away) stops the run: nothing from it is kept, the watermark
        stays put, and the next run fetches the same orders again.
    Every run gets a sync_runs row with its counts and how it ended.

    The orders, the failed records and the new watermark commit together in
    one transaction, so a run either keeps all three or none.
    """
    run_id = start_run(conn, SOURCE)
    counts = RunCounts()
    try:
        # 1. Load the last saved watermark; None on the first run
        since = load_watermark(conn, SOURCE)

        # 2. Query start: rewind 15 minutes so boundary orders aren't missed; no watermark means full sync
        query_since = since - OVERLAP if since is not None else None

        # 3. max_seen: the latest updatedAt seen in this batch, starting from the stored watermark
        max_seen = since

        # 4. Fetch orders: fetch_orders follows the cursor through every page (pagination branch)
        orders = shopify.fetch_orders(query_since)
        counts.fetched = len(orders)
        for order in orders:
            if max_seen is None or order.source_updated_at > max_seen:
                max_seen = order.source_updated_at

        # 5. Map each order; one that can't be read is set aside, not fatal
        mapped, failures = [], []
        for order in orders:
            try:
                mapped.append(map_shopify_order(order))
            except Exception as exc:
                if not is_record_error(exc):
                    raise
                failures.append(FailedOrder(order.source, order.source_order_id,
                                            order.payload, describe_error(exc)))

        # 6. Write orders to the orders table
        # Why the write must be idempotent: we can fetch the same order more than once.
        #   The 15-minute rewind re-fetches orders already written by the previous run,
        #   and a run that fails midway doesn't advance the watermark, so the next run re-fetches the whole batch.
        # write_orders upserts on (source, source_order_id), so duplicates from the rewind
        # or a retry update or skip the existing row instead of inserting a new one.
        # A row that fails on its own data comes back in written.failed; nothing is committed yet.
        written = write_orders(conn, mapped, commit=False)
        failures.extend(written.failed)
        counts.inserted, counts.updated, counts.skipped = (
            written.inserted, written.updated, written.skipped)
        counts.failed = len(failures)

        # 7. Dead letter: keep each failed order's raw payload and error
        record_failures(conn, run_id, failures)

        # 8. Save max_seen back to the watermarks table, then commit orders,
        # failed records and watermark together.
        # The watermark moves past failed orders on purpose: they are kept in
        # failed_records, and if Shopify changes one it's fetched again. Holding
        # the watermark back would re-fetch and re-fail the same order every run.
        if max_seen is not None and max_seen != since:
            save_watermark(conn, SOURCE, max_seen, commit=False)
        conn.commit()
    except Exception as exc:
        _close_failed_run(conn, run_id, counts, exc)
        raise

    status = "partial" if counts.failed else "ok"
    finish_run(conn, run_id, status, counts)
    return SyncResult(run_id, status, counts, max_seen)
