"""Run one Shopify sync into Postgres.

Needs these settings, either exported in the shell or in a .env file in the
project root (.env is gitignored):

    SHOPIFY_STORE_DOMAIN    your-store.myshopify.com
    SHOPIFY_CLIENT_ID       from the Shopify app
    SHOPIFY_CLIENT_SECRET   from the Shopify app
    DATABASE_URL            e.g. postgresql://localhost/order_sync

The database must already have the tables from db/schema.sql. See README.
"""

import os

from connectors.shopify_connector import ShopifyConnector
from sync.sync_shopify import SyncResult, sync_shopify


def database_url() -> str:
    url = os.environ.get("DATABASE_URL")
    if not url:
        raise SystemExit(
            "DATABASE_URL is not set. Add a line like\n"
            "    DATABASE_URL=postgresql://localhost/order_sync\n"
            "to .env, or export it in your shell."
        )
    return url


def connect(url: str):
    try:
        import psycopg
    except ImportError:
        raise SystemExit(
            "psycopg is not installed. Run:  pip install -r requirements.txt"
        ) from None
    return psycopg.connect(url)


def summary(result: SyncResult) -> str:
    c = result.counts
    return (
        f"sync run {result.run_id}: {result.status}\n"
        f"fetched {c.fetched} orders: "
        f"{c.inserted} inserted, {c.updated} updated, {c.skipped} unchanged, "
        f"{c.failed} failed (see failed_records)\n"
        f"watermark: {result.watermark.isoformat() if result.watermark else 'none'}"
    )


def main() -> None:
    # from_env() also loads .env into os.environ, so it runs before database_url()
    shopify = ShopifyConnector.from_env()
    with connect(database_url()) as conn:
        result = sync_shopify(conn, shopify)
    print(summary(result))


if __name__ == "__main__":
    main()
