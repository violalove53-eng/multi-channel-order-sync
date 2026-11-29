"""Schema mapping: Shopify GraphQL order node -> CanonicalOrder.

The orders query in shopify_connector.py doesn't fetch the customer, paidAt or
fulfillment timestamps yet, so buyer_name, paid_at and shipped_at stay None.
The full node is still kept in raw_payload, so they can be backfilled later.
"""

from datetime import datetime
from decimal import Decimal

from core.models import CanonicalOrder, RawOrder

# Every displayFinancialStatus / displayFulfillmentStatus value we know how to map.
# Anything else (a value Shopify adds later, a typo, a missing field) raises,
# so it can't be silently filed as UNPAID.
KNOWN_FINANCIAL = {
    "PENDING", "AUTHORIZED", "PARTIALLY_PAID",   # money not fully in yet
    "PAID", "PARTIALLY_REFUNDED",                # money in
    "REFUNDED",
    "VOIDED", "EXPIRED",                         # order is over
}
KNOWN_FULFILLMENT = {
    "UNFULFILLED", "PARTIALLY_FULFILLED", "FULFILLED", "RESTOCKED",
    "PENDING_FULFILLMENT", "OPEN", "IN_PROGRESS", "ON_HOLD", "SCHEDULED",
    "REQUEST_DECLINED",
}


def map_status(financial: str | None, fulfillment: str | None) -> str:
    """Collapse Shopify's two status fields into the canonical status enum.

    Raises ValueError for any value not in KNOWN_FINANCIAL / KNOWN_FULFILLMENT,
    including None. Shopify's order node doesn't report delivery, so DELIVERED
    never comes from here.
    """
    if financial not in KNOWN_FINANCIAL:
        raise ValueError(f"unknown Shopify displayFinancialStatus: {financial!r}")
    if fulfillment not in KNOWN_FULFILLMENT:
        raise ValueError(f"unknown Shopify displayFulfillmentStatus: {fulfillment!r}")

    if financial == "REFUNDED":
        return "REFUNDED"
    if financial in {"VOIDED", "EXPIRED"}:
        return "CANCELLED"
    if fulfillment == "FULFILLED":
        return "SHIPPED"
    if financial in {"PAID", "PARTIALLY_REFUNDED"}:
        return "PAID"
    if financial in {"PENDING", "AUTHORIZED", "PARTIALLY_PAID"}:
        return "UNPAID"
    raise AssertionError(f"unreachable: {financial!r}")  # every KNOWN_FINANCIAL value is handled above


def to_cents(amount: str) -> int:
    """'12.34' -> 1234. Decimal, never float, so no rounding drift."""
    cents = Decimal(amount) * 100
    if cents != cents.to_integral_value():
        raise ValueError(f"amount has more than 2 decimal places: {amount!r}")
    return int(cents)


def _parse_time(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def map_shopify_order(raw: RawOrder) -> CanonicalOrder:
    node = raw.payload
    money = node["totalPriceSet"]["shopMoney"]
    return CanonicalOrder(
        source=raw.source,
        source_order_id=raw.source_order_id,
        status=map_status(node.get("displayFinancialStatus"),
                          node.get("displayFulfillmentStatus")),
        total_amount=to_cents(money["amount"]),
        currency=money["currencyCode"],
        created_at=_parse_time(node["createdAt"]),
        raw_payload=node,
    )
