"""A top-up never relabels a balance held in the other unit.

topup() used to run `SET amount=amount+?, currency=?`, so a legacy wallet of
50,000 characters that received a $10 load became $50,010, and a $10 wallet
that bought 50,000 characters became 50,010 characters. Both units are live
(allowance.due keeps a character wallet on the character ladder), and the
payment paths credited without looking. A payment that cannot be credited in
the wallet's own unit is now held, visibly, for support to convert.
"""

import json
import os
import tempfile
import unittest

from host import accounting as acc
from host import notices, payments
from host.app import App
from host.db import connect
from host.payments import Purchase
from host.payments_paddle import Paddle
from tests.test_paddle import SECRET, sign, tx_event


class TestTopupUnits(unittest.TestCase):
    def setUp(self):
        self.conn = connect(":memory:")

    def test_dollars_onto_a_character_wallet_are_refused(self):
        acc.topup(self.conn, "u", 50000, currency="chars")
        with self.assertRaises(acc.WrongUnit):
            acc.topup(self.conn, "u", 10.0, currency="USD", entry_id="pay:x")
        self.assertEqual(acc.balance(self.conn, "u"), 50000)
        self.assertEqual(acc.currency(self.conn, "u"), "chars")
        self.assertIsNone(self.conn.execute(
            "SELECT id FROM ledger WHERE id='pay:x'").fetchone(),
            "a refused credit must leave no ledger row behind")

    def test_characters_onto_a_dollar_wallet_are_refused(self):
        acc.topup(self.conn, "u", 10.0, currency="USD")
        with self.assertRaises(acc.WrongUnit):
            acc.topup(self.conn, "u", 50000, currency="chars")
        self.assertEqual(acc.balance(self.conn, "u"), 10.0)
        self.assertEqual(acc.currency(self.conn, "u"), "USD")

    def test_a_wallet_holding_only_a_reservation_is_not_relabelled(self):
        acc.topup(self.conn, "u", 100, currency="chars")
        acc.reserve(self.conn, "u", 100, currency="chars")
        acc.adjust(self.conn, "u", -100, note="test drain")
        with self.assertRaises(acc.WrongUnit):
            acc.topup(self.conn, "u", 5.0, currency="USD")

    def test_an_empty_wallet_takes_the_new_unit(self):
        acc.topup(self.conn, "u", 100, currency="chars")
        acc.adjust(self.conn, "u", -100, note="spent")
        acc.topup(self.conn, "u", 5.0, currency="USD")
        self.assertEqual(acc.currency(self.conn, "u"), "USD")
        self.assertEqual(acc.balance(self.conn, "u"), 5.0)

    def test_the_same_unit_still_adds(self):
        acc.topup(self.conn, "u", 100, currency="chars")
        acc.topup(self.conn, "u", 50, currency="chars")
        self.assertEqual(acc.balance(self.conn, "u"), 150)


class CharsProvider:
    """A Stripe stand-in whose settled checkout is a character purchase."""

    id = "stripe"

    def verify_webhook(self, raw, sig_header):
        return json.loads(raw.decode("utf-8")), ""

    def webhook_reference(self, event):
        return event["data"]["object"]["id"]

    def purchase_confirm(self, ref):
        return Purchase(True, user="u1", chars=50000, provider="stripe",
                        reference=ref)


class _AppCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.app = App(plugins_root=self.tmp,
                       db_path=os.path.join(self.tmp, "t.db"))
        payments.REGISTRY.clear()

    def tearDown(self):
        payments.REGISTRY.clear()
        self.app.conn.close()

    def held_row(self, eid):
        return self.app.conn.execute(
            "SELECT * FROM ledger WHERE id=?", ("pay:" + eid,)).fetchone()


class TestStripeCharactersOnADollarWallet(_AppCase):
    def post(self, ref="cs_chars_1"):
        payments.register(CharsProvider())
        raw = json.dumps({"type": "checkout.session.completed",
                          "data": {"object": {"id": ref,
                                              "metadata": {"kind": "characters"}}}}
                         ).encode()
        return self.app.payment_webhook(raw, "sig", "stripe")

    def test_the_purchase_is_held_visibly_not_relabelled(self):
        acc.topup(self.app.conn, "u1", 10.0, currency="USD")
        status, out = self.post()
        # Acknowledged so Stripe stops retrying: the purchase is recorded.
        self.assertEqual(status, 200, out)
        self.assertFalse(out["applied"], out)
        self.assertIn("unit", out["detail"])
        self.assertEqual(acc.balance(self.app.conn, "u1"), 10.0)
        self.assertEqual(acc.currency(self.app.conn, "u1"), "USD")
        row = self.held_row("cs_chars_1")
        self.assertIsNotNone(row, "the held payment must be in the wallet history")
        self.assertEqual(row["delta"], 0)
        self.assertIn("50000", row["note"])
        self.assertTrue(notices.list_for(self.app.conn, "u1"),
                        "the buyer is told their payment is held")
        # A retry does not post a second row or credit anything.
        status, out = self.post()
        self.assertEqual(status, 200, out)
        self.assertEqual(acc.balance(self.app.conn, "u1"), 10.0)
        n = self.app.conn.execute(
            "SELECT COUNT(*) AS n FROM ledger WHERE user_id='u1'").fetchone()["n"]
        self.assertEqual(n, 2)          # the $10 topup and the held row


class TestPaddleDollarsOnACharacterWallet(_AppCase):
    def setUp(self):
        super().setUp()
        payments.register(Paddle("", SECRET, "sandbox"))

    def post(self, event):
        body = json.dumps(event, separators=(",", ":")).encode("utf-8")
        return self.app.payment_webhook(body, sign(body), "paddle")

    def test_the_load_is_held_visibly_not_relabelled(self):
        acc.topup(self.app.conn, "user_1", 50000, currency="chars")
        status, out = self.post(tx_event())
        self.assertEqual(status, 200, out)
        self.assertFalse(out["wallet"]["credited"], out)
        self.assertIn("unit", out["wallet"]["detail"])
        self.assertEqual(acc.balance(self.app.conn, "user_1"), 50000)
        self.assertEqual(acc.currency(self.app.conn, "user_1"), "chars")
        row = self.held_row("txn_1")
        self.assertIsNotNone(row)
        self.assertEqual(row["delta"], 0)
        self.assertEqual(row["currency"], "USD")
        self.assertIn("5.00", row["note"])


if __name__ == "__main__":
    unittest.main()
