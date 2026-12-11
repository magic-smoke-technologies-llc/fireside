"""Reserve and settle hold across processes, not just across threads.

reserve() read the available balance and then inserted the hold; settle()
read the reservation's state and then debited. Both were safe only because
db.exclusive keeps other THREADS off one shared connection. Two processes
(two render jobs, two replicas) each have their own connection, and on MySQL,
which runs autocommit with no savepoint, nothing joins the read to the write:
two holds can both pass the check and overdraw, and two settles of the same
run can both debit.

These tests use two connections to one SQLite file, opened the way MySQL
behaves here (autocommit, no nested transaction), and run the second
process's call in the gap between the first one's statements.
"""

import os
import tempfile
import unittest

from host import accounting as acc
from host import db
from host.contracts import Report


class AutocommitConnection(db.SQLiteConnection):
    """A second process's view: its own connection, every statement its own
    transaction, savepoints a no-op - the shape MySQLConnection has.
    `before(sql)` runs ahead of each statement, to interleave another call."""

    nested_transactions = False

    def __init__(self, path):
        super().__init__(path)
        self._raw.isolation_level = None
        self.before = None

    def execute(self, sql, params=()):
        hook, self.before = self.before, None      # fire once
        if hook is not None:
            hook_ran = hook(sql)
            if not hook_ran:
                self.before = hook                 # not the statement it wanted
        return super().execute(sql, params)


class TwoProcesses(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.path = os.path.join(self.tmp, "t.db")
        boot = db.connect(self.path)
        boot.close()
        self.a = AutocommitConnection(self.path)
        self.b = AutocommitConnection(self.path)
        acc.topup(self.a, "u1", 10.0)

    def tearDown(self):
        self.a.close()
        self.b.close()

    def when(self, conn, prefix, action):
        """Run `action` once, just before `conn` executes a statement that
        starts with `prefix`."""
        def hook(sql):
            if not sql.lstrip().upper().startswith(prefix):
                return False
            action()
            return True
        conn.before = hook


class TestReserveAcrossProcesses(TwoProcesses):
    def test_two_holds_cannot_both_pass_the_check(self):
        self.when(self.a, "INSERT INTO RESERVATIONS",
                  lambda: acc.reserve(self.b, "u1", 8.0))
        with self.assertRaises(acc.Insufficient):
            acc.reserve(self.a, "u1", 8.0)
        self.assertEqual(acc.reserved_total(self.a, "u1"), 8.0)
        self.assertGreaterEqual(acc.available(self.a, "u1"), 0.0)

    def test_two_holds_that_fit_both_land(self):
        self.when(self.a, "INSERT INTO RESERVATIONS",
                  lambda: acc.reserve(self.b, "u1", 4.0))
        acc.reserve(self.a, "u1", 4.0)
        self.assertEqual(acc.reserved_total(self.a, "u1"), 8.0)

    def test_no_balance_row_is_insufficient(self):
        with self.assertRaises(acc.Insufficient):
            acc.reserve(self.a, "nobody", 1.0)


class TestSettleAcrossProcesses(TwoProcesses):
    def test_two_settles_of_one_run_debit_once(self):
        rid = acc.reserve(self.a, "u1", 3.0)
        rep = Report(charge="charged", cost=2.0, currency="USD")
        self.when(self.a, "UPDATE BALANCES",
                  lambda: acc.settle(self.b, rid, rep))
        acc.settle(self.a, rid, rep)
        self.assertAlmostEqual(acc.balance(self.a, "u1"), 8.0)
        charges = [e for e in acc.ledger_entries(self.a, "u1")
                   if e["kind"] == "charge"]
        self.assertEqual(len(charges), 1)
        self.assertEqual(acc.reservation(self.a, rid)["state"], "settled")

    def test_a_settle_racing_a_release_does_not_charge(self):
        rid = acc.reserve(self.a, "u1", 3.0)
        rep = Report(charge="charged", cost=2.0, currency="USD")
        # The release lands after settle has read the state as open, before
        # its first write, whichever write that is.
        self.when(self.a, "UPDATE ",
                  lambda: acc.release(self.b, rid, "run cancelled"))
        st = acc.settle(self.a, rid, rep)
        self.assertEqual(st, "released")
        self.assertAlmostEqual(acc.balance(self.a, "u1"), 10.0)

    def test_pending_then_settled_still_charges_once(self):
        rid = acc.reserve(self.a, "u1", 3.0)
        self.assertEqual(acc.settle(self.a, rid, Report(charge="unknown")),
                         "pending")
        rep = Report(charge="charged", cost=2.5, currency="USD")
        self.assertEqual(acc.settle(self.a, rid, rep), "settled")
        self.assertEqual(acc.settle(self.b, rid, rep), "settled")
        self.assertAlmostEqual(acc.balance(self.a, "u1"), 7.5)

    def test_a_failed_debit_leaves_the_run_open_for_a_retry(self):
        """On an engine with no rollback, the state flip must not outlive a
        debit that failed, or the run is never charged."""
        rid = acc.reserve(self.a, "u1", 3.0)
        rep = Report(charge="charged", cost=2.0, currency="USD")

        def boom():
            raise RuntimeError("connection lost")
        self.when(self.a, "UPDATE BALANCES", boom)
        with self.assertRaises(RuntimeError):
            acc.settle(self.a, rid, rep)
        self.assertIn(acc.reservation(self.a, rid)["state"], ("reserved", "pending"))
        self.assertEqual(acc.settle(self.a, rid, rep), "settled")
        self.assertAlmostEqual(acc.balance(self.a, "u1"), 8.0)


if __name__ == "__main__":
    unittest.main()
