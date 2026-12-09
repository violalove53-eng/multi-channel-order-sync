"""Write the sync_runs log and the failed_records dead-letter table.

One sync_runs row per run: committed as 'running' when the run starts, so a
crash still leaves a trace, and finished with its counts and how it ended.
failed_records holds every order that couldn't be mapped or written, with its
raw payload and the error, so it can be fixed and replayed later.
"""

import json
from dataclasses import dataclass
from typing import Iterable

from core.writer import FailedOrder

# Skip the insert if the same order is already open in failed_records with the
# same payload and error: the 15-minute overlap re-fetches recent orders, and
# a bad order shouldn't get a new row every run until it's fixed.
INSERT_FAILED_SQL = """
INSERT INTO failed_records (source, source_order_id, sync_run_id, raw_payload, error)
SELECT %(source)s, %(source_order_id)s, %(run_id)s, %(raw_payload)s::jsonb, %(error)s
WHERE NOT EXISTS (
    SELECT 1 FROM failed_records
    WHERE source = %(source)s
      AND source_order_id = %(source_order_id)s
      AND resolved_at IS NULL
      AND raw_payload = %(raw_payload)s::jsonb
      AND error = %(error)s
)
"""


@dataclass
class RunCounts:
    fetched: int = 0
    inserted: int = 0
    updated: int = 0
    skipped: int = 0
    failed: int = 0


def start_run(conn, source: str) -> int:
    """Insert a 'running' row and commit it; returns the run id."""
    row = conn.execute(
        "INSERT INTO sync_runs (source, status) VALUES (%s, 'running') RETURNING id",
        (source,),
    ).fetchone()
    conn.commit()
    return row[0]


def record_failures(conn, run_id: int, failures: Iterable[FailedOrder]) -> None:
    """Add failed records inside the caller's transaction (no commit here)."""
    for failure in failures:
        conn.execute(INSERT_FAILED_SQL, {
            "source": failure.source,
            "source_order_id": failure.source_order_id,
            "run_id": run_id,
            "raw_payload": json.dumps(failure.raw_payload),
            "error": failure.error,
        })


def finish_run(conn, run_id: int, status: str, counts: RunCounts,
               error: str | None = None) -> None:
    """Stamp finished_at, the counts and the outcome on the run row, and commit."""
    conn.execute(
        """
        UPDATE sync_runs
           SET finished_at = now(), status = %s, error = %s,
               fetched = %s, inserted = %s, updated = %s, skipped = %s, failed = %s
         WHERE id = %s
        """,
        (status, error, counts.fetched, counts.inserted, counts.updated,
         counts.skipped, counts.failed, run_id),
    )
    conn.commit()
