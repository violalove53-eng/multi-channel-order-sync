from __future__ import annotations

import http.client
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Callable
from urllib.parse import urlsplit
from datetime import datetime, timezone

from core.connector import OrderConnector
from core.models import RawOrder
from core.retry import RetryableError, retry

API_VERSION = "2026-10"

# Per order: line items, fulfillments (one per shipment), tracking numbers per fulfillment.
# An order with more line items than LINE_ITEMS_LIMIT makes fetch_orders raise
# rather than store a cut-off raw_payload (SEC-005); raise the limit if that happens.
LINE_ITEMS_LIMIT = 30
FULFILLMENTS_LIMIT = 5
TRACKING_LIMIT = 3

# Orders per page. Shopify refuses any single query whose *requested* cost is
# over 1,000 points, and nested lists multiply: a list costs about
# 2 + first x (cost of one item), each object inside costs 1. One order here is
# about 1 + 2 (total price) + (2 + 30 x 3 + 1) (line items) + 5 x (1 + 3) (fulfillments)
# = 116, so 8 orders is about 930. Raising LINE_ITEMS_LIMIT means lowering this.
# Shopify refunds the unused part, so small orders don't actually cost that much.
PAGE_SIZE = 8

ORDERS_QUERY = """
query ShopifyOrders($first: Int!, $queryStr: String, $after: String,
                    $lineItems: Int!, $fulfillments: Int!, $tracking: Int!) {
  orders(first: $first, after: $after, query: $queryStr, sortKey: UPDATED_AT) {
    edges {
      node {
        id
        name
        createdAt
        updatedAt
        processedAt
        cancelledAt
        displayFinancialStatus
        displayFulfillmentStatus
        currencyCode
        totalPriceSet { shopMoney { amount currencyCode } }
        lineItems(first: $lineItems) {
          nodes {
            title
            quantity
            sku
            originalUnitPriceSet { shopMoney { amount currencyCode } }
          }
          pageInfo { hasNextPage }
        }
        fulfillments(first: $fulfillments) {
          status
          createdAt
          trackingInfo(first: $tracking) { company number url }
        }
      }
    }
    pageInfo { hasNextPage endCursor }
  }
}
"""

class _RefuseRedirect(urllib.request.HTTPRedirectHandler):
    """Never follow a redirect from Shopify.

    urllib's default handler follows a redirect and copies our headers onto the
    new request, X-Shopify-Access-Token included, even when the new URL is on a
    different host (SEC-003). The Admin API never needs a redirect: a POST that
    gets redirected comes back as a GET with no body, so it couldn't work anyway.
    Stopping here means the token and the client secret only ever go to
    SHOPIFY_STORE_DOMAIN.
    """

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        from_host = urlsplit(req.full_url).hostname
        to_host = urlsplit(newurl).hostname
        raise RuntimeError(
            f"Shopify request to {from_host} was redirected ({code}) to {to_host}; "
            "not following it, so credentials aren't sent there. "
            "Set SHOPIFY_STORE_DOMAIN to your store's *.myshopify.com domain."
        )


def _build_opener(*handlers: urllib.request.BaseHandler) -> urllib.request.OpenerDirector:
    return urllib.request.build_opener(*handlers, _RefuseRedirect())


# Every request in this module goes through this opener, never plain urlopen
_OPENER = _build_opener()


def _urlopen(req: urllib.request.Request, timeout: float):
    return _OPENER.open(req, timeout=timeout)


# GraphQL error codes that mean "try again later", not "your request is wrong".
# Shopify answers both with HTTP 200 and puts the code in errors[].extensions.code.
TRANSIENT_GRAPHQL_CODES = {"THROTTLED", "INTERNAL_SERVER_ERROR"}


def _retry_after(exc: urllib.error.HTTPError) -> float | None:
    """Seconds from a Retry-After header, if the response has a usable one."""
    value = exc.headers.get("Retry-After") if exc.headers else None
    try:
        return float(value) if value is not None else None
    except ValueError:
        return None


def _throttle_wait(data: dict) -> float | None:
    """How long until the cost bucket holds enough points for this query again.

    Shopify returns extensions.cost with requestedQueryCost and throttleStatus
    {currentlyAvailable, restoreRate (points per second)}. None if it's missing.
    """
    try:
        cost = data["extensions"]["cost"]
        status = cost["throttleStatus"]
        missing = float(cost["requestedQueryCost"]) - float(status["currentlyAvailable"])
        return max(missing, 0.0) / float(status["restoreRate"])
    except (KeyError, TypeError, ValueError, ZeroDivisionError):
        return None


def _transient_codes(errors: list) -> set[str]:
    codes = set()
    for error in errors:
        code = (error.get("extensions") or {}).get("code") if isinstance(error, dict) else None
        if code in TRANSIENT_GRAPHQL_CODES:
            codes.add(code)
    return codes


def _post_json_once(req: urllib.request.Request, timeout: float) -> dict:
    """One request. Raises RetryableError for anything that may pass if we wait."""
    try:
        with _urlopen(req, timeout=timeout) as resp:
            data = json.load(resp)
    except urllib.error.HTTPError as exc:
        # 429: rate limited. 5xx: Shopify's side. Other 4xx (bad credentials,
        # bad request) would fail the same way again, so they aren't retried.
        if exc.code == 429 or exc.code >= 500:
            raise RetryableError(f"Shopify answered HTTP {exc.code}",
                                 _retry_after(exc)) from exc
        raise
    except (urllib.error.URLError, ConnectionError, TimeoutError,
            http.client.HTTPException) as exc:
        raise RetryableError(f"network error talking to Shopify: {exc}") from exc
    errors = data.get("errors") if isinstance(data, dict) else None
    if errors:
        codes = _transient_codes(errors)
        if codes:
            raise RetryableError(f"Shopify GraphQL {', '.join(sorted(codes))}",
                                 _throttle_wait(data))
    return data


def _load_dotenv(path: str = ".env") -> None:
    try:
        with open(path, encoding="utf-8") as fh:
            lines = fh.readlines()
    except FileNotFoundError:
        return
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        os.environ.setdefault(key.strip(), value.strip())

class ShopifyConnector(OrderConnector):

    def __init__(self, store_domain: str, client_id: str, client_secret:str,
                 *, sleep: Callable[[float], None] = time.sleep) -> None:
        self.store_domain = store_domain
        self.client_id = client_id
        self.client_secret = client_secret
        self._sleep = sleep  # tests pass a fake so retries don't really wait

    def _post_json(self, req: urllib.request.Request, timeout: float) -> dict:
        """Send req, retrying rate limits, 5xx and dropped connections (SEC-007)."""
        return retry(lambda: _post_json_once(req, timeout), sleep=self._sleep)

    @classmethod
    def from_env(cls) -> "ShopifyConnector":
        _load_dotenv()
        missing = [k for k in ("SHOPIFY_STORE_DOMAIN", "SHOPIFY_CLIENT_ID",
                               "SHOPIFY_CLIENT_SECRET")
                   if not os.environ.get(k)]
        if missing:
            raise ValueError("missing in .env: " + ", ".join(missing))
        return cls(os.environ["SHOPIFY_STORE_DOMAIN"],
                   os.environ["SHOPIFY_CLIENT_ID"],
                   os.environ["SHOPIFY_CLIENT_SECRET"])

    def _request_token(self) -> str:
        body = urllib.parse.urlencode({
            "grant_type": "client_credentials",
            "client_id": self.client_id,
            "client_secret": self.client_secret,
        }).encode()
        req = urllib.request.Request(
            f"https://{self.store_domain}/admin/oauth/access_token",
            data=body,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            method="POST")
        data = self._post_json(req, timeout=30)
        print("granted scopes:", data.get("scope"))  # For tonight's acceptance check: must include read_orders; delete this line once it works
        return data["access_token"]

    def fetch_orders(self, since: datetime | None) -> list[RawOrder]:
        token = self._request_token()
        query_str = None
        if since is not None:
            stamp = since.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            query_str = f"updated_at:>='{stamp}'"
        orders = []
        after = None
        while True:  # Keep paging until Shopify says there is no next page, so a full sync gets every order
            payload = json.dumps({"query": ORDERS_QUERY,
                                  "variables": {"first": PAGE_SIZE, "queryStr": query_str,
                                                "after": after,
                                                "lineItems": LINE_ITEMS_LIMIT,
                                                "fulfillments": FULFILLMENTS_LIMIT,
                                                "tracking": TRACKING_LIMIT}}).encode()
            req = urllib.request.Request(
                f"https://{self.store_domain}/admin/api/{API_VERSION}/graphql.json",
                data=payload,
                headers={"Content-Type": "application/json",
                         "X-Shopify-Access-Token": token},
                method="POST")
            # One page at a time: a throttle on page 5 retries page 5, not the whole fetch
            data = self._post_json(req, timeout=60)
            if "errors" in data:
                raise RuntimeError(f"Shopify GraphQL errors: {data['errors']}")
            page = data["data"]["orders"]
            for edge in page["edges"]:
                node = edge["node"]
                if node.get("lineItems", {}).get("pageInfo", {}).get("hasNextPage"):
                    # Fail the run (the watermark stays put) instead of storing a cut-off order
                    raise RuntimeError(
                        f"Shopify order {node.get('name')} has more than {LINE_ITEMS_LIMIT} "
                        "line items; raise LINE_ITEMS_LIMIT (and lower PAGE_SIZE) in "
                        "connectors/shopify_connector.py")
                orders.append(RawOrder(
                    source="shopify",
                    source_order_id=node["id"],  # Use the gid as the unique key, not a display name like #1004
                    source_updated_at=datetime.fromisoformat(node["updatedAt"].replace("Z", "+00:00")),
                    payload=node))
            page_info = page["pageInfo"]
            if not page_info["hasNextPage"]:
                break
            after = page_info["endCursor"]
        # Callers should only advance their watermark (max updatedAt) from this full list, never from one page
        return orders
