"""Tests for the Shopify -> canonical order mapping. Pure functions, no I/O.

Run from the project root:
    python3 -m unittest -v
"""

import re
import unittest
from datetime import datetime, timezone
from pathlib import Path

from connectors.shopify_mapping import (
    FULFILLMENT_PROGRESS, PAYMENT_PROGRESS, TERMINAL_BY_FINANCIAL, KNOWN_FINANCIAL, KNOWN_FULFILLMENT, map_shopify_order, map_status, to_cents,
)
from core.models import RawOrder


def node(**overrides):
    base = {
        "id": "gid://shopify/Order/1001",
        "name": "#1001",
        "createdAt": "2026-11-20T14:03:22Z",
        "updatedAt": "2026-11-21T09:00:00Z",
        "displayFinancialStatus": "PAID",
        "displayFulfillmentStatus": "UNFULFILLED",
        "totalPriceSet": {"shopMoney": {"amount": "24.98", "currencyCode": "USD"}},
    }
    base.update(overrides)
    return base


def raw(n):
    return RawOrder("shopify", n["id"],
                    datetime.fromisoformat(n["updatedAt"].replace("Z", "+00:00")), n)


class MapStatusTests(unittest.TestCase):

    def test_unpaid_and_unfulfilled(self):
        self.assertEqual(map_status("PENDING", "UNFULFILLED"), "UNPAID")

    def test_authorized_is_not_paid_yet(self):
        self.assertEqual(map_status("AUTHORIZED", "UNFULFILLED"), "UNPAID")

    def test_paid(self):
        self.assertEqual(map_status("PAID", "UNFULFILLED"), "PAID")

    def test_partially_refunded_still_counts_as_paid(self):
        self.assertEqual(map_status("PARTIALLY_REFUNDED", "UNFULFILLED"), "PAID")

    def test_partially_fulfilled_is_not_shipped(self):
        self.assertEqual(map_status("PAID", "PARTIALLY_FULFILLED"), "PAID")

    def test_fulfilled_is_shipped(self):
        self.assertEqual(map_status("PAID", "FULFILLED"), "SHIPPED")

    def test_refunded_wins_over_fulfilled(self):
        self.assertEqual(map_status("REFUNDED", "FULFILLED"), "REFUNDED")

    def test_expired_is_cancelled(self):
        self.assertEqual(map_status("EXPIRED", "UNFULFILLED"), "CANCELLED")

    def test_voided_alone_is_not_cancelled(self):
        # Shopify: a voided payment can leave the order open
        self.assertEqual(map_status("VOIDED", "UNFULFILLED"), "UNPAID")
        self.assertEqual(map_status("VOIDED", "FULFILLED"), "SHIPPED")

    def test_partially_paid_is_unpaid(self):
        self.assertEqual(map_status("PARTIALLY_PAID", "UNFULFILLED"), "UNPAID")

    def test_every_known_pair_maps_to_a_canonical_status(self):
        canonical = {"UNPAID", "PAID", "SHIPPED", "DELIVERED", "CANCELLED", "REFUNDED"}
        for financial in KNOWN_FINANCIAL:
            for fulfillment in KNOWN_FULFILLMENT:
                with self.subTest(financial=financial, fulfillment=fulfillment):
                    self.assertIn(map_status(financial, fulfillment), canonical)

    def test_two_step_version_gives_the_same_result_as_the_old_if_chain(self):
        # The if-chain map_status used before the two-step rewrite, kept here as the reference.
        def old_map_status(financial, fulfillment):
            if financial == "REFUNDED":
                return "REFUNDED"
            if financial in {"VOIDED", "EXPIRED"}:
                return "CANCELLED"
            if fulfillment == "FULFILLED":
                return "SHIPPED"
            if financial in {"PAID", "PARTIALLY_REFUNDED"}:
                return "PAID"
            return "UNPAID"

        self.assertEqual(len(KNOWN_FINANCIAL), 8)
        self.assertEqual(len(KNOWN_FULFILLMENT), 11)
        for financial in KNOWN_FINANCIAL:
            if financial == "VOIDED":
                continue  # changed on purpose after the rewrite: VOIDED alone no longer means CANCELLED
            for fulfillment in KNOWN_FULFILLMENT - {"FULFILLMENT_NOT_REQUIRED"}:  # added after the rewrite
                with self.subTest(financial=financial, fulfillment=fulfillment):
                    self.assertEqual(map_status(financial, fulfillment),
                                     old_map_status(financial, fulfillment))

    def test_nothing_to_ship_lets_payment_decide(self):
        self.assertEqual(map_status("PAID", "FULFILLMENT_NOT_REQUIRED"), "PAID")
        self.assertEqual(map_status("PENDING", "FULFILLMENT_NOT_REQUIRED"), "UNPAID")
        self.assertEqual(map_status("REFUNDED", "FULFILLMENT_NOT_REQUIRED"), "REFUNDED")

    def test_unpaid_but_fulfilled_is_shipped(self):
        # Shipping got further than payment, so the further one wins
        self.assertEqual(map_status("PENDING", "FULFILLED"), "SHIPPED")

    def test_unknown_financial_status_raises(self):
        with self.assertRaisesRegex(ValueError, "displayFinancialStatus.*'SOMETHING_NEW'"):
            map_status("SOMETHING_NEW", "UNFULFILLED")

    def test_unknown_fulfillment_status_raises(self):
        with self.assertRaisesRegex(ValueError, "displayFulfillmentStatus.*'SOMETHING_NEW'"):
            map_status("PAID", "SOMETHING_NEW")

    def test_missing_status_raises(self):
        with self.assertRaises(ValueError):
            map_status(None, "UNFULFILLED")
        with self.assertRaises(ValueError):
            map_status("PAID", None)

    def test_status_is_case_sensitive(self):
        with self.assertRaises(ValueError):
            map_status("paid", "UNFULFILLED")


class ToCentsTests(unittest.TestCase):

    def test_two_decimals(self):
        self.assertEqual(to_cents("24.98"), 2498)

    def test_whole_number(self):
        self.assertEqual(to_cents("5"), 500)
        self.assertEqual(to_cents("5.0"), 500)

    def test_no_float_drift(self):
        # float("0.29") * 100 == 28.999999999999996
        self.assertEqual(to_cents("0.29"), 29)

    def test_rejects_fractions_of_a_cent(self):
        with self.assertRaises(ValueError):
            to_cents("1.005")


class MapShopifyOrderTests(unittest.TestCase):

    def test_maps_every_column(self):
        n = node()
        order = map_shopify_order(raw(n))
        self.assertEqual(order.source, "shopify")
        self.assertEqual(order.source_order_id, "gid://shopify/Order/1001")
        self.assertEqual(order.status, "PAID")
        self.assertEqual(order.total_amount, 2498)
        self.assertEqual(order.currency, "USD")
        self.assertEqual(order.created_at, datetime(2026, 11, 20, 14, 3, 22, tzinfo=timezone.utc))
        self.assertIs(order.raw_payload, n)
        # Not fetched by the current query
        self.assertIsNone(order.buyer_name)
        self.assertIsNone(order.price_tier)
        # Not in this node: not cancelled, nothing shipped, no processedAt
        self.assertIsNone(order.paid_at)
        self.assertIsNone(order.shipped_at)
        self.assertIsNone(order.cancelled_at)
        self.assertEqual(order.tracking, [])

    def test_unknown_status_in_order_raises(self):
        with self.assertRaises(ValueError):
            map_shopify_order(raw(node(displayFinancialStatus="SOMETHING_NEW")))

    def test_currency_comes_from_shop_money(self):
        n = node(totalPriceSet={"shopMoney": {"amount": "10.00", "currencyCode": "CAD"}})
        self.assertEqual(map_shopify_order(raw(n)).currency, "CAD")


def fulfillment(created_at, status="SUCCESS", *tracking):
    return {"status": status, "createdAt": created_at,
            "trackingInfo": [{"company": c, "number": n, "url": u} for c, n, u in tracking]}


class NewFieldsTests(unittest.TestCase):
    """SEC-004: cancelledAt, processedAt and fulfillments reach the canonical order."""

    def test_cancelled_order_reads_cancelled_even_while_still_paid(self):
        order = map_shopify_order(raw(node(cancelledAt="2026-11-21T08:00:00Z")))
        self.assertEqual(order.status, "CANCELLED")
        self.assertEqual(order.cancelled_at, datetime(2026, 11, 21, 8, 0, tzinfo=timezone.utc))

    def test_refunded_wins_over_cancelled(self):
        self.assertEqual(map_status("REFUNDED", "UNFULFILLED", cancelled=True), "REFUNDED")

    def test_cancelled_after_shipping_is_cancelled(self):
        self.assertEqual(map_status("PAID", "FULFILLED", cancelled=True), "CANCELLED")

    def test_voided_follows_cancelled_at(self):
        self.assertEqual(map_status("VOIDED", "UNFULFILLED", cancelled=False), "UNPAID")
        self.assertEqual(map_status("VOIDED", "UNFULFILLED", cancelled=True), "CANCELLED")

    def test_unknown_status_still_raises_when_cancelled(self):
        with self.assertRaises(ValueError):
            map_status("SOMETHING_NEW", "UNFULFILLED", cancelled=True)

    def test_paid_at_is_processed_at_once_money_was_taken(self):
        when = datetime(2026, 11, 20, 14, 5, tzinfo=timezone.utc)
        for financial in ("PAID", "PARTIALLY_REFUNDED", "REFUNDED"):
            with self.subTest(financial=financial):
                order = map_shopify_order(raw(node(displayFinancialStatus=financial,
                                                   processedAt="2026-11-20T14:05:00Z")))
                self.assertEqual(order.paid_at, when)

    def test_no_paid_at_before_the_money_is_taken(self):
        for financial in ("PENDING", "AUTHORIZED", "PARTIALLY_PAID", "VOIDED", "EXPIRED"):
            with self.subTest(financial=financial):
                order = map_shopify_order(raw(node(displayFinancialStatus=financial,
                                                   processedAt="2026-11-20T14:05:00Z")))
                self.assertIsNone(order.paid_at)

    def test_shipped_at_is_the_last_successful_fulfillment(self):
        n = node(displayFulfillmentStatus="FULFILLED", fulfillments=[
            fulfillment("2026-11-22T10:00:00Z", "SUCCESS", ("USPS", "111", None)),
            fulfillment("2026-11-23T09:00:00Z", "CANCELLED", ("UPS", "999", None)),
            fulfillment("2026-11-22T18:30:00Z", "SUCCESS", ("UPS", "222", "https://ups.example/222")),
        ])
        order = map_shopify_order(raw(n))
        self.assertEqual(order.status, "SHIPPED")
        self.assertEqual(order.shipped_at, datetime(2026, 11, 22, 18, 30, tzinfo=timezone.utc))
        self.assertEqual(order.tracking, [
            {"carrier": "USPS", "number": "111", "url": None, "shipped_at": "2026-11-22T10:00:00Z"},
            {"carrier": "UPS", "number": "222", "url": "https://ups.example/222",
             "shipped_at": "2026-11-22T18:30:00Z"},
        ])

    def test_partly_shipped_keeps_tracking_but_no_shipped_at(self):
        n = node(displayFulfillmentStatus="PARTIALLY_FULFILLED", fulfillments=[
            fulfillment("2026-11-22T10:00:00Z", "SUCCESS", ("USPS", "111", None)),
        ])
        order = map_shopify_order(raw(n))
        self.assertEqual(order.status, "PAID")
        self.assertIsNone(order.shipped_at)
        self.assertEqual([t["number"] for t in order.tracking], ["111"])

    def test_one_shipment_with_two_tracking_numbers(self):
        n = node(displayFulfillmentStatus="FULFILLED", fulfillments=[
            fulfillment("2026-11-22T10:00:00Z", "SUCCESS", ("USPS", "111", None), ("USPS", "112", None)),
        ])
        self.assertEqual([t["number"] for t in map_shopify_order(raw(n)).tracking], ["111", "112"])


class StatusMappingDocTests(unittest.TestCase):
    """docs/status-mapping.md must say the same thing as the code."""

    DOC = (Path(__file__).resolve().parent.parent / "docs" / "status-mapping.md").read_text()

    def table_after(self, heading):
        """Rows of the first markdown table after `heading`, as {first column: second column}."""
        section = self.DOC[self.DOC.index(heading):]
        rows = {}
        for line in section.splitlines()[1:]:
            if line.startswith("|"):
                cells = [c.strip() for c in line.strip("|").split("|")]
                if cells[0].startswith("`") and cells[0] != "`displayFinancialStatus`" \
                        and cells[0] != "`displayFulfillmentStatus`":
                    rows[cells[0].strip("`")] = cells[1].strip("`")
            elif rows:
                break
        return rows

    def test_lookup_tables_match_the_code(self):
        self.assertEqual(self.table_after("**Tier 1: `TERMINAL_BY_FINANCIAL`**"), TERMINAL_BY_FINANCIAL)
        self.assertEqual(self.table_after("**Tier 3: `PAYMENT_PROGRESS`**"), PAYMENT_PROGRESS)
        doc_fulfillment = self.table_after("**Tier 3: `FULFILLMENT_PROGRESS`**")
        self.assertEqual(
            {k: (None if v == "not shipped" else v) for k, v in doc_fulfillment.items()},
            FULFILLMENT_PROGRESS,
        )

    def test_examples_match_the_code(self):
        section = self.DOC[self.DOC.index("## Examples"):self.DOC.index("Cancelled orders (")]
        examples = re.findall(r"^\| `(\w+)` \| `(\w+)` \| `(\w+)` \|", section, re.MULTILINE)
        self.assertEqual(len(examples), 6)
        for financial, fulfillment, expected in examples:
            with self.subTest(financial=financial, fulfillment=fulfillment):
                if expected == "ValueError":
                    with self.assertRaises(ValueError):
                        map_status(financial, fulfillment)
                else:
                    self.assertEqual(map_status(financial, fulfillment), expected)

    def test_cancelled_examples_match_the_code(self):
        section = self.DOC[self.DOC.index("Cancelled orders ("):self.DOC.index("## Lookup Tables")]
        examples = re.findall(r"^\| `(\w+)` \| `(\w+)` \| `(\w+)` \|", section, re.MULTILINE)
        self.assertEqual(len(examples), 3)
        for financial, fulfillment, expected in examples:
            with self.subTest(financial=financial, fulfillment=fulfillment):
                self.assertEqual(map_status(financial, fulfillment, cancelled=True), expected)


if __name__ == "__main__":
    unittest.main()
