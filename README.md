# multi-channel-order-sync

Sync orders from multiple sales channels into one canonical store.
Built on real data from my own shops: ~700 TikTok Shop orders (live-commerce, price-tier links) plus a young Shopify storefront.

**Scope: the sync pipeline only.** Idempotent writes, watermark-based incremental sync, per-source schema mapping. No dashboards, no reports — the pipeline is the product.

## Architecture

```
TikTok CSV ──► Connector(TikTok) ──┐
                                    ├──► Normalize (schema mapping) ──► Idempotent upsert ──► Postgres
Shopify API ─► Connector(Shopify) ─┘                                              │
                                                            sync_runs log / failed_records (dead letter)
```

Design notes: [docs/design.md](docs/design.md)

## Core mechanisms

- **Idempotent upsert** — every order is keyed by `(source, source_order_id)`. Re-running a sync skips unchanged records and upserts ones carrying a newer state. Order status is monotonic: a late, stale record can never move an order backwards.
- **Watermark incremental sync** — each connector stores a `last_synced_at` watermark and only fetches newer data, with a deliberate 15-minute overlap window. Overlap duplicates are absorbed by idempotency.
- **Schema mapping** — each source has one mapping table into the canonical order model. Raw payloads are stored verbatim (`raw_payload`) so mappings can be fixed and replayed.
- **Failure handling** — rate limits, 5xx and dropped connections are retried with exponential backoff, waiting as long as Shopify's throttle status says. One order that can't be mapped or written goes to `failed_records` (raw payload + error) and the rest of the batch is kept. Every run writes a `sync_runs` row with its counts and status (`ok`, `partial`, `failed`).

## Numbers

_(to be filled in after the first full sync)_

- Total orders synced:
- Duplicates absorbed on re-run:
- Full-sync duration:

## Local database

`docker-compose.yml` starts PostgreSQL 16 on localhost and loads `db/schema.sql` on first start:

```
docker compose up -d --wait
```

- Connection string: `postgresql://postgres:postgres@localhost:5432/orders` (dev-only password; the port is bound to localhost only).
- Port 5432 already in use? Set `ORDER_SYNC_DB_PORT=5433` in your shell or `.env`, and use that port in the connection string.
- Data lives in the `pgdata` volume, so `docker compose down` keeps it and `docker compose down -v` deletes it.
- **`db/schema.sql` runs automatically only when the volume is empty.** After a schema change, re-run it (it's safe to re-run; it upgrades an existing database):

  ```
  docker compose exec -T db psql -U postgres -d orders -f /docker-entrypoint-initdb.d/01-schema.sql
  ```

  Or start over with `docker compose down -v && docker compose up -d --wait`, which deletes all local data.

Run the Postgres-backed tests against it (needs `pip install "psycopg[binary]"`; each test builds and drops its own schema):

```
ORDER_SYNC_TEST_DSN=postgresql://postgres:postgres@localhost:5432/orders python3 -m unittest -v
```

## Layout

```
connectors/   one connector per source (tiktok_csv, shopify_api)
core/         idempotent writer, retry, sync_runs / failed_records log
sync/         one sync job per source (sync_shopify: watermark -> fetch -> map -> write)
db/           schema.sql (docker-compose.yml at the root runs a local Postgres with it)
docs/         design.md — full design notes
sample_data/  fake sample exports (real exports are gitignored, they contain buyer PII)
```
