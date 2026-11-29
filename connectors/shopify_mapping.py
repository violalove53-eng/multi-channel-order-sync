"""Schema mapping: Shopify GraphQL order node -> CanonicalOrder.

The orders query in shopify_connector.py doesn't fetch the customer, paidAt or
fulfillment timestamps yet, so buyer_name, paid_at and shipped_at stay None.
The full node is still kept in raw_payload, so they can be backfilled later.
"""

from datetime import datetime
from decimal import Decimal

from core.models import CanonicalOrder, RawOrder

# Step 1 table: payment statuses that mean the order is over.
TERMINAL_BY_FINANCIAL = {
    "REFUNDED": "REFUNDED",
    "VOIDED": "CANCELLED",
    "EXPIRED": "CANCELLED",
}

# Step 2 tables: how far the payment got, and how far the shipping got.
PAYMENT_PROGRESS = {
    "PENDING": "UNPAID",
    "AUTHORIZED": "UNPAID",          # card held, money not taken yet
    "PARTIALLY_PAID": "UNPAID",      # money not all in yet
    "PAID": "PAID",
    "PARTIALLY_REFUNDED": "PAID",    # some money back, but the order still stands
}
FULFILLMENT_PROGRESS = {
    "FULFILLED": "SHIPPED",          # only a full shipment counts as shipped
    "PARTIALLY_FULFILLED": None,     # None = not shipped yet, so shipping adds nothing
    "UNFULFILLED": None,
    "RESTOCKED": None,
    "PENDING_FULFILLMENT": None,
    "OPEN": None,
    "IN_PROGRESS": None,
    "ON_HOLD": None,
    "SCHEDULED": None,
    "REQUEST_DECLINED": None,
}

# Every value we know how to map. Anything else (a value Shopify adds later,
# a typo, a missing field) raises, so it can't be silently filed as UNPAID.
KNOWN_FINANCIAL = set(TERMINAL_BY_FINANCIAL) | set(PAYMENT_PROGRESS)
KNOWN_FULFILLMENT = set(FULFILLMENT_PROGRESS)

# Order of the forward statuses: a later one means the order got further.
FORWARD_ORDER = ["UNPAID", "PAID", "SHIPPED", "DELIVERED"]


def map_status(financial: str | None, fulfillment: str | None) -> str:
    """Turn Shopify's two status fields into one canonical status.

    Think of it as two simple questions:
      1. Is the order over (refunded or cancelled)? If so, that's the answer.
      2. Otherwise: how far did the payment get, how far did the shipping get?
         Take whichever got further.

    Raises ValueError for any value it doesn't know, including None.
    Shopify's order node doesn't report delivery, so DELIVERED never comes from here.
    """
    # Refuse anything we don't recognise
    if financial not in KNOWN_FINANCIAL:
        raise ValueError(f"unknown Shopify displayFinancialStatus: {financial!r}")
    if fulfillment not in KNOWN_FULFILLMENT:
        raise ValueError(f"unknown Shopify displayFulfillmentStatus: {fulfillment!r}")

    # Question 1: is the order over?
    if financial in TERMINAL_BY_FINANCIAL:
        return TERMINAL_BY_FINANCIAL[financial]

    # Question 2: how far did payment and shipping each get? Take the further one.
    payment = PAYMENT_PROGRESS[financial]          # "UNPAID" or "PAID"
    shipping = FULFILLMENT_PROGRESS[fulfillment]   # "SHIPPED" or None
    if shipping is None:                           # nothing shipped yet, so payment decides
        return payment
    return max(payment, shipping, key=FORWARD_ORDER.index)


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
