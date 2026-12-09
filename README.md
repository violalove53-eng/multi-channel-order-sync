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

## Run it

Needs Python 3.10+ and a running Postgres (any recent version).

1. Install the Postgres driver, ideally in a virtualenv:

   ```
   python3 -m venv .venv
   source .venv/bin/activate
   pip install -r requirements.txt
   ```

2. Create a database and the tables. `db/schema.sql` is safe to re-run; it also upgrades an older `orders` table.

   ```
   createdb order_sync
   psql -d order_sync -f db/schema.sql
   ```

3. Put the settings in `.env` in the project root (gitignored), or export them in your shell:

   ```
   SHOPIFY_STORE_DOMAIN=your-store.myshopify.com
   SHOPIFY_CLIENT_ID=...
   SHOPIFY_CLIENT_SECRET=...
   DATABASE_URL=postgresql://localhost/order_sync
   ```

4. Run one sync:

   ```
   python3 main.py
   ```

   It prints how many orders it fetched, inserted, updated and left unchanged, and the new watermark.
   The first run is a full sync; later runs fetch only orders updated since the watermark (minus a 15-minute overlap).

Tests: `python3 -m unittest -v`. The Postgres tests run only when `ORDER_SYNC_TEST_DSN` points at a scratch database, e.g. `ORDER_SYNC_TEST_DSN=postgresql://localhost/order_sync_test`.

## Numbers

_(to be filled in after the first full sync)_

- Total orders synced:
- Duplicates absorbed on re-run:
- Full-sync duration:

## Layout

```
connectors/   one connector per source (tiktok_csv, shopify_api)
core/         normalize, idempotent writer, watermark store
sync/         one sync job per source (sync_shopify: watermark -> fetch -> map -> write)
db/           schema.sql
main.py       runs one Shopify sync into Postgres (DATABASE_URL)
docs/         design.md — full design notes
sample_data/  fake sample exports (real exports are gitignored, they contain buyer PII)
```
