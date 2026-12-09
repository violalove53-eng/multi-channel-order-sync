"""Idempotent writer for the orders table.

Every order is keyed by (source, source_order_id). For each incoming order:
  - not in the table yet          -> insert
  - in the table, carries changes -> update, unless that would move status backwards
  - in the table, nothing changed -> skip

Status only moves forward (UNPAID -> PAID -> SHIPPED -> DELIVERED). CANCELLED and
REFUNDED are terminal: they can be reached from any status, and once there the
status never changes again.

One bad order doesn't sink the batch (SEC-007). Each row is written inside its
own savepoint; if that row fails because of its own data, only that row is
undone, it's returned in WriteResult.failed, and the rest of the batch goes on.
Any other error (lost connection, missing table) undoes the whole batch.
"""

import json
from dataclasses import dataclass, field
from decimal import InvalidOperation
from typing import Any

from core.models import CanonicalOrder

FORWARD_STATUSES = ("UNPAID", "PAID", "SHIPPED", "DELIVERED")
TERMINAL_STATUSES = ("CANCELLED", "REFUNDED")

# The WHERE clause on DO UPDATE decides insert / update / skip in one statement:
#   - the update must be allowed by the status rules, and
#   - something must actually differ (otherwise it's a no-op and counts as skipped).
# When the WHERE is false Postgres returns no row, so an empty RETURNING = skipped.
# xmax = 0 on the returned row means it was freshly inserted rather than updated.
UPSERT_SQL = """
INSERT INTO orders (
    source, source_order_id, buyer_name, status, total_amount, currency,
    price_tier, created_at, paid_at, shipped_at, cancelled_at, tracking, raw_payload
)
VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s::jsonb)
ON CONFLICT (source, source_order_id) DO UPDATE SET
    buyer_name   = EXCLUDED.buyer_name,
    status       = EXCLUDED.status,
    total_amount = EXCLUDED.total_amount,
    currency     = EXCLUDED.currency,
    price_tier   = EXCLUDED.price_tier,
    created_at   = EXCLUDED.created_at,
    paid_at      = EXCLUDED.paid_at,
    shipped_at   = EXCLUDED.shipped_at,
    cancelled_at = EXCLUDED.cancelled_at,
    tracking     = EXCLUDED.tracking,
    raw_payload  = EXCLUDED.raw_payload,
    last_seen_at = now()
WHERE (
        EXCLUDED.status = orders.status
        OR (
            orders.status NOT IN ('CANCELLED', 'REFUNDED')
            AND (
                EXCLUDED.status IN ('CANCELLED', 'REFUNDED')
                OR array_position(ARRAY['UNPAID', 'PAID', 'SHIPPED', 'DELIVERED'], EXCLUDED.status)
                 > array_position(ARRAY['UNPAID', 'PAID', 'SHIPPED', 'DELIVERED'], orders.status)
            )
        )
    )
    AND (orders.buyer_name, orders.status, orders.total_amount, orders.currency,
         orders.price_tier, orders.created_at, orders.paid_at, orders.shipped_at,
         orders.cancelled_at, orders.tracking, orders.raw_payload)
        IS DISTINCT FROM
        (EXCLUDED.buyer_name, EXCLUDED.status, EXCLUDED.total_amount, EXCLUDED.currency,
         EXCLUDED.price_tier, EXCLUDED.created_at, EXCLUDED.paid_at, EXCLUDED.shipped_at,
         EXCLUDED.cancelled_at, EXCLUDED.tracking, EXCLUDED.raw_payload)
RETURNING (xmax = 0) AS inserted
"""


# Postgres error classes that are about one row's data, not about the database:
#   22 data exception (e.g. a number too big for BIGINT)
#   23 integrity constraint violation (e.g. a NOT NULL column left empty)
RECORD_SQLSTATE_CLASSES = ("22", "23")


def is_record_error(exc: BaseException) -> bool:
    """True if exc is about one record's data, so skipping that record is safe.

    Mapping and validation raise ValueError / KeyError / TypeError (or Decimal's
    InvalidOperation) for a record they can't read. psycopg errors carry the
    Postgres SQLSTATE; only data and constraint errors count. Everything else,
    a lost connection included, is not about one record and must stop the run.
    """
    if isinstance(exc, (ValueError, KeyError, TypeError, InvalidOperation)):
        return True
    sqlstate = getattr(exc, "sqlstate", None)
    return isinstance(sqlstate, str) and sqlstate[:2] in RECORD_SQLSTATE_CLASSES


def describe_error(exc: BaseException) -> str:
    return f"{type(exc).__name__}: {exc}"[:2000]


@dataclass
class FailedOrder:
    """One record that couldn't be mapped or written, kept for failed_records."""
    source: str
    source_order_id: str
    raw_payload: dict[str, Any]
    error: str


@dataclass
class WriteResult:
    inserted: int = 0
    updated: int = 0
    skipped: int = 0
    failed: list[FailedOrder] = field(default_factory=list)


def _upsert(conn, order: CanonicalOrder):
    if order.status not in FORWARD_STATUSES + TERMINAL_STATUSES:
        raise ValueError(f"unknown status {order.status!r} for {order.source_order_id}")
    conn.execute("SAVEPOINT write_order")
    try:
        row = conn.execute(UPSERT_SQL, (
            order.source, order.source_order_id, order.buyer_name, order.status,
            order.total_amount, order.currency, order.price_tier, order.created_at,
            order.paid_at, order.shipped_at, order.cancelled_at,
            json.dumps(order.tracking), json.dumps(order.raw_payload),
        )).fetchone()
    except Exception:
        # After an error Postgres refuses every statement until this rollback,
        # so it must run before anything else, failed or not
        conn.execute("ROLLBACK TO SAVEPOINT write_order")
        raise
    conn.execute("RELEASE SAVEPOINT write_order")
    return row


def write_orders(conn, orders: list[CanonicalOrder], *, commit: bool = True) -> WriteResult:
    """Upsert the batch in one transaction; a bad row is skipped, not fatal.

    A row that fails because of its own data is undone and listed in
    result.failed; the other rows are kept. Any other error re-raises, and with
    commit=True the whole batch is rolled back, so the caller never advances
    the watermark past a half-written batch.

    commit=False leaves the transaction open, so the caller can write the
    failed records and the watermark and commit all of it at once (and roll
    all of it back on error).
    """
    result = WriteResult()
    if not orders:
        return result
    try:
        for order in orders:
            try:
                row = _upsert(conn, order)
            except Exception as exc:
                if not is_record_error(exc):
                    raise
                result.failed.append(FailedOrder(
                    order.source, order.source_order_id, order.raw_payload,
                    describe_error(exc)))
                continue
            if row is None:
                result.skipped += 1
            elif row[0]:
                result.inserted += 1
            else:
                result.updated += 1
        if commit:
            conn.commit()
    except Exception:
        if commit:
            conn.rollback()
        raise
    return result
