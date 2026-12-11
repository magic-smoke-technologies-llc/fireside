"""Paddle: signature, event mirror, access, and the portal mint.

The point of these tests is the seam, not the shape: a forged delivery must
write nothing, a replayed one must write nothing twice, an out-of-order one must
not overwrite a newer truth, and a first-ever subscription for a buyer we have
never seen must still find its account.
"""

import hashlib
import hmac
import json
import os
import tempfile
import time
import unittest

from host import billing, payments
from host.db import connect
from host import payments_paddle as paddle
from host.payments_paddle import Paddle, normalize_event, verify_signature

import datetime


# Timestamps are relative to now, so a fixture cannot expire. These tests
# used to pin 2026-12-07 as the paid-period end; on 2026-12-10 every
# 'still active' assertion turned false without any code changing.
def _iso(days):
    now = datetime.datetime.now(datetime.timezone.utc)
    return (now + datetime.timedelta(days=days)).strftime('%Y-%m-%dT%H:%M:%SZ')


def _epoch(iso):
    return int(datetime.datetime.strptime(iso, '%Y-%m-%dT%H:%M:%SZ')
               .replace(tzinfo=datetime.timezone.utc).timestamp())


END = _iso(30)
END_LATER = _iso(31)
SCHED = _iso(20)
SCHED_TS = _epoch(SCHED)

SECRET = "pdl_ntfset_test_3f9a"
# Read the ids out of the catalog rather than copying them here. The monthly
# ids changed on 2026-11-13 ($3/$8/$20 was what the card was charged while the
# page said $5/$10/$22) and a hardcoded copy turned ten unrelated tests red, so
# the tests name the rung and the catalog names the id. The amounts themselves
# are checked against Paddle by tools/check_catalog.py, which is the only place
# that can see a drift between these ids and what the page prints.
READER_MONTH = paddle.DEFAULT_PLAN_PRICES["platform"]["month"]
READER_YEAR = paddle.DEFAULT_PLAN_PRICES["platform"]["year"]
STUDIO_MONTH = paddle.DEFAULT_PLAN_PRICES["studio"]["month"]


def sign(body, ts=None, secret=SECRET):
    ts = int(time.time()) if ts is None else int(ts)
    raw = body if isinstance(body, bytes) else body.encode("utf-8")
    digest = hmac.new(secret.encode("utf-8"),
                      str(ts).encode("ascii") + b":" + raw,
                      hashlib.sha256).hexdigest()
    return "ts=%d;h1=%s" % (ts, digest)


def sub_event(event_type, status="active", price=READER_MONTH, sid="sub_1",
              uid="user_1", cid="ctm_1", ends=None,
              occurred=None, change=None, eid=None):
    ends = ends or END
    occurred = occurred or _iso(-3)
    data = {"id": sid, "customer_id": cid, "status": status,
            "items": [{"status": status, "price": {"id": price},
                       "product_id": "pro_1"}],
            "current_billing_period": {"ends_at": ends},
            "custom_data": {paddle.METADATA_KEY: uid} if uid else {}}
    if change:
        data["scheduled_change"] = change
    return {"event_id": eid or "ntf_%s_%s" % (event_type, status),
            "event_type": event_type, "occurred_at": occurred, "data": data}


class TestSignature(unittest.TestCase):
    body = json.dumps({"event_id": "ntf_1", "event_type": "customer.created",
                       "data": {"id": "ctm_1"}}, separators=(",", ":"))

    def test_genuine_delivery_verifies(self):
        self.assertIsNone(verify_signature(self.body, sign(self.body), SECRET))

    def test_tampered_body_fails(self):
        header = sign(self.body)
        tampered = self.body.replace("ctm_1", "ctm_2")
        self.assertIn("does not match", verify_signature(tampered, header, SECRET))

    def test_wrong_secret_fails(self):
        header = sign(self.body, secret="pdl_ntfset_other")
        self.assertIn("does not match", verify_signature(self.body, header, SECRET))

    def test_no_secret_configured_is_an_error_not_a_pass(self):
        self.assertIn("no webhook secret", verify_signature(self.body, sign(self.body), ""))

    def test_stale_timestamp_fails(self):
        old = int(time.time()) - 60
        why = verify_signature(self.body, sign(self.body, ts=old), SECRET)
        self.assertIn("outside", why)

    def test_window_can_be_widened_and_disabled(self):
        old = int(time.time()) - 120
        header = sign(self.body, ts=old)
        self.assertIsNone(verify_signature(self.body, header, SECRET, tolerance=300))
        self.assertIsNone(verify_signature(self.body, header, SECRET, tolerance=0))

    def test_rotation_accepts_any_matching_h1(self):
        ts = int(time.time())
        good = sign(self.body, ts=ts)
        h1 = good.split("h1=")[1]
        self.assertIsNone(verify_signature(self.body, "ts=%d;h1=deadbeef;h1=%s" % (ts, h1), SECRET))

    def test_missing_header_fails_with_a_reason(self):
        self.assertIn("no ts or h1", verify_signature(self.body, "", SECRET))

    def test_raw_bytes_are_what_is_signed(self):
        """A body re-serialized by a JSON parser no longer matches: the route
        must hand over the bytes it read, not a dict."""
        parsed = json.loads(self.body)
        reserialized = json.dumps(parsed, indent=1)
        header = sign(self.body)
        self.assertIsNotNone(verify_signature(reserialized, header, SECRET))


class TestNormalize(unittest.TestCase):
    def test_subscription_event_carries_tier_and_epoch(self):
        ev = normalize_event(sub_event("subscription.created"))
        self.assertEqual(ev["kind"], "subscription")
        sub = ev["subscription"]
        self.assertEqual(sub["plan"], "platform")
        self.assertEqual(sub["status"], "active")
        self.assertEqual(sub["current_period_end"], _epoch(END))
        self.assertEqual(sub["user_id"], "user_1")
        self.assertEqual(ev["customer"]["customer_id"], "ctm_1")

    def test_annual_price_maps_to_the_same_tier(self):
        ev = normalize_event(sub_event("subscription.created", price=READER_YEAR))
        self.assertEqual(ev["subscription"]["plan"], "platform")

    def test_unknown_price_never_guesses_a_tier(self):
        ev = normalize_event(sub_event("subscription.created", price="pri_unknown"))
        self.assertEqual(ev["subscription"]["plan"], "")

    def test_billing_item_wins_over_a_canceled_one(self):
        data = {"id": "sub_9", "customer_id": "ctm_1", "status": "active",
                "items": [{"status": "canceled", "price": {"id": "pri_old"}},
                          {"status": "active", "price": {"id": STUDIO_MONTH}}],
                "current_billing_period": {"ends_at": END}}
        ev = normalize_event({"event_type": "subscription.updated", "data": data})
        self.assertEqual(ev["subscription"]["price_id"], STUDIO_MONTH)
        self.assertEqual(ev["subscription"]["plan"], "studio")

    def test_scheduled_change_is_recorded_not_applied(self):
        ev = normalize_event(sub_event("subscription.updated",
                                       change={"action": "cancel",
                                               "effective_at": "2026-12-07T12:00:00Z"}))
        sub = ev["subscription"]
        self.assertEqual(sub["scheduled_change_action"], "cancel")
        self.assertEqual(sub["scheduled_change_at"], 1796644800)
        self.assertEqual(sub["status"], "active")

    def test_customer_event_kind(self):
        ev = normalize_event({"event_type": "customer.updated",
                              "data": {"id": "ctm_1", "email": "a@b.c",
                                       "custom_data": {"fireside_user": "user_9"}}})
        self.assertEqual(ev["kind"], "customer")
        self.assertEqual(ev["customer"]["email"], "a@b.c")
        self.assertEqual(ev["customer"]["user_id"], "user_9")

    def test_unhandled_type_is_ignored_not_guessed(self):
        ev = normalize_event({"event_type": "report.created", "data": {}})
        self.assertEqual(ev["kind"], "ignore")


class TestMirror(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.conn = connect(os.path.join(self.tmp, "t.db"))

    def tearDown(self):
        self.conn.close()

    def apply(self, event):
        return billing.apply_event(self.conn, normalize_event(event))

    def test_first_event_from_an_unknown_buyer_links_and_grants(self):
        """No row existed before this webhook. The custom_data id is what finds
        the account; the tier then appears where quota/allowance already read."""
        out = self.apply(sub_event("subscription.created"))
        self.assertTrue(out["applied"])
        self.assertEqual(out["user"], "user_1")
        row = billing.get(self.conn, "user_1")
        self.assertEqual(row["plan"], "platform")
        self.assertEqual(row["provider"], "paddle")
        self.assertEqual(row["subscription_id"], "sub_1")
        self.assertEqual(row["customer"], "ctm_1")
        self.assertTrue(billing.active(self.conn, "user_1"))
        self.assertEqual(billing.customer_for(self.conn, "user_1")["customer_id"], "ctm_1")

    def test_email_is_the_fallback_link(self):
        # Changed 2026-12-10: this used to seed a password account's email,
        # which is collected at sign-up and never verified (auth.py), so anyone
        # could register a buyer's address and be handed their subscription.
        # The fallback now links only a provider-verified identity; the
        # unverified case is test_an_unverified_email_links_nothing below.
        self.conn.execute("INSERT INTO identities (provider, subject, user_id, "
                          "email, email_verified, created_at) VALUES (?,?,?,?,?,?)",
                          ("google", "g-cat", "local:cat", "cat@example.com", 1,
                           "t"))
        self.conn.commit()
        # Paddle sends customer.created before subscription.created, so the
        # address is what links a buyer who signed up with a different provider
        # and carries no account id in custom_data.
        self.apply({"event_type": "customer.created",
                    "event_id": "ntf_cust",
                    "data": {"id": "ctm_2", "email": "cat@example.com"}})
        out = self.apply(sub_event("subscription.created", uid=None, sid="sub_2",
                                   cid="ctm_2"))
        self.assertEqual(out["user"], "local:cat")
        self.assertTrue(billing.active(self.conn, "local:cat"))

    def _customer(self, cid, email="", uid=None, eid=None):
        data = {"id": cid, "email": email}
        if uid:
            data["custom_data"] = {paddle.METADATA_KEY: uid}
        return self.apply({"event_type": "customer.updated",
                           "event_id": eid or "ntf_c_%s_%s" % (cid, uid),
                           "data": data})

    def test_an_unverified_email_links_nothing(self):
        """A password account's address is never verified: registering a
        buyer's email must not make their Paddle customer yours."""
        self.conn.execute("INSERT INTO local_accounts (username, user_id, digest, "
                          "salt, email, created_at) VALUES (?,?,?,?,?,?)",
                          ("mallory", "local:mallory", "x", "y",
                           "victim@example.com", "t"))
        self.conn.execute("INSERT INTO identities (provider, subject, user_id, "
                          "email, email_verified, created_at) VALUES (?,?,?,?,?,?)",
                          ("github", "gh-m", "gh:mallory", "victim@example.com", 0,
                           "t"))
        self.conn.commit()
        self._customer("ctm_v", email="victim@example.com")
        self.assertEqual(billing.customer_by_id(self.conn, "ctm_v")["user_id"], "")
        out = self.apply(sub_event("subscription.created", uid=None, sid="sub_v",
                                   cid="ctm_v"))
        self.assertNotIn(out.get("user"), ("local:mallory", "gh:mallory"))
        self.assertFalse(billing.active(self.conn, "local:mallory"))
        self.assertFalse(billing.active(self.conn, "gh:mallory"))

    def test_custom_data_cannot_repoint_a_linked_customer(self):
        """custom_data is written by the browser at checkout. Once a customer
        is linked, a later event naming another account must not move it."""
        self._customer("ctm_9", email="a@example.com", uid="user_owner")
        self._customer("ctm_9", email="a@example.com", uid="user_other")
        row = billing.customer_by_id(self.conn, "ctm_9")
        self.assertEqual(row["user_id"], "user_owner")
        self.assertIsNone(billing.customer_for(self.conn, "user_other"))

    def test_custom_data_still_links_a_new_customer(self):
        self._customer("ctm_new", uid="user_new")
        self.assertEqual(billing.customer_by_id(self.conn, "ctm_new")["user_id"],
                         "user_new")

    def test_replay_of_the_same_event_writes_nothing_twice(self):
        ev = sub_event("subscription.created")
        first = self.apply(ev)
        second = self.apply(ev)
        self.assertTrue(first["applied"])
        self.assertFalse(second["applied"])
        self.assertEqual(second["detail"], "already applied")
        n = self.conn.execute("SELECT COUNT(*) AS n FROM paddle_events").fetchone()["n"]
        self.assertEqual(n, 1)

    def test_out_of_order_delivery_does_not_rewind(self):
        self.apply(sub_event("subscription.updated", status="active",
                             occurred=_iso(-1), eid="ntf_new"))
        self.apply(sub_event("subscription.created", status="trialing",
                             occurred=_iso(-6), eid="ntf_old"))
        row = billing.get(self.conn, "user_1")
        self.assertEqual(row["status"], "active")
        self.assertTrue(billing.active(self.conn, "user_1"))

    def test_newer_trialing_wins_over_older_active(self):
        self.apply(sub_event("subscription.created", status="active",
                             occurred=_iso(-6), eid="ntf_a"))
        self.apply(sub_event("subscription.updated", status="trialing",
                             occurred=_iso(-1), eid="ntf_b"))
        self.assertEqual(billing.get(self.conn, "user_1")["status"], "trialing")
        self.assertTrue(billing.active(self.conn, "user_1"))

    def test_cancel_revokes_access(self):
        self.apply(sub_event("subscription.created"))
        self.apply(sub_event("subscription.canceled", status="canceled",
                             occurred=_iso(-1), eid="ntf_c"))
        self.assertFalse(billing.active(self.conn, "user_1"))

    def test_pending_cancel_keeps_access_until_it_lands(self):
        self.apply(sub_event("subscription.created"))
        self.apply(sub_event("subscription.updated", status="active",
                             change={"action": "cancel",
                                     "effective_at": SCHED},
                             occurred=_iso(-2), eid="ntf_d"))
        row = billing.get(self.conn, "user_1")
        self.assertEqual(row["status"], "active")
        self.assertTrue(billing.active(self.conn, "user_1"))
        mirrored = billing.subscription_rows(self.conn, "user_1")[0]
        self.assertEqual(mirrored["scheduled_change_action"], "cancel")
        # The account screen has to be able to say "stops on" rather than
        # "renews on", and status is active for both, so the date is the only
        # way to tell them apart.
        self.assertEqual(row["cancel_at"], SCHED_TS)

    def test_a_resumed_subscription_clears_the_scheduled_cancel(self):
        self.apply(sub_event("subscription.created"))
        self.apply(sub_event("subscription.updated", status="active",
                             change={"action": "cancel",
                                     "effective_at": SCHED},
                             occurred=_iso(-2), eid="ntf_r1"))
        self.assertTrue(billing.get(self.conn, "user_1")["cancel_at"])
        self.apply(sub_event("subscription.updated", status="active",
                             occurred=_iso(-1), eid="ntf_r2"))
        self.assertEqual(billing.get(self.conn, "user_1")["cancel_at"], 0)

    def test_past_due_does_not_grant(self):
        self.apply(sub_event("subscription.created"))
        self.apply(sub_event("subscription.past_due", status="past_due",
                             occurred=_iso(-1), eid="ntf_e"))
        self.assertFalse(billing.active(self.conn, "user_1"))

    def test_upgrade_projects_the_higher_tier(self):
        self.apply(sub_event("subscription.created", sid="sub_a", eid="ntf_1",
                             ends=END))
        self.apply(sub_event("subscription.created", sid="sub_b", eid="ntf_2",
                             price=STUDIO_MONTH, occurred=_iso(-2),
                             ends=END_LATER))
        row = billing.get(self.conn, "user_1")
        self.assertEqual(row["plan"], "studio")
        self.assertEqual(row["subscription_id"], "sub_b")

    def test_canceling_the_old_rung_does_not_remove_the_new_one(self):
        self.apply(sub_event("subscription.created", sid="sub_a", eid="ntf_1",
                             ends=END))
        self.apply(sub_event("subscription.created", sid="sub_b", eid="ntf_2",
                             price=STUDIO_MONTH, occurred=_iso(-2),
                             ends=END_LATER))
        self.apply(sub_event("subscription.canceled", sid="sub_a", status="canceled",
                             eid="ntf_3", occurred=_iso(-1)))
        row = billing.get(self.conn, "user_1")
        self.assertEqual(row["plan"], "studio")
        self.assertTrue(billing.active(self.conn, "user_1"))

    def test_unknown_price_changes_nothing(self):
        self.apply(sub_event("subscription.created", sid="sub_a", eid="ntf_1"))
        before = billing.get(self.conn, "user_1")
        self.apply(sub_event("subscription.created", sid="sub_x", eid="ntf_2",
                             price="pri_who_knows"))
        self.assertEqual(billing.get(self.conn, "user_1")["plan"], before["plan"])

    def test_admin_grant_outranks_a_sale(self):
        billing.upsert(self.conn, "user_1", "studio", "active", provider="admin")
        self.apply(sub_event("subscription.created"))
        self.assertEqual(billing.get(self.conn, "user_1")["plan"], "studio")

    def test_grants_access_matches_active(self):
        statuses = ("active", "trialing", "past_due", "paused", "canceled", "", None)
        for s in statuses:
            with self.subTest(status=s):
                self.assertEqual(billing.grants_access(s),
                                 str(s or "").strip().lower() in ("active", "trialing"))

    def test_expired_period_lapses_without_a_webhook(self):
        """A delivery that never arrives must not keep a paid tier running."""
        self.apply(sub_event("subscription.created", ends="2020-01-01T00:00:00Z"))
        self.assertFalse(billing.active(self.conn, "user_1"))


class TestProvider(unittest.TestCase):
    def test_half_configured_still_registers_so_failures_are_loud(self):
        os.environ["FIRESIDE_PADDLE_API_KEY"] = "pdl_sdbx_apikey_x"
        os.environ.pop("FIRESIDE_PADDLE_WEBHOOK_SECRET", None)
        try:
            p = paddle.from_env()
            self.assertIsNotNone(p)
            self.assertEqual(p.env, "sandbox")
            raw = b'{"event_type":"x"}'
            ev, err = p.verify_webhook(raw, "ts=1;h1=aa")
            self.assertIsNone(ev)
            self.assertIn("no webhook secret", err)
        finally:
            os.environ.pop("FIRESIDE_PADDLE_API_KEY", None)

    def test_nothing_configured_registers_nothing(self):
        for k in ("FIRESIDE_PADDLE_API_KEY", "FIRESIDE_PADDLE_WEBHOOK_SECRET"):
            os.environ.pop(k, None)
        self.assertIsNone(paddle.from_env())

    def test_checkout_points_at_the_overlay_page(self):
        co = Paddle("k", SECRET).checkout("platform", {"user": "u"})
        self.assertTrue(co.ok)
        self.assertEqual(co.url, "/pricing")

    def test_portal_without_a_key_says_so(self):
        res = Paddle("", SECRET).portal("ctm_1")
        self.assertFalse(res["ok"])
        self.assertIn("no Paddle API key", res["detail"])

    def test_portal_reads_the_overview_url(self):
        p = Paddle("key", SECRET)
        calls = []

        def fake(method, url, key, payload=None, timeout=15):
            calls.append((method, url, key, payload))
            return {"data": {"urls": {"general": {"overview": "https://portal/x"}}}}, ""

        orig = paddle._call
        paddle._call = fake
        try:
            res = p.portal("ctm_1", "/account")
        finally:
            paddle._call = orig
        self.assertTrue(res["ok"])
        self.assertEqual(res["url"], "https://portal/x")
        self.assertEqual(calls[0][0], "POST")
        self.assertIn("/customers/ctm_1/portal-sessions", calls[0][1])
        self.assertEqual(calls[0][2], "key")

    def test_cancel_asks_for_the_end_of_the_period(self):
        p = Paddle("key", SECRET)
        seen = {}

        def fake(method, url, key, payload=None, timeout=15):
            seen["url"] = url
            seen["payload"] = payload
            return {"data": {"scheduled_change": {"action": "cancel"}}}, ""

        orig = paddle._call
        paddle._call = fake
        try:
            res = p.cancel("sub_1")
        finally:
            paddle._call = orig
        self.assertTrue(res["ok"])
        self.assertEqual(seen["payload"]["effective_from"], "next_billing_period")
        self.assertTrue(seen["url"].endswith("/subscriptions/sub_1/cancel"))

    def test_cancel_reports_the_period_it_cancels_at(self):
        """The route answers the screen with these two fields. They were read
        off the provider result, which never carried them, so a working cancel
        answered cancel_at_period_end=false and current_period_end=0."""
        p = Paddle("key", SECRET)

        def fake(method, url, key, payload=None, timeout=15):
            return {"data": {"scheduled_change": {
                "action": "cancel",
                "effective_at": "2026-11-20T16:01:38.667Z"}}}, ""

        orig = paddle._call
        paddle._call = fake
        try:
            res = p.cancel("sub_1")
        finally:
            paddle._call = orig
        self.assertTrue(res["ok"])
        self.assertTrue(res["cancel_at_period_end"])
        self.assertEqual(res["current_period_end"], 1795190498)

    def test_cancel_needs_an_id(self):
        self.assertFalse(Paddle("key", SECRET).cancel("")["ok"])

    def test_change_plan_sends_the_full_item_list_and_proration(self):
        p = Paddle("key", SECRET)
        seen = {}

        def fake(method, url, key, payload=None, timeout=15):
            seen["method"], seen["url"], seen["payload"] = method, url, payload
            return {"data": {"id": "sub_1"}}, ""

        orig = paddle._call
        paddle._call = fake
        try:
            res = p.change_plan("sub_1", "listener", "month")
        finally:
            paddle._call = orig
        self.assertTrue(res["ok"], res)
        self.assertEqual(seen["method"], "PATCH")
        self.assertTrue(seen["url"].endswith("/subscriptions/sub_1"))
        items = seen["payload"]["items"]
        self.assertEqual(len(items), 1, "Paddle takes the complete list, not a patch")
        self.assertTrue(items[0]["price_id"].startswith("pri_"))
        self.assertEqual(items[0]["quantity"], 1)
        self.assertEqual(seen["payload"]["proration_billing_mode"],
                         "prorated_immediately")

    def test_change_plan_reads_the_cycle_off_the_subscription(self):
        # A yearly subscriber moving up must stay yearly. Nothing on our row
        # stores the cycle, so it comes from the price the provider has.
        p = Paddle("key", SECRET)
        calls = []

        def fake(method, url, key, payload=None, timeout=15):
            calls.append((method, payload))
            if method == "GET":
                return {"data": {"items": [
                    {"price": {"id": READER_YEAR}, "quantity": 1}]}}, ""
            return {"data": {"id": "sub_1"}}, ""

        orig = paddle._call
        paddle._call = fake
        try:
            res = p.change_plan("sub_1", "listener")
        finally:
            paddle._call = orig
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["cycle"], "year")
        patched = [c for c in calls if c[0] == "PATCH"][0][1]
        self.assertEqual(patched["items"][0]["price_id"], paddle.DEFAULT_PLAN_PRICES["listener"]["year"])

    def test_change_plan_refuses_a_plan_we_do_not_sell(self):
        res = Paddle("key", SECRET).change_plan("sub_1", "gold", "month")
        self.assertFalse(res["ok"])

    def test_resume_clears_the_scheduled_change(self):
        p = Paddle("key", SECRET)
        seen = {}

        def fake(method, url, key, payload=None, timeout=15):
            seen["method"], seen["url"], seen["payload"] = method, url, payload
            return {"data": {"scheduled_change": None}}, ""

        orig = paddle._call
        paddle._call = fake
        try:
            res = p.resume("sub_1")
        finally:
            paddle._call = orig
        self.assertTrue(res["ok"], res)
        self.assertEqual(seen["method"], "PATCH")
        self.assertTrue(seen["url"].endswith("/subscriptions/sub_1"))
        self.assertIn("scheduled_change", seen["payload"])
        self.assertIsNone(seen["payload"]["scheduled_change"])


class TestWebhookRoute(unittest.TestCase):
    """The route end to end: a forged body writes nothing, a genuine one grants."""

    def setUp(self):
        from host.app import App
        self.tmp = tempfile.mkdtemp()
        self.app = App(plugins_root=self.tmp, db_path=os.path.join(self.tmp, "t.db"))
        self.provider = Paddle("", SECRET, "sandbox")
        payments.REGISTRY.clear()
        payments.register(self.provider)

    def tearDown(self):
        payments.REGISTRY.clear()
        self.app.conn.close()

    def post(self, event, secret=SECRET):
        body = json.dumps(event, separators=(",", ":")).encode("utf-8")
        return self.app.payment_webhook(body, sign(body, secret=secret), "paddle")

    def test_forged_delivery_is_refused_and_writes_nothing(self):
        status, payload = self.post(sub_event("subscription.created"),
                                    secret="pdl_ntfset_wrong")
        self.assertEqual(status, 400)
        self.assertEqual(payload["error"], "bad webhook")
        self.assertIsNone(billing.get(self.app.conn, "user_1"))

    def test_genuine_delivery_grants_access(self):
        status, payload = self.post(sub_event("subscription.created"))
        self.assertEqual(status, 200)
        self.assertTrue(payload["applied"])
        self.assertTrue(billing.active(self.app.conn, "user_1"))

    def test_unknown_provider_is_404(self):
        status, _ = self.app.payment_webhook(b"{}", "ts=1;h1=x", "nope")
        self.assertEqual(status, 404)


class TestWebhookOverHTTP(unittest.TestCase):
    """The delivery as Paddle actually sends it: a POST with Paddle-Signature.

    The route-level tests above call the handler with a header string in hand.
    This one goes through the HTTP server, because the bug that would have cost
    the first sale lived there: the server read "Stripe-Signature" literally,
    so a genuine Paddle delivery arrived with no signature it recognised.
    """

    def setUp(self):
        import threading
        from http.server import ThreadingHTTPServer
        from host.app import App, make_handler
        self.tmp = tempfile.mkdtemp()
        self.app = App(plugins_root=self.tmp,
                       db_path=os.path.join(self.tmp, "t.db"))
        payments.REGISTRY.clear()
        payments.register(Paddle("", SECRET, "sandbox"))
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0),
                                         make_handler(self.app))
        self.port = self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        payments.REGISTRY.clear()
        self.app.conn.close()

    def post(self, body, header):
        import urllib.error
        import urllib.request
        req = urllib.request.Request(
            "http://127.0.0.1:%d/webhook/paddle" % self.port, data=body,
            headers={"Content-Type": "application/json",
                     "Paddle-Signature": header})
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read() or b"{}")

    def test_genuine_paddle_delivery_grants_access(self):
        body = json.dumps(sub_event("subscription.created"),
                          separators=(",", ":")).encode("utf-8")
        status, payload = self.post(body, sign(body))
        self.assertEqual(status, 200, payload)
        self.assertTrue(payload["applied"])
        self.assertTrue(billing.active(self.app.conn, "user_1"))

    def _get(self, path):
        import urllib.request
        with urllib.request.urlopen("http://127.0.0.1:%d%s" % (self.port, path),
                                    timeout=20) as r:
            return r.status, json.loads(r.read())

    def test_config_route_is_readable_signed_out_and_says_no_without_a_token(self):
        os.environ.pop("FIRESIDE_PADDLE_CLIENT_TOKEN", None)
        status, conf = self._get("/billing/config")
        self.assertEqual(status, 200)
        self.assertFalse(conf["ok"])
        self.assertTrue(conf["payments_configured"])
        self.assertNotIn("client_token", conf)

    def test_config_route_hands_the_page_its_prices(self):
        os.environ["FIRESIDE_PADDLE_CLIENT_TOKEN"] = "test_abc123"
        try:
            status, conf = self._get("/billing/config")
        finally:
            os.environ.pop("FIRESIDE_PADDLE_CLIENT_TOKEN", None)
        self.assertEqual(status, 200)
        self.assertTrue(conf["ok"])
        self.assertEqual(conf["prices"]["platform"]["month"], READER_MONTH)

    def test_a_paddle_body_signed_against_a_different_secret_is_refused(self):
        body = json.dumps(sub_event("subscription.created"),
                          separators=(",", ":")).encode("utf-8")
        status, payload = self.post(body, sign(body, secret="pdl_ntfset_wrong"))
        self.assertEqual(status, 400, payload)

    def test_body_and_signature_must_match_byte_for_byte(self):
        body = json.dumps(sub_event("subscription.created"),
                          separators=(",", ":")).encode("utf-8")
        header = sign(body)
        tampered = body.replace(b"sub_1", b"sub_2")
        status, _ = self.post(tampered, header)
        self.assertEqual(status, 400)
        self.assertIsNone(billing.get(self.app.conn, "user_1"))


class TestPublicConfig(unittest.TestCase):
    """What the browser is allowed to know, and what it never is."""

    def setUp(self):
        self.saved = {k: os.environ.get(k) for k in
                      ("FIRESIDE_PADDLE_CLIENT_TOKEN", "FIRESIDE_PADDLE_ENV",
                       "FIRESIDE_PADDLE_API_KEY")}
        for k in self.saved:
            os.environ.pop(k, None)

    def tearDown(self):
        for k, v in self.saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def test_no_token_is_not_ok_and_carries_no_token(self):
        conf = paddle.public_config()
        self.assertFalse(conf["ok"])
        self.assertNotIn("client_token", conf)
        self.assertIn("client token", conf["detail"])

    def test_token_is_exposed_with_its_prices(self):
        os.environ["FIRESIDE_PADDLE_CLIENT_TOKEN"] = "test_abc123"
        os.environ["FIRESIDE_PADDLE_API_KEY"] = "pdl_sdbx_apikey_secret"
        conf = paddle.public_config()
        self.assertTrue(conf["ok"])
        self.assertEqual(conf["client_token"], "test_abc123")
        self.assertEqual(conf["prices"]["platform"]["month"], READER_MONTH)
        self.assertEqual(conf["prices"]["platform"]["year"], READER_YEAR)
        # The API key can move money; it must never ride along.
        self.assertNotIn("pdl_sdbx_apikey_secret", json.dumps(conf))

    def test_token_decides_the_environment_when_unset(self):
        os.environ["FIRESIDE_PADDLE_CLIENT_TOKEN"] = "live_abc123"
        self.assertEqual(paddle.public_config()["env"], "production")
        os.environ["FIRESIDE_PADDLE_CLIENT_TOKEN"] = "test_abc123"
        self.assertEqual(paddle.public_config()["env"], "sandbox")

    def test_plan_table_cannot_drift_from_the_price_map(self):
        for tier, cycles in paddle.DEFAULT_PLAN_PRICES.items():
            for cycle, price in cycles.items():
                self.assertIn(price, paddle.DEFAULT_PRICES,
                              "%s/%s points at a price no tier claims" % (tier, cycle))
                self.assertEqual(paddle.DEFAULT_PRICES[price], tier)
                self.assertIn(cycle, ("month", "year"))

    def test_plan_prices_env_replaces_wholesale(self):
        os.environ["FIRESIDE_PADDLE_PLAN_PRICES"] = json.dumps(
            {"platform": {"month": "pri_live_m", "year": "pri_live_y"}})
        try:
            prices = paddle.known_plan_prices()
            self.assertEqual(prices, {"platform": {"month": "pri_live_m",
                                                   "year": "pri_live_y"}})
        finally:
            os.environ.pop("FIRESIDE_PADDLE_PLAN_PRICES", None)

    def test_unknown_cycle_is_not_a_price(self):
        self.assertNotIn("week", paddle.known_plan_prices()["platform"])


class TestPricingPageWiring(unittest.TestCase):
    """The served pricing page must actually hand off to Paddle's overlay.

    Found by loading the live page in a headless browser instead of reading the
    deploy receipt: /billing/config returned ok=true with a client token, and
    every button still said "Not for sale yet". Paddle.Initialize was given an
    "environment" option it does not accept, the call threw inside the promise
    callback, and the enable loop and the test-mode note after it never ran. A
    source check can only prove the page as shipped; the live proof is a
    headless load that sees the buttons enabled.

    The page is now ui/index.html: /pricing serves the app opened on its price
    view, so the wiring moved with the prices rather than staying on a second
    static page that had drifted from the app it sold.
    """

    def setUp(self):
        here = os.path.dirname(os.path.abspath(__file__))
        with open(os.path.join(here, "..", "ui", "index.html"), encoding="utf-8") as fh:
            self.page = fh.read()
        self.init = self.page.split("Paddle.Initialize", 1)[-1].split("})", 1)[0]

    def test_initialize_is_not_given_an_environment(self):
        self.assertNotIn("environment:", self.init,
                         "Paddle.js rejects this option and the page goes dead")

    def test_initialize_carries_the_client_token(self):
        self.assertIn("cfg.client_token", self.init)

    def test_a_failed_initialize_still_tells_the_visitor(self):
        # A dead button with no reason is the failure this page must not have.
        self.assertIn("try {", self.page)
        self.assertIn("did not start", self.page)

    def test_buttons_are_disabled_until_a_price_exists(self):
        # The page sells a cycle only when it has a price id for that cycle;
        # otherwise it says so instead of opening an overlay that cannot charge.
        self.assertIn("Not for sale yet", self.page)
        self.assertIn("paddlePriceId(cfg, t.id, c)", self.page)

    def test_the_yearly_cycle_is_reachable(self):
        # It lived only on the static page, so the app could not sell a year.
        # The cycle is now ONE control above the cards, read by every card; a
        # card asks for the cycle it was drawn with, and the page can still
        # start a yearly purchase through it.
        self.assertIn("#cycyear", self.page)
        self.assertIn("buyPlan(t.id, 'year')", self.page)
        self.assertIn("let CURRENT_PLAN", self.page)


STORAGE_PID = paddle.DEFAULT_STORAGE_PRICE["price_id"]
WALLET_5 = paddle.DEFAULT_WALLET_PRICES["5"]


def tx_event(price=WALLET_5, status="completed", uid="user_1",
             amount=500, eid=None):
    """A transaction.completed, the only receipt a wallet load will get."""
    return {"event_id": eid or "ntf_tx_%s" % price,
            "event_type": "transaction.completed",
            "occurred_at": "2026-11-13T12:00:00Z",
            "data": {"id": "txn_1", "status": status, "customer_id": "ctm_1",
                     "items": [{"price": {"id": price}, "quantity": 1}],
                     "details": {"totals": {"total": amount,
                                            "currency_code": "USD"}},
                     "custom_data": {paddle.METADATA_KEY: uid}}}


class TestSellableOffers(unittest.TestCase):
    """The other two things the page sells, which had no id at all.

    2026-11-13: /pricing advertised storage blocks and wallet loads, the
    storage button bounced back to the page it came from, and the wallet button
    called a Paddle method that has never existed. Found by reading the served
    page's buy handlers against the provider, not by watching a click.
    """

    def test_storage_id_is_a_price_we_recognise(self):
        self.assertEqual(paddle.plan_for(STORAGE_PID), "storage")

    def test_storage_survives_a_production_tier_override(self):
        # The live deploy replaces the tier table wholesale; the add-on must not
        # fall out of the webhook's map with it, or a storage subscription would
        # credit no room.
        os.environ["FIRESIDE_PADDLE_PRICES"] = json.dumps(
            {"pri_live_reader": "platform"})
        try:
            table = paddle.known_prices()
        finally:
            os.environ.pop("FIRESIDE_PADDLE_PRICES", None)
        self.assertEqual(table["pri_live_reader"], "platform")
        self.assertEqual(table[STORAGE_PID], "storage")
        self.assertNotIn(READER_MONTH, table)

    def test_wallet_amounts_round_trip(self):
        self.assertEqual(paddle.wallet_amount(WALLET_5), 500)
        self.assertEqual(paddle.wallet_amount(paddle.DEFAULT_WALLET_PRICES["50"]),
                         5000)
        self.assertEqual(paddle.wallet_amount(READER_MONTH), 0,
                         "a plan price must never load money into a wallet")
        self.assertEqual(paddle.wallet_amount(""), 0)

    def test_the_page_is_told_the_block_and_wallet_ids(self):
        os.environ["FIRESIDE_PADDLE_CLIENT_TOKEN"] = "test_abc123"
        try:
            conf = paddle.public_config()
        finally:
            os.environ.pop("FIRESIDE_PADDLE_CLIENT_TOKEN", None)
        self.assertEqual(conf["storage_price"]["price_id"], STORAGE_PID)
        self.assertEqual(conf["storage_price"]["amount_cents"], 200)
        self.assertEqual(sorted(conf["wallet"]), ["10", "25", "5", "50"])
        self.assertEqual(conf["wallet"]["5"], WALLET_5)
        self.assertNotIn("api_key", conf)

    def test_plans_reads_the_provider_and_puts_month_first(self):
        p = Paddle("k", "", "sandbox")
        seen = {}

        def fake(method, url, key, payload=None, timeout=None):
            seen["url"] = url
            rows = []
            for pid, cents, interval in (
                    (READER_MONTH, 500, "month"),
                    (READER_YEAR, 3600, "year"),
                    (STORAGE_PID, 200, "month"),
                    # an archived launch-ladder price must not be offered
                    ("pri_archived", 300, "month")):
                rows.append({"id": pid, "status": "active" if pid != "pri_archived"
                             else "archived",
                             "unit_price": {"amount": cents,
                                            "currency_code": "USD"},
                             "billing_cycle": {"interval": interval} if interval else {}})
            return {"data": rows}, ""

        orig = paddle._call
        paddle._call = fake
        try:
            got = p.plans()
        finally:
            paddle._call = orig
        self.assertEqual(seen["url"], "https://sandbox-api.paddle.com/prices?per_page=50")
        by_id = {}
        for plan in got:
            by_id.setdefault(plan.id, []).append(plan)
        self.assertEqual(by_id["platform"][0].amount_cents, 500)
        self.assertEqual(by_id["platform"][0].interval, "month")
        self.assertEqual(by_id["platform"][1].interval, "year")
        self.assertEqual(by_id["storage"][0].amount_cents, 200)
        self.assertNotIn("pri_archived", [pl.price for pl in got])

    def test_a_failed_read_returns_nothing_rather_than_a_guess(self):
        p = Paddle("k", "", "sandbox")

        def boom(*a, **kw):
            return None, "HTTP 500"

        orig = paddle._call
        paddle._call = boom
        try:
            self.assertEqual(p.plans(), [])
        finally:
            paddle._call = orig


class TestStorageSubscription(unittest.TestCase):
    """A storage block is a subscription in Paddle and an add-on here."""

    def setUp(self):
        from host.app import App
        self.tmp = tempfile.mkdtemp()
        self.app = App(plugins_root=self.tmp, db_path=os.path.join(self.tmp, "t.db"))

    def tearDown(self):
        self.app.conn.close()

    def test_a_block_lands_on_the_addon_not_the_tier(self):
        ev = sub_event("subscription.created", price=STORAGE_PID)
        ev["data"]["items"][0]["quantity"] = 3
        out = billing.apply_event(self.app.conn,
                                  normalize_event(ev))
        self.assertTrue(out["applied"])
        self.assertIn("addon", out)
        self.assertEqual(billing.blocks(self.app.conn, "user_1"), 3)
        # The tier must not become "storage": quota fails open on an unknown
        # name, so that would have handed a block buyer the platform allowance.
        self.assertIsNone(billing.get(self.app.conn, "user_1"))

    def test_a_block_does_not_disturb_the_tier_already_held(self):
        billing.apply_event(self.app.conn,
                            normalize_event(sub_event("subscription.created")))
        ev = sub_event("subscription.created", price=STORAGE_PID,
                       sid="sub_store")
        ev["event_id"] = "ntf_storage_only"
        billing.apply_event(self.app.conn, normalize_event(ev))
        row = billing.get(self.app.conn, "user_1")
        self.assertEqual(row["plan"], "platform")
        self.assertEqual(billing.blocks(self.app.conn, "user_1"), 1)


class _WalletCase(unittest.TestCase):
    """An app with the Paddle provider registered and a signed post."""

    def setUp(self):
        from host.app import App
        from host import accounting
        self.accounting = accounting
        self.tmp = tempfile.mkdtemp()
        self.app = App(plugins_root=self.tmp, db_path=os.path.join(self.tmp, "t.db"))
        self.provider = Paddle("", SECRET, "sandbox")
        payments.REGISTRY.clear()
        payments.register(self.provider)

    def tearDown(self):
        payments.REGISTRY.clear()
        self.app.conn.close()

    def post(self, event):
        body = json.dumps(event, separators=(",", ":")).encode("utf-8")
        return self.app.payment_webhook(body, sign(body), "paddle")


class TestWalletCredit(_WalletCase):
    """The wallet load's only receipt is the completed transaction."""

    def test_a_completed_load_credits_the_wallet_once(self):
        status, out = self.post(tx_event())
        self.assertEqual(status, 200, out)
        self.assertTrue(out["wallet"]["credited"])
        self.assertEqual(self.accounting.balance(self.app.conn, "user_1"), 5.0)
        # Paddle retries; a replay must not pay twice.
        status, out = self.post(tx_event(eid="ntf_tx_second_id"))
        self.assertEqual(status, 200, out)
        self.assertEqual(out["wallet"]["detail"], "already credited")
        self.assertEqual(self.accounting.balance(self.app.conn, "user_1"), 5.0)

    def test_an_unfinished_transaction_credits_nothing(self):
        status, out = self.post(tx_event(status="past_due"))
        self.assertEqual(status, 200, out)
        self.assertFalse(out["wallet"]["credited"])
        self.assertEqual(self.accounting.balance(self.app.conn, "user_1"), 0)

    def test_a_plan_price_is_not_a_wallet_load(self):
        status, out = self.post(tx_event(price=READER_MONTH))
        self.assertEqual(status, 200, out)
        self.assertFalse(out["wallet"]["credited"])
        self.assertEqual(self.accounting.balance(self.app.conn, "user_1"), 0)

    def test_an_unknown_price_credits_nothing(self):
        status, out = self.post(tx_event(price="pri_not_ours"))
        self.assertEqual(status, 200, out)
        self.assertFalse(out["wallet"]["credited"])
        self.assertEqual(self.accounting.balance(self.app.conn, "user_1"), 0)

    def test_a_delivery_that_failed_to_credit_is_credited_by_the_retry(self):
        """The event id was recorded before the wallet moved, so a credit that
        raised answered 500, Paddle retried the same event id, and the retry
        was told "already applied": the buyer paid and the balance never
        moved. The event counts as applied only once its effects landed."""
        real = self.accounting.topup
        calls = []

        def flaky(*a, **kw):
            calls.append(1)
            if len(calls) == 1:
                raise RuntimeError("database went away mid-credit")
            return real(*a, **kw)

        self.accounting.topup = flaky
        try:
            with self.assertRaises(RuntimeError):
                self.post(tx_event())
            self.assertEqual(self.accounting.balance(self.app.conn, "user_1"), 0)
            # Paddle retries the same notification id after the 500.
            status, out = self.post(tx_event())
        finally:
            self.accounting.topup = real
        self.assertEqual(status, 200, out)
        self.assertNotEqual(out.get("detail"), "already applied", out)
        self.assertTrue(out["wallet"]["credited"], out)
        self.assertEqual(self.accounting.balance(self.app.conn, "user_1"), 5.0)

    def test_a_replay_after_success_changes_nothing(self):
        status, out = self.post(tx_event())
        self.assertEqual(status, 200, out)
        self.assertTrue(out["wallet"]["credited"])
        status, out = self.post(tx_event())
        self.assertEqual(status, 200, out)
        self.assertEqual(out["detail"], "already applied")
        self.assertNotIn("wallet", out)
        self.assertEqual(self.accounting.balance(self.app.conn, "user_1"), 5.0)
        n = self.app.conn.execute(
            "SELECT COUNT(*) AS n FROM paddle_events").fetchone()["n"]
        self.assertEqual(n, 1)


class TestEventRecordedAfterEffects(unittest.TestCase):
    """A mirror write that fails must not leave the event marked applied."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.conn = connect(os.path.join(self.tmp, "t.db"))

    def tearDown(self):
        self.conn.close()

    def test_a_mirror_failure_is_reapplied_by_the_retry(self):
        ev = sub_event("subscription.created")
        real = billing.mirror_subscription

        def boom(conn, sub):
            raise RuntimeError("disk full")

        billing.mirror_subscription = boom
        try:
            with self.assertRaises(RuntimeError):
                billing.apply_event(self.conn, normalize_event(ev))
        finally:
            billing.mirror_subscription = real
        out = billing.apply_event(self.conn, normalize_event(ev))
        self.assertTrue(out["applied"], out)
        self.assertTrue(billing.active(self.conn, "user_1"))


class TestSignatureHeader(unittest.TestCase):
    """The webhook reads the header the provider actually sends.

    Reading one literal name (Stripe-Signature) meant every Paddle delivery
    arrived unsigned and was refused with a 400 on the first real sale.
    """

    def setUp(self):
        from host.app import signature_header
        self.header = signature_header

    def test_paddle_header(self):
        h = {"Paddle-Signature": "ts=1;h1=aa"}
        self.assertEqual(self.header(h, "paddle"), "ts=1;h1=aa")

    def test_stripe_header(self):
        h = {"Stripe-Signature": "t=1,v1=bb"}
        self.assertEqual(self.header(h, "stripe"), "t=1,v1=bb")

    def test_provider_id_capitalises_to_the_documented_name(self):
        self.assertEqual(self.header({"Paddle-Signature": "x"}, "PADDLE"), "x")

    def test_empty_is_empty_not_a_crash(self):
        self.assertEqual(self.header({}, "paddle"), "")
        self.assertEqual(self.header(None, "paddle"), "")


if __name__ == "__main__":
    unittest.main()


WALLET_10 = paddle.DEFAULT_WALLET_PRICES["10"]


def tx_lines(lines, total=None, tax=0, currency="USD", eid="ntf_tx_lines",
             line_items=True):
    """A completed transaction with several items. `lines` is a list of
    (price_id, quantity, subtotal_cents, discount_cents)."""
    items, details = [], []
    for pid, qty, sub, disc in lines:
        items.append({"price": {"id": pid}, "quantity": qty})
        details.append({"price_id": pid, "quantity": qty,
                        "totals": {"subtotal": str(sub), "discount": str(disc),
                                   "tax": "0", "total": str(sub - disc)}})
    subtotal = sum(l[2] for l in lines)
    discount = sum(l[3] for l in lines)
    if total is None:
        total = subtotal - discount + tax
    totals = {"subtotal": str(subtotal), "discount": str(discount),
              "tax": str(tax), "total": str(total), "currency_code": currency}
    det = {"totals": totals}
    if line_items:
        det["line_items"] = details
    return {"event_id": eid, "event_type": "transaction.completed",
            "occurred_at": "2026-11-13T12:00:00Z",
            "data": {"id": "txn_multi", "status": "completed",
                     "customer_id": "ctm_1", "currency_code": currency,
                     "items": items, "details": det,
                     "custom_data": {paddle.METADATA_KEY: "user_1"}}}


def adjustment_event(action="refund", status="approved", txn="txn_1",
                     total=500, eid="ntf_adj_1", adj="adj_1"):
    return {"event_id": eid, "event_type": "adjustment.created",
            "occurred_at": "2026-11-14T12:00:00Z",
            "data": {"id": adj, "action": action, "status": status,
                     "transaction_id": txn, "customer_id": "ctm_1",
                     "reason": "requested by customer", "currency_code": "USD",
                     "totals": {"subtotal": str(total), "tax": "0",
                                "total": str(total), "currency_code": "USD"}}}


class TestWalletCreditIsWhatWasPaid(_WalletCase):
    """The credit used to be the first item's price and nothing else: a
    quantity of three loaded one, a second item loaded nothing, and a 50%
    discount still loaded the full price. The total was logged, never read."""

    def credited(self, event):
        status, out = self.post(event)
        self.assertEqual(status, 200, out)
        return out, self.accounting.balance(self.app.conn, "user_1")

    def test_quantity_is_counted(self):
        out, bal = self.credited(tx_lines([(WALLET_5, 3, 1500, 0)]))
        self.assertTrue(out["wallet"]["credited"], out)
        self.assertEqual(bal, 15.0)

    def test_every_wallet_item_is_counted(self):
        out, bal = self.credited(tx_lines([(WALLET_5, 1, 500, 0),
                                           (WALLET_10, 1, 1000, 0)]))
        self.assertEqual(bal, 15.0)

    def test_a_plan_item_beside_a_load_adds_nothing_to_the_wallet(self):
        out, bal = self.credited(tx_lines([(READER_MONTH, 1, 500, 0),
                                           (WALLET_5, 1, 500, 0)]))
        self.assertEqual(bal, 5.0)

    def test_a_discount_is_not_credited_as_money(self):
        out, bal = self.credited(tx_lines([(WALLET_10, 1, 1000, 500)]))
        self.assertEqual(bal, 5.0)

    def test_a_full_discount_credits_nothing(self):
        out, bal = self.credited(tx_lines([(WALLET_5, 1, 500, 500)]))
        self.assertFalse(out["wallet"]["credited"], out)
        self.assertEqual(bal, 0)

    def test_tax_is_not_credited(self):
        out, bal = self.credited(tx_lines([(WALLET_5, 1, 500, 0)], tax=100))
        self.assertEqual(bal, 5.0)

    def test_never_more_than_the_dollars_paid(self):
        # No per-line detail, and a total below the list price: the total wins.
        out, bal = self.credited(tx_lines([(WALLET_10, 1, 1000, 0)], total=300,
                                          line_items=False))
        self.assertEqual(bal, 3.0)


class TestRefundsAreRecorded(_WalletCase):
    """A refund or chargeback used to normalize to "ignore": the money went
    back to the card and the wallet kept it, with no trace for support."""

    def test_adjustment_normalizes(self):
        ev = normalize_event(adjustment_event())
        self.assertEqual(ev["kind"], "adjustment")
        self.assertEqual(ev["adjustment"]["transaction_id"], "txn_1")
        self.assertEqual(ev["adjustment"]["action"], "refund")
        self.assertEqual(ev["adjustment"]["amount_cents"], 500)

    def test_an_approved_refund_of_a_load_is_recorded_not_debited(self):
        self.post(tx_event())
        self.assertEqual(self.accounting.balance(self.app.conn, "user_1"), 5.0)
        status, out = self.post(adjustment_event())
        self.assertEqual(status, 200, out)
        self.assertTrue(out["refund"]["recorded"], out)
        self.assertEqual(self.accounting.balance(self.app.conn, "user_1"), 5.0)
        rows = [r for r in self.accounting.ledger_entries(self.app.conn, "user_1")
                if r["kind"] == "refund"]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["delta"], 0)
        self.assertIn("5.00", rows[0]["note"])
        self.assertIn("txn_1", rows[0]["note"])
        # Paddle sends adjustment.updated for the same adjustment later.
        ev = adjustment_event(eid="ntf_adj_2")
        ev["event_type"] = "adjustment.updated"
        self.post(ev)
        rows = [r for r in self.accounting.ledger_entries(self.app.conn, "user_1")
                if r["kind"] == "refund"]
        self.assertEqual(len(rows), 1)

    def test_a_chargeback_is_recorded(self):
        self.post(tx_event())
        status, out = self.post(adjustment_event(action="chargeback",
                                                 status="approved"))
        self.assertTrue(out["refund"]["recorded"], out)

    def test_a_pending_refund_records_nothing_yet(self):
        self.post(tx_event())
        status, out = self.post(adjustment_event(status="pending_approval"))
        self.assertEqual(status, 200, out)
        self.assertFalse(out["refund"]["recorded"], out)

    def test_a_refund_of_something_that_was_not_a_load_is_left_alone(self):
        status, out = self.post(adjustment_event(txn="txn_plan"))
        self.assertEqual(status, 200, out)
        self.assertFalse(out["refund"]["recorded"], out)
