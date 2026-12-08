# Shopify Status Mapping

How `map_status()` in [`connectors/shopify_mapping.py`](../connectors/shopify_mapping.py) turns a Shopify order's status fields into one canonical status.

Shopify gives every order two separate status fields:

- `displayFinancialStatus`: where the money is (paid, refunded, ...)
- `displayFulfillmentStatus`: where the goods are (shipped or not)

plus `cancelledAt`, which is set once the order has been cancelled (`map_status(..., cancelled=True)`).

The unified model needs one status: `UNPAID`, `PAID`, `SHIPPED`, `DELIVERED`, `CANCELLED` or `REFUNDED`.

## Flowchart

```mermaid
flowchart TD
    A["Shopify order<br/>displayFinancialStatus + displayFulfillmentStatus"] --> B{"Step 0<br/>Are both values known?"}
    B -- "No (new value, typo, missing)" --> ERR["Raise ValueError<br/>the sync run fails, the watermark stays put"]
    B -- Yes --> C{"Tier 1<br/>Does the payment status say the order is over?<br/>financial is REFUNDED or EXPIRED"}
    C -- "REFUNDED" --> REF["REFUNDED"]
    C -- "EXPIRED" --> CAN["CANCELLED"]
    C -- No --> C2{"Tier 2<br/>Was the order cancelled?<br/>cancelledAt is set"}
    C2 -- Yes --> CAN
    C2 -- No --> D["Tier 3: the order is not over<br/>payment = PAYMENT_PROGRESS[financial]: UNPAID or PAID<br/>shipping = FULFILLMENT_PROGRESS[fulfillment]: SHIPPED or None"]
    D --> E{"Has anything shipped?<br/>shipping is None?"}
    E -- "None: not shipped yet" --> PAY["Return payment<br/>UNPAID or PAID"]
    E -- "SHIPPED" --> FAR["Return the further of payment and shipping<br/>by FORWARD_ORDER: UNPAID → PAID → SHIPPED → DELIVERED<br/>which is SHIPPED"]
```

Tiers 1 and 2 come first because a finished order stays finished: a refunded order may well have been shipped earlier, and it should still read `REFUNDED`, not `SHIPPED`.

Tier 2 covers an order that was cancelled while its payment status still says it was paid, for example before the refund has gone through. The payment status (Tier 1) is checked first, so a cancelled and fully refunded order reads `REFUNDED`.

`VOIDED` is not in Tier 1. Shopify describes it as the payment's status, not the order's: an order can stay open after its payment is voided, for example when the buyer then pays by bank transfer. So a voided order reads `UNPAID` (or `SHIPPED` once it ships), and reads `CANCELLED` only when the order itself is cancelled (`cancelledAt`, Tier 2).

Shopify's order data doesn't say when goods arrive, so `DELIVERED` never comes from Shopify.

## Examples

| `displayFinancialStatus` | `displayFulfillmentStatus` | Result | Why |
|---|---|---|---|
| `PAID` | `UNFULFILLED` | `PAID` | Tier 3: nothing shipped, so payment decides |
| `PAID` | `FULFILLED` | `SHIPPED` | Tier 3: shipping got further than payment |
| `PENDING` | `FULFILLED` | `SHIPPED` | Shipped before it was paid (e.g. cash on delivery) |
| `REFUNDED` | `FULFILLED` | `REFUNDED` | Tier 1: the order is over, shipping doesn't matter |
| `PAID` | `FULFILLMENT_NOT_REQUIRED` | `PAID` | Nothing to ship (e.g. a digital product), payment decides |
| `PAID` | `SOMETHING_NEW` | `ValueError` | Step 0: unknown value |

Cancelled orders (`cancelledAt` is set):

| `displayFinancialStatus` | `displayFulfillmentStatus` | Result | Why |
|---|---|---|---|
| `PAID` | `UNFULFILLED` | `CANCELLED` | Tier 2: cancelled, refund not done yet |
| `PAID` | `FULFILLED` | `CANCELLED` | Tier 2: cancelled after it shipped |
| `REFUNDED` | `UNFULFILLED` | `REFUNDED` | Tier 1: the payment status is checked first |

## Lookup Tables

**Tier 1: `TERMINAL_BY_FINANCIAL`**: the order is over.

| `displayFinancialStatus` | Result | Meaning |
|---|---|---|
| `REFUNDED` | `REFUNDED` | All the money went back to the buyer |
| `EXPIRED` | `CANCELLED` | A held card payment wasn't taken before the deadline |

**Tier 3: `PAYMENT_PROGRESS`**: how far the payment got.

| `displayFinancialStatus` | Result | Meaning |
|---|---|---|
| `PENDING` | `UNPAID` | Payment still processing, or a manual method like bank transfer |
| `AUTHORIZED` | `UNPAID` | Card checked and held, but the money hasn't been taken yet |
| `VOIDED` | `UNPAID` | The held card payment was released; the order may still be paid another way |
| `PARTIALLY_PAID` | `UNPAID` | Less than the full amount was taken |
| `PAID` | `PAID` | The money was taken, or the order was marked as paid |
| `PARTIALLY_REFUNDED` | `PAID` | Some money went back, but the order still stands |

**Tier 3: `FULFILLMENT_PROGRESS`**: how far the shipping got. Only a complete shipment counts.

| `displayFulfillmentStatus` | Result | Meaning |
|---|---|---|
| `FULFILLED` | `SHIPPED` | Every item has been fulfilled |
| `PARTIALLY_FULFILLED` | not shipped | Some items fulfilled, not all |
| `UNFULFILLED` | not shipped | No items fulfilled yet |
| `FULFILLMENT_NOT_REQUIRED` | not shipped | Nothing to ship, e.g. a digital product |
| `IN_PROGRESS` | not shipped | Sent to the fulfillment service or marked in progress |
| `ON_HOLD` | not shipped | The unfulfilled items are on hold |
| `SCHEDULED` | not shipped | The unfulfilled items are scheduled to ship later |
| `REQUEST_DECLINED` | not shipped | The fulfillment service turned down some items |
| `OPEN` | not shipped | Older value, replaced by `UNFULFILLED` |
| `PENDING_FULFILLMENT` | not shipped | Older value, replaced by `IN_PROGRESS` |
| `RESTOCKED` | not shipped | Older value, replaced by `UNFULFILLED` |

"Not shipped" is `None` in the code: shipping adds nothing, so the payment decides.

## Adding a New Shopify Value

Any value not in these tables raises `ValueError`, so a new Shopify value can't be silently filed as `UNPAID`. To support one, add a line to the right table in `connectors/shopify_mapping.py`, then update this page.
