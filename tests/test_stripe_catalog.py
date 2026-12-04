"""The Stripe table and the published price list must be one ladder.

A payment provider is the sole authority on what a card is charged, so a stale
provider table is the one defect that survives every screen test: the page reads
the provider, the card reads the provider, and both are wrong together. That is
how a reader was shown $5 and asked for $3 on 2026-11-13.

So the numbers live in one place (host/plans.LIST_PRICE_CENTS) and this file
checks the provider against it, both cycles, with a positive control that proves
the check can fail.
"""

import json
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


class _Transport:
    """A fake Stripe transport with both the POST and the GET side."""

    def __init__(self, session, subscription=None):
        self.session = session
        self.subscription = subscription or {}
        self.gets = []
        self.posts = []

    def __call__(self, url, data=None, auth=None, timeout=None):
        self.posts.append((url, dict(data or {})))
        return ps._Response(200, '{"id": "cs_1", "url": "https://pay/x"}')

    def get(self, url, params=None, auth=None, timeout=None):
        self.gets.append(url)
        if "/v1/subscriptions/" in url:
            return ps._Response(200, json.dumps(self.subscription))
        return ps._Response(200, json.dumps(self.session))


def _paid_session(**sub):
    base = {"id": "cs_test_1", "status": "complete", "payment_status": "paid",
            "metadata": {"plan": "platform", "user": "local:u1", "quantity": "1"},
            "customer": "cus_1"}
    base.update(sub)
    return base


class TestThePaidPeriod(unittest.TestCase):
    """The paid period has to be stored, or access never lapses.

    Stripe moved current_period_end onto subscription items; a session read the
    old way stored 0 and billing.active() treats 0 as never lapsed.
    """

    def test_period_comes_from_the_item_when_the_subscription_is_expanded(self):
        sub = {"id": "sub_1", "status": "active",
               "items": {"data": [{"current_period_end": 1827941245}]}}
        t = _Transport(_paid_session(subscription=sub))
        p = ps.StripeProvider("sk_test_x", post=t, plans=ps.default_plans())
        out = p.confirm("cs_test_1")
        self.assertTrue(out.ok, out.detail)
        self.assertEqual(out.current_period_end, 1827941245)
        self.assertEqual(out.subscription_id, "sub_1")

    def test_period_is_fetched_when_the_session_names_only_the_id(self):
        sub = {"id": "sub_9", "status": "active",
               "items": {"data": [{"current_period_end": 1800000000}]}}
        t = _Transport(_paid_session(subscription="sub_9"), subscription=sub)
        p = ps.StripeProvider("sk_test_x", post=t, plans=ps.default_plans())
        out = p.confirm("cs_test_1")
        self.assertTrue(out.ok, out.detail)
        self.assertEqual(out.current_period_end, 1800000000)
        self.assertTrue(any("/v1/subscriptions/sub_9" in u for u in t.gets))

    def test_a_lifecycle_event_reads_the_item_too(self):
        p = ps.StripeProvider("sk_test_x", plans=ps.default_plans())
        st = p.subscription_state({"type": "customer.subscription.updated", "data": {
            "object": {"id": "sub_2", "status": "active",
                       "items": {"data": [{"current_period_end": 1790000000}]}}}})
        self.assertEqual(st["current_period_end"], 1790000000)


if __name__ == "__main__":
    unittest.main()
