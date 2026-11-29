"""Schema mapping: Shopify GraphQL order node -> CanonicalOrder.

The orders query in shopify_connector.py doesn't fetch the customer, paidAt or
fulfillment timestamps yet, so buyer_name, paid_at and shipped_at stay None.
The full node is still kept in raw_payload, so they can be backfilled later.
"""

from datetime import datetime
from decimal import Decimal

from core.models import CanonicalOrder, RawOrder

# How a Shopify order's status becomes one of our statuses
# ---------------------------------------------------------
# Shopify gives every order two separate status fields:
#   displayFinancialStatus   - where the money is (paid, refunded, ...)
#   displayFulfillmentStatus - where the goods are (shipped or not)
# We need one status out of six: UNPAID, PAID, SHIPPED, DELIVERED, CANCELLED, REFUNDED.
# The three tables below say what each Shopify value means for us, and
# map_status() reads them in two steps (see its docstring).
# Flowchart and examples: docs/status-mapping.md


# Step 1 table: payment statuses that mean the order is over.
# If the payment status is one of these, nothing else matters.
TERMINAL_BY_FINANCIAL = {
    "REFUNDED": "REFUNDED",    # all the money went back to the buyer
    "VOIDED": "CANCELLED",     # a held card payment was released, money was never taken
    "EXPIRED": "CANCELLED",    # a held card payment wasn't taken before the deadline
}

# Step 2 table A: how far the payment got, for orders that aren't over.
PAYMENT_PROGRESS = {
    "PENDING": "UNPAID",              # payment still processing, or a manual method like bank transfer
    "AUTHORIZED": "UNPAID",           # card checked and held, but the money hasn't been taken yet
    "PARTIALLY_PAID": "UNPAID",       # less than the full amount was taken, so not paid yet
    "PAID": "PAID",                   # the money was taken, or the order was marked as paid
    "PARTIALLY_REFUNDED": "PAID",     # some money went back, but the order still stands
}

# Step 2 table B: how far the shipping got.
# Only a complete shipment moves an order forward; None means "not shipped yet",
# so for those values shipping adds nothing and the payment decides.
FULFILLMENT_PROGRESS = {
    "FULFILLED": "SHIPPED",           # every item has been fulfilled
    "PARTIALLY_FULFILLED": None,      # some items fulfilled, not all, so not SHIPPED yet
    "UNFULFILLED": None,              # no items fulfilled yet
    "FULFILLMENT_NOT_REQUIRED": None, # nothing to ship (e.g. a digital product), payment decides
    "IN_PROGRESS": None,              # sent to the fulfillment service or marked in progress, not done
    "ON_HOLD": None,                  # the unfulfilled items are on hold
    "SCHEDULED": None,                # the unfulfilled items are scheduled to ship later
    "REQUEST_DECLINED": None,         # the fulfillment service turned down some items
    # Older values Shopify has replaced, still accepted in case old orders carry them:
    "OPEN": None,                     # replaced by UNFULFILLED
    "PENDING_FULFILLMENT": None,      # replaced by IN_PROGRESS
    "RESTOCKED": None,                # all items put back in stock; replaced by UNFULFILLED
}

# The values we know are exactly the keys of the tables above. Anything else
# (a value Shopify adds later, a typo, a missing field) raises an error,
# so a new value can't be silently filed as UNPAID. To support a new value,
# add one line to the right table.
KNOWN_FINANCIAL = set(TERMINAL_BY_FINANCIAL) | set(PAYMENT_PROGRESS)
KNOWN_FULFILLMENT = set(FULFILLMENT_PROGRESS)

# Our forward statuses from earliest to latest. "Further" means later in this list.
FORWARD_ORDER = ["UNPAID", "PAID", "SHIPPED", "DELIVERED"]


def map_status(financial: str | None, fulfillment: str | None) -> str:
    """Turn Shopify's two status fields into one of our statuses.

    It asks two simple questions:

      1. Is the order over, i.e. refunded or cancelled?
         If so, return that and stop. This check comes first because a
         finished order stays finished: a refunded order may well have been
         shipped earlier, and we still want it to read REFUNDED, not SHIPPED.

      2. If not, how far did the payment get (UNPAID or PAID), and how far
         did the shipping get (SHIPPED or not yet)? Return whichever got
         further. For example, an order shipped before it was paid
         (cash on delivery) reads SHIPPED.

    Raises ValueError for any value it doesn't know, including None.
    Shopify's order data doesn't say when goods arrive, so DELIVERED never comes from here.
    """
    # Step 0: refuse anything we don't recognise, rather than guess
    if financial not in KNOWN_FINANCIAL:
        raise ValueError(f"unknown Shopify displayFinancialStatus: {financial!r}")
    if fulfillment not in KNOWN_FULFILLMENT:
        raise ValueError(f"unknown Shopify displayFulfillmentStatus: {fulfillment!r}")

    # Step 1: is the order over? -> REFUNDED or CANCELLED, whatever the shipping says
    if financial in TERMINAL_BY_FINANCIAL:
        return TERMINAL_BY_FINANCIAL[financial]

    # Step 2: how far did payment and shipping each get?
    payment = PAYMENT_PROGRESS[financial]          # "UNPAID" or "PAID"
    shipping = FULFILLMENT_PROGRESS[fulfillment]   # "SHIPPED" or None

    # Nothing has shipped yet -> the payment decides: UNPAID or PAID
    if shipping is None:
        return payment

    # Something has shipped -> take the further of the two, which is SHIPPED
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
