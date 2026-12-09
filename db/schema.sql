-- Canonical order store for multi-channel-order-sync

CREATE TABLE IF NOT EXISTS orders (
    id              BIGSERIAL PRIMARY KEY,
    source          TEXT NOT NULL,               -- 'tiktok' | 'shopify'
    source_order_id TEXT NOT NULL,
    buyer_name      TEXT,
    status          TEXT NOT NULL,               -- UNPAID | PAID | SHIPPED | DELIVERED | CANCELLED | REFUNDED
    total_amount    BIGINT NOT NULL,             -- minor units (cents), integer math only
    currency        TEXT NOT NULL DEFAULT 'USD',
    price_tier      NUMERIC(10, 2),              -- price-link tier for live-commerce orders
    created_at      TIMESTAMPTZ NOT NULL,
    paid_at         TIMESTAMPTZ,
    shipped_at      TIMESTAMPTZ,
    cancelled_at    TIMESTAMPTZ,
    tracking        JSONB NOT NULL DEFAULT '[]', -- [{carrier, number, url, shipped_at}], one per tracking number
    raw_payload     JSONB NOT NULL,              -- source record, verbatim
    first_seen_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_seen_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (source, source_order_id)             -- the idempotency key
);

-- Upgrade an orders table created before these columns existed.
-- No migration tool yet: re-running this whole file is safe and brings an old table up to date.
ALTER TABLE orders ADD COLUMN IF NOT EXISTS cancelled_at TIMESTAMPTZ;
ALTER TABLE orders ADD COLUMN IF NOT EXISTS tracking JSONB NOT NULL DEFAULT '[]';

CREATE TABLE IF NOT EXISTS watermarks (
    source         TEXT PRIMARY KEY,
    last_synced_at TIMESTAMPTZ NOT NULL
);

CREATE TABLE IF NOT EXISTS sync_runs (
    id          BIGSERIAL PRIMARY KEY,
    source      TEXT NOT NULL,
    started_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    finished_at TIMESTAMPTZ,
    fetched     INT NOT NULL DEFAULT 0,
    inserted    INT NOT NULL DEFAULT 0,
    updated     INT NOT NULL DEFAULT 0,
    skipped     INT NOT NULL DEFAULT 0,
    failed      INT NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS failed_records (
    id           BIGSERIAL PRIMARY KEY,
    source       TEXT NOT NULL,
    raw_payload  JSONB NOT NULL,
    error        TEXT NOT NULL,
    failed_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    resolved_at  TIMESTAMPTZ
);

-- SEC-007: sync_runs records how each run ended; failed_records says which order failed and in which run.
-- status: 'running' while a run is going (a crash leaves it so), then
--         'ok' (every record written), 'partial' (some records went to failed_records),
--         or 'failed' (the run stopped; nothing from it was kept, error says why).
ALTER TABLE sync_runs ADD COLUMN IF NOT EXISTS status TEXT NOT NULL DEFAULT 'running';
ALTER TABLE sync_runs ADD COLUMN IF NOT EXISTS error TEXT;
ALTER TABLE failed_records ADD COLUMN IF NOT EXISTS source_order_id TEXT;
ALTER TABLE failed_records ADD COLUMN IF NOT EXISTS sync_run_id BIGINT REFERENCES sync_runs (id);
CREATE INDEX IF NOT EXISTS failed_records_open
    ON failed_records (source, source_order_id) WHERE resolved_at IS NULL;
