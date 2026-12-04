"""The Stripe table and the published price list must be one ladder.

A payment provider is the sole authority on what a card is charged, so a stale
provider table is the one defect that survives every screen test: the page reads
the provider, the card reads the provider, and both are wrong together. That is
how a reader was shown $5 and asked for $3 on 2026-11-13.

So the numbers live in one place (host/plans.LIST_PRICE_CENTS) and this file
checks the provider against it, both cycles, with a positive control that proves
the check can fail.
"""

import unittest

import payments_stripe as ps
from host import plans as host_plans


def mismatches(plans, table):
    """Pairs where a plan's amount disagrees with `table`, or is missing."""
    by = {(p.id, p.interval): p.amount_cents for p in plans}
    bad = []
    for tier, (month_cents, year_cents) in table.items():
        for cycle, want in (("month", month_cents), ("year", year_cents)):
            got = by.get((tier, cycle))
            if got != want:
                bad.append((tier, cycle, got, want))
    return bad


class TestStripeLadderMatchesThePriceList(unittest.TestCase):
    def test_both_cycles_of_every_rung_match(self):
        self.assertEqual(mismatches(ps.default_plans(), host_plans.LIST_PRICE_CENTS), [])

    def test_the_monthly_figure_comes_first(self):
        # host/plans.catalog() prints the first plan per tier id, so a year-first
        # ordering would print $36 as the monthly price.
        plans = ps.default_plans()
        for tier in host_plans.LIST_PRICE_CENTS:
            first = [p for p in plans if p.id == tier][0]
            self.assertEqual(first.interval, "month")

    def test_a_wrong_number_is_caught(self):
        # Positive control: the same check run against a doctored table fails.
        doctored = dict(host_plans.LIST_PRICE_CENTS)
        doctored[host_plans.quota.PLATFORM_PLAN] = (300, 3600)
        bad = mismatches(ps.default_plans(), doctored)
        self.assertTrue(bad)
        self.assertIn((host_plans.quota.PLATFORM_PLAN, "month"), [b[:2] for b in bad])

    def test_an_unknown_cycle_is_refused_not_substituted(self):
        p = ps.StripeProvider("sk_test_x", plans=ps.default_plans())
        self.assertIsNone(p._plan("platform", "week"))
        self.assertEqual(p._plan("platform", "year").amount_cents, 3600)
        self.assertEqual(p._plan("platform").interval, "month")

    def test_a_single_plan_sends_the_cycle_it_asked_for(self):
        class Post:
            def __init__(self):
                self.calls = []

            def __call__(self, url, data=None, auth=None, timeout=None):
                self.calls.append((url, dict(data or {})))
                return ps._Response(200, '{"id": "cs_1", "url": "https://pay/x"}')

        post = Post()
        p = ps.StripeProvider("sk_test_x", post=post, plans=ps.default_plans())
        out = p.checkout("platform", {"user": "u1", "interval": "year"})
        self.assertTrue(out.ok, out.detail)
        body = post.calls[-1][1]
        self.assertEqual(body["line_items[0][price_data][unit_amount]"], "3600")
        self.assertEqual(body["line_items[0][price_data][recurring][interval]"], "year")
        self.assertEqual(body["metadata[interval]"], "year")

        # No cycle means the monthly price, the figure the page prints.
        out = p.checkout("platform", {"user": "u1"})
        self.assertTrue(out.ok, out.detail)
        body = post.calls[-1][1]
        self.assertEqual(body["line_items[0][price_data][unit_amount]"], "500")

    def test_a_cart_item_sends_the_cycle_it_asked_for(self):
        class Post:
            def __init__(self):
                self.calls = []

            def __call__(self, url, data=None, auth=None, timeout=None):
                self.calls.append((url, dict(data or {})))
                return ps._Response(200, '{"id": "cs_1", "url": "https://pay/x"}')

        post = Post()
        p = ps.StripeProvider("sk_test_x", post=post, plans=ps.default_plans())
        out = p.checkout(None, {"user": "u1", "items": [
            {"plan": "studio", "quantity": 1, "interval": "year"}]})
        self.assertTrue(out.ok, out.detail)
        body = post.calls[-1][1]
        self.assertEqual(body["line_items[0][price_data][unit_amount]"], "24000")
        self.assertEqual(body["line_items[0][price_data][recurring][interval]"], "year")


if __name__ == "__main__":
    unittest.main()
