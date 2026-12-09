"""Tests for ShopifyConnector.fetch_orders.

No network: urlopen is replaced with fake responses, so these tests never
contact Shopify and never read .env.

Run from the project root:
    python3 -m unittest -v
"""

import io
import json
import os
import tempfile
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from connectors.shopify_connector import (
    _OPENER,
    FULFILLMENTS_LIMIT,
    LINE_ITEMS_LIMIT,
    PAGE_SIZE,
    TRACKING_LIMIT,
    ShopifyConnector,
    _build_opener,
    _load_dotenv,
    _RefuseRedirect,
)
from core.models import RawOrder
from core.retry import RetryableError

URLOPEN = "connectors.shopify_connector._urlopen"


def fake_response(body: dict) -> io.BytesIO:
    """What urlopen returns: something that works in `with` and has .read()."""
    return io.BytesIO(json.dumps(body).encode())


def token_response() -> io.BytesIO:
    return fake_response({"access_token": "test-token", "scope": "read_orders"})


def orders_response(
    *nodes: dict, has_next_page: bool = False, end_cursor: str | None = None
) -> io.BytesIO:
    """The shape Shopify's GraphQL API returns: data -> orders -> edges -> node."""
    return fake_response(
        {
            "data": {
                "orders": {
                    "edges": [{"node": node} for node in nodes],
                    "pageInfo": {"hasNextPage": has_next_page, "endCursor": end_cursor},
                }
            }
        }
    )


def order_node(number: int, updated_at: str = "2026-11-20T14:03:22Z") -> dict:
    return {
        "id": f"gid://shopify/Order/{5000 + number}",
        "name": f"#{1000 + number}",
        "updatedAt": updated_at,
        "displayFinancialStatus": "PAID",
    }


class FetchOrdersTest(unittest.TestCase):

    def setUp(self):
        self.connector = ShopifyConnector("test-store.myshopify.com", "id", "secret")

    def fetch(self, *responses, since=None):
        """Call fetch_orders with fake responses; return (orders, requests sent)."""
        # side_effect hands out one response per urlopen call, in order.
        # An unexpected extra call raises StopIteration and fails the test.
        with patch(URLOPEN, side_effect=list(responses)) as urlopen:
            with redirect_stdout(io.StringIO()):  # hide the "granted scopes" print
                orders = self.connector.fetch_orders(since)
        requests = [call.args[0] for call in urlopen.call_args_list]
        return orders, requests

    # --- The loop: each edge["node"] becomes one RawOrder ---

    def test_each_node_becomes_one_raw_order(self):
        orders, _ = self.fetch(
            token_response(), orders_response(order_node(1), order_node(2))
        )

        self.assertEqual(len(orders), 2)
        self.assertIsInstance(orders[0], RawOrder)
        self.assertEqual(orders[0].source, "shopify")

    def test_empty_page_returns_empty_list(self):
        orders, _ = self.fetch(token_response(), orders_response())

        self.assertEqual(orders, [])

    def test_uses_gid_not_display_name_as_key(self):
        orders, _ = self.fetch(token_response(), orders_response(order_node(1)))

        self.assertEqual(orders[0].source_order_id, "gid://shopify/Order/5001")

    def test_from_env_reads_env_file(self):
        fake_env = {
            "SHOPIFY_STORE_DOMAIN": "test-store.myshopify.com",
            "SHOPIFY_CLIENT_ID": "id",
            "SHOPIFY_CLIENT_SECRET": "secret",
        }

        with patch(
            "connectors.shopify_connector._load_dotenv"
        ) as load_dotenv, patch.dict(os.environ, fake_env, clear=True):
            connector = ShopifyConnector.from_env()

        load_dotenv.assert_called_once_with()
        self.assertEqual(connector.store_domain, "test-store.myshopify.com")

    def test_dotenv_skips_comments_and_blank_lines(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, ".env")
            with open(path, "w") as fh:
                fh.write("# comment\n\nSHOPIFY_STORE_DOMAIN=store.com\n# another comment\nSHOPIFY_CLIENT_ID=id\nSHOPIFY_CLIENT_SECRET=secret\n")

            with patch.dict(os.environ, {}, clear=True):
                _load_dotenv(path)
                self.assertEqual(os.environ.get("SHOPIFY_STORE_DOMAIN"), "store.com")


    def test_source_updated_at_is_parsed(self):
        orders, _ = self.fetch(token_response(), orders_response(order_node(1)))

        self.assertEqual(
            orders[0].source_updated_at,
            datetime(2026, 11, 20, 14, 3, 22, tzinfo=timezone.utc),
        )

    def test_since_is_used_as_is(self):
        # The 15-minute rewind now lives in sync_shopify, so the connector must not rewind again
        since = datetime(2026, 11, 20, 15, 0, tzinfo=timezone.utc)
        _, requests = self.fetch(token_response(), orders_response(), since=since)

        body = json.loads(requests[1].data)
        self.assertEqual(
            body["variables"]["queryStr"], "updated_at:>='2026-11-20T15:00:00Z'"
        )

    # --- Pagination: keep fetching until hasNextPage is false ---

    def test_full_sync_returns_every_page_in_order(self):
        nodes = [order_node(n) for n in range(120)]
        orders, requests = self.fetch(
            token_response(),
            orders_response(*nodes[:50], has_next_page=True, end_cursor="c1"),
            orders_response(*nodes[50:100], has_next_page=True, end_cursor="c2"),
            orders_response(*nodes[100:]),
        )

        self.assertEqual(len(orders), 120)
        self.assertEqual(
            [o.source_order_id for o in orders], [n["id"] for n in nodes]
        )
        # One token request, then one request per page.
        self.assertEqual(len(requests), 4)

    def test_burst_inside_overlap_window_is_fully_returned(self):
        # 80 orders all updated in the same second, inside the 15-minute overlap
        # (sync_shopify passes since = watermark - 15 min). Without pagination
        # every run would see the same first 50 and the watermark would never
        # move past them.
        since = datetime(2026, 11, 20, 14, 45, tzinfo=timezone.utc)
        nodes = [order_node(n, updated_at="2026-11-20T14:50:00Z") for n in range(80)]
        orders, requests = self.fetch(
            token_response(),
            orders_response(*nodes[:50], has_next_page=True, end_cursor="c1"),
            orders_response(*nodes[50:]),
            since=since,
        )

        self.assertEqual(len(orders), 80)
        self.assertEqual(len({o.source_order_id for o in orders}), 80)
        # The since filter is sent on every page, not just the first.
        for request in requests[1:]:
            body = json.loads(request.data)
            self.assertEqual(
                body["variables"]["queryStr"], "updated_at:>='2026-11-20T14:45:00Z'"
            )

    def test_next_request_carries_the_cursor(self):
        _, requests = self.fetch(
            token_response(),
            orders_response(order_node(1), has_next_page=True, end_cursor="cursor-abc"),
            orders_response(order_node(2)),
        )

        first = json.loads(requests[1].data)
        second = json.loads(requests[2].data)
        self.assertIsNone(first["variables"]["after"])
        self.assertEqual(second["variables"]["after"], "cursor-abc")
        self.assertIn("pageInfo", first["query"])

    def test_query_asks_for_cancel_payment_and_shipping_fields(self):
        # SEC-004
        _, requests = self.fetch(token_response(), orders_response(order_node(1)))

        body = json.loads(requests[1].data)
        for field in ("cancelledAt", "processedAt", "fulfillments", "trackingInfo",
                      "company", "number"):
            self.assertIn(field, body["query"])
        self.assertEqual(body["variables"]["fulfillments"], FULFILLMENTS_LIMIT)
        self.assertEqual(body["variables"]["tracking"], TRACKING_LIMIT)

    # --- SEC-005: line items ---

    def test_query_asks_for_line_item_limit_and_page_info(self):
        _, requests = self.fetch(token_response(), orders_response(order_node(1)))

        body = json.loads(requests[1].data)
        self.assertEqual(body["variables"]["lineItems"], LINE_ITEMS_LIMIT)
        self.assertGreater(LINE_ITEMS_LIMIT, 20)
        self.assertIn("lineItems(first: $lineItems)", body["query"])
        self.assertIn("pageInfo { hasNextPage }", body["query"])

    def test_estimated_query_cost_stays_under_shopify_limit(self):
        # Same arithmetic as the comment above PAGE_SIZE. Guards against raising
        # a limit without lowering PAGE_SIZE; Shopify refuses anything over 1,000.
        line_items = 2 + LINE_ITEMS_LIMIT * 3 + 1          # item + price + money, plus pageInfo
        fulfillments = FULFILLMENTS_LIMIT * (1 + TRACKING_LIMIT)
        per_order = 1 + 2 + line_items + fulfillments
        self.assertLessEqual(2 + PAGE_SIZE * per_order + 1, 1000)

    def test_order_with_more_line_items_than_the_limit_fails_loudly(self):
        cut_off = order_node(1)
        cut_off["lineItems"] = {"nodes": [{}] * LINE_ITEMS_LIMIT,
                                "pageInfo": {"hasNextPage": True}}

        with self.assertRaisesRegex(RuntimeError, "#1001 has more than"):
            self.fetch(token_response(), orders_response(order_node(2), cut_off))

    def test_order_with_all_line_items_is_kept(self):
        whole = order_node(1)
        whole["lineItems"] = {"nodes": [{}] * 3, "pageInfo": {"hasNextPage": False}}

        orders, _ = self.fetch(token_response(), orders_response(whole))

        self.assertEqual(len(orders[0].payload["lineItems"]["nodes"]), 3)

    def test_requests_one_token_per_fetch(self):
        _, requests = self.fetch(
            token_response(),
            orders_response(order_node(1), has_next_page=True, end_cursor="c1"),
            orders_response(order_node(2)),
        )

        token_requests = [r for r in requests if r.full_url.endswith("/oauth/access_token")]
        self.assertEqual(len(token_requests), 1)


class RetryTest(unittest.TestCase):
    """SEC-007: rate limits and passing failures are retried, one request at a time."""

    def setUp(self):
        self.waits = []
        self.connector = ShopifyConnector("test-store.myshopify.com", "id", "secret",
                                          sleep=self.waits.append)

    def fetch(self, *responses):
        with patch(URLOPEN, side_effect=list(responses)) as urlopen:
            with redirect_stdout(io.StringIO()):
                orders = self.connector.fetch_orders(None)
        return orders, urlopen.call_count

    @staticmethod
    def http_error(code, retry_after=None):
        headers = {"Retry-After": retry_after} if retry_after is not None else {}
        return urllib.error.HTTPError("https://x", code, "err", headers, None)

    @staticmethod
    def throttled(requested=930, available=130, restore_rate=100):
        return fake_response({
            "errors": [{"message": "Throttled", "extensions": {"code": "THROTTLED"}}],
            "extensions": {"cost": {
                "requestedQueryCost": requested,
                "throttleStatus": {"maximumAvailable": 2000,
                                   "currentlyAvailable": available,
                                   "restoreRate": restore_rate}}},
        })

    def test_graphql_throttle_waits_for_the_bucket_and_retries_that_page(self):
        orders, calls = self.fetch(
            token_response(),
            orders_response(order_node(1), has_next_page=True, end_cursor="c1"),
            self.throttled(requested=930, available=130, restore_rate=100),
            orders_response(order_node(2)),
        )
        self.assertEqual([o.payload["name"] for o in orders], ["#1001", "#1002"])
        self.assertEqual(calls, 4)          # page 1 is not fetched again
        self.assertEqual(self.waits, [8.0])  # (930 - 130) points / 100 per second

    def test_http_429_uses_retry_after(self):
        orders, _ = self.fetch(token_response(), self.http_error(429, "2"),
                               orders_response(order_node(1)))
        self.assertEqual(len(orders), 1)
        self.assertEqual(self.waits, [2.0])

    def test_5xx_and_dropped_connection_back_off(self):
        orders, _ = self.fetch(
            token_response(),
            self.http_error(503),
            urllib.error.URLError(ConnectionResetError("reset by peer")),
            orders_response(order_node(1)),
        )
        self.assertEqual(len(orders), 1)
        self.assertEqual(self.waits, [1.0, 2.0])

    def test_token_request_is_retried_too(self):
        orders, _ = self.fetch(TimeoutError("timed out"), token_response(),
                               orders_response(order_node(1)))
        self.assertEqual(len(orders), 1)

    def test_gives_up_after_five_tries(self):
        with self.assertRaisesRegex(RetryableError, "HTTP 503"):
            self.fetch(token_response(), *[self.http_error(503) for _ in range(5)])
        self.assertEqual(self.waits, [1.0, 2.0, 4.0, 8.0])

    def test_bad_credentials_are_not_retried(self):
        with self.assertRaises(urllib.error.HTTPError):
            self.fetch(self.http_error(401))
        self.assertEqual(self.waits, [])

    def test_other_graphql_errors_are_not_retried(self):
        with self.assertRaisesRegex(RuntimeError, "GraphQL errors"):
            self.fetch(token_response(), fake_response(
                {"errors": [{"message": "Field 'x' doesn't exist"}]}))
        self.assertEqual(self.waits, [])


class RedirectTest(unittest.TestCase):
    """SEC-003: the access token must never follow a redirect to another host.

    Two throwaway HTTP servers on this machine, no internet: "store" answers
    every request with a 302 to "elsewhere", and "elsewhere" records the
    headers it receives.
    """

    def setUp(self):
        self.received = []  # headers that reached "elsewhere"
        received = self.received

        class Elsewhere(BaseHTTPRequestHandler):
            def do_GET(self):
                received.append(dict(self.headers))
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"{}")

            # Handle GET and POST the same way, so the test catches the redirect either way
            do_POST = do_GET

            def log_message(self, *args):
                pass

        self.elsewhere = self.start(Elsewhere)
        # Same machine, different host name: urllib treats it as another host
        target = f"http://localhost:{self.elsewhere.server_port}/stolen"

        class Store(BaseHTTPRequestHandler):
            def do_POST(self):
                self.send_response(302)
                self.send_header("Location", target)
                self.end_headers()

            def log_message(self, *args):
                pass

        self.store = self.start(Store)
        self.store_url = f"http://127.0.0.1:{self.store.server_port}/admin/api/graphql.json"

    def start(self, handler):
        server = HTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server

    def request(self):
        return urllib.request.Request(
            self.store_url,
            data=b"{}",
            headers={"Content-Type": "application/json",
                     "X-Shopify-Access-Token": "secret-token"},
            method="POST",
        )

    def test_plain_urllib_forwards_the_token(self):
        # The bug, shown with urllib's default redirect handling
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        opener.open(self.request(), timeout=5).close()

        self.assertEqual(len(self.received), 1)
        self.assertEqual(self.received[0].get("X-Shopify-Access-Token"), "secret-token")

    def test_connector_opener_refuses_the_redirect(self):
        # Same handlers as _OPENER, minus any proxy from the environment
        opener = _build_opener(urllib.request.ProxyHandler({}))

        with self.assertRaisesRegex(RuntimeError, "redirected.*localhost"):
            opener.open(self.request(), timeout=5)

        self.assertEqual(self.received, [])

    def test_module_opener_uses_the_refusing_handler(self):
        handlers = _OPENER.handlers
        self.assertTrue(any(isinstance(h, _RefuseRedirect) for h in handlers))
        self.assertFalse(
            any(type(h) is urllib.request.HTTPRedirectHandler for h in handlers)
        )


if __name__ == "__main__":
    unittest.main()
