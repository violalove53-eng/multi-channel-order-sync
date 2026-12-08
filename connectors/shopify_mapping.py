"""Schema mapping: Shopify GraphQL order node -> CanonicalOrder.

Where each column comes from:
  status        displayFinancialStatus + displayFulfillmentStatus + cancelledAt (map_status)
  paid_at       processedAt, once the payment status says the money was taken (see paid_at_of)
  shipped_at    when the last successful fulfillment was created, once every item shipped
  cancelled_at  cancelledAt
  tracking      carrier, number and URL from each successful fulfillment

The orders query doesn't fetch the customer yet, so buyer_name stays None.
The full node is kept in raw_payload, so columns can be backfilled later.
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


# Tier 1 table: payment statuses that mean the order is over.
# If the payment status is one of these, nothing else matters.
TERMINAL_BY_FINANCIAL = {
    "REFUNDED": "REFUNDED",    # all the money went back to the buyer
    "EXPIRED": "CANCELLED",    # a held card payment wasn't taken before the deadline
}
# VOIDED is not in this table: Shopify says a voided payment can leave the order
# open (e.g. the buyer then pays another way), so only cancelledAt makes it CANCELLED.

# Tier 3 table A: how far the payment got, for orders that aren't over.
PAYMENT_PROGRESS = {
    "PENDING": "UNPAID",              # payment still processing, or a manual method like bank transfer
    "AUTHORIZED": "UNPAID",           # card checked and held, but the money hasn't been taken yet
    "VOIDED": "UNPAID",               # the held card payment was released; the order may still be paid another way
    "PARTIALLY_PAID": "UNPAID",       # less than the full amount was taken, so not paid yet
    "PAID": "PAID",                   # the money was taken, or the order was marked as paid
    "PARTIALLY_REFUNDED": "PAID",     # some money went back, but the order still stands
}

# Tier 3 table B: how far the shipping got.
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


def map_status(financial: str | None, fulfillment: str | None,
               *, cancelled: bool = False) -> str:
    """Turn Shopify's status fields into one of our statuses.

    Three tiers, checked in this order. The first one that answers wins.

      Tier 1: the payment status says the order is over.
          REFUNDED -> REFUNDED, EXPIRED -> CANCELLED, whatever the shipping says:
          a refunded order that shipped earlier still reads REFUNDED.
          VOIDED is not here; see Tier 3.

      Tier 2: the order was cancelled (`cancelled`: Shopify's cancelledAt is set).
          -> CANCELLED, even while the payment status still says PAID,
          e.g. before the refund goes through.

      Tier 3: the order isn't over.
          Take how far the payment got (UNPAID or PAID; VOIDED counts as UNPAID)
          and how far the shipping got (SHIPPED or not yet), and return
          whichever got further. An order shipped before it was paid
          (cash on delivery) reads SHIPPED.

    Before Tier 1, any value it doesn't know, including None, raises ValueError.
    Shopify's order data doesn't say when goods arrive, so DELIVERED never comes from here.
    """
    # Step 0: refuse anything we don't recognise, rather than guess
    if financial not in KNOWN_FINANCIAL:
        raise ValueError(f"unknown Shopify displayFinancialStatus: {financial!r}")
    if fulfillment not in KNOWN_FULFILLMENT:
        raise ValueError(f"unknown Shopify displayFulfillmentStatus: {fulfillment!r}")

    # Tier 1: the payment status says the order is over -> REFUNDED or CANCELLED
    if financial in TERMINAL_BY_FINANCIAL:
        return TERMINAL_BY_FINANCIAL[financial]

    # Tier 2: the order was cancelled (cancelledAt set) -> CANCELLED, even if paid
    if cancelled:
        return "CANCELLED"

    # Tier 3: not over -> how far did payment and shipping each get?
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


def _parse_optional_time(value: str | None) -> datetime | None:
    return _parse_time(value) if value else None


# Payment statuses that mean the money was taken at some point.
# REFUNDED counts: the money was taken first, then given back.
MONEY_TAKEN = {"PAID", "PARTIALLY_REFUNDED", "REFUNDED"}


def paid_at_of(node: dict) -> datetime | None:
    """processedAt, if the payment status says the money was taken; otherwise None.

    Shopify's order has no "paid at" field. processedAt is when the order was
    placed, which is when the card is charged for a normal checkout. For an
    order paid later (bank transfer, or a card authorized and captured later),
    this is earlier than the real payment time.
    """
    if node.get("displayFinancialStatus") not in MONEY_TAKEN:
        return None
    return _parse_optional_time(node.get("processedAt"))


def _successful_fulfillments(node: dict) -> list[dict]:
    # CANCELLED / ERROR / FAILURE fulfillments never shipped anything
    return [f for f in node.get("fulfillments") or [] if f.get("status") == "SUCCESS"]


def shipped_at_of(node: dict) -> datetime | None:
    """When the order became fully shipped: the newest successful fulfillment.

    Only set once every item has shipped (displayFulfillmentStatus FULFILLED),
    matching the SHIPPED status. A partly shipped order has shipped_at None,
    but its tracking numbers are still kept (see tracking_of).
    """
    if node.get("displayFulfillmentStatus") != "FULFILLED":
        return None
    times = [_parse_time(f["createdAt"]) for f in _successful_fulfillments(node)]
    return max(times) if times else None


def tracking_of(node: dict) -> list[dict]:
    """One entry per tracking number on a successful fulfillment, oldest shipment first.

    Each entry: carrier, number, url (any may be None, Shopify leaves them
    optional) and shipped_at, when that fulfillment was created (ISO 8601, UTC).
    """
    entries = []
    for f in sorted(_successful_fulfillments(node), key=lambda f: f["createdAt"]):
        for info in f.get("trackingInfo") or []:
            entries.append({
                "carrier": info.get("company"),
                "number": info.get("number"),
                "url": info.get("url"),
                "shipped_at": f["createdAt"],
            })
    return entries


def map_shopify_order(raw: RawOrder) -> CanonicalOrder:
    node = raw.payload
    money = node["totalPriceSet"]["shopMoney"]
    cancelled_at = _parse_optional_time(node.get("cancelledAt"))
    return CanonicalOrder(
        source=raw.source,
        source_order_id=raw.source_order_id,
        status=map_status(node.get("displayFinancialStatus"),
                          node.get("displayFulfillmentStatus"),
                          cancelled=cancelled_at is not None),
        total_amount=to_cents(money["amount"]),
        currency=money["currencyCode"],
        created_at=_parse_time(node["createdAt"]),
        raw_payload=node,
        paid_at=paid_at_of(node),
        shipped_at=shipped_at_of(node),
        cancelled_at=cancelled_at,
        tracking=tracking_of(node),
    )
