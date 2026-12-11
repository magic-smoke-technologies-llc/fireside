"""A run whose voicing cannot be measured is not charged the whole quote.

settle_run charges a finished run for `fresh - remaining`: the characters it
quoted minus the ones still unvoiced afterwards. When working out `remaining`
raised (a storage read, a plugin, the database), the error was swallowed and
`remaining` taken as 0, so the reader paid for every quoted character, voiced
or not, and nothing said why.

A charge has to be measured. When it cannot be, the hold is given back, the
provider is not told of a charge, and the reason is written to the ledger and
to stderr, matching what a run that fails is charged (nothing).
"""

import contextlib
import io
import os
import tempfile
import unittest

from host import accounting as acc
from host import jobs
from host.contracts import Report
from host.db import connect


class _Speech:
    id = "metered"

    def __init__(self):
        self.reports = []

    def report(self, ctx):
        self.reports.append(ctx)
        return Report(charge="charged", cost=float(ctx.get("chars_actual") or 0),
                      currency="USD")


def _unmeasurable(*a, **kw):
    raise OSError("the blob store did not answer")


class TestUnmeasuredRun(unittest.TestCase):
    def setUp(self):
        self.conn = connect(os.path.join(tempfile.mkdtemp(), "db.sqlite"))
        acc.topup(self.conn, "u1", 100.0)
        self.res = acc.reserve(self.conn, "u1", 40.0)
        self.speech = _Speech()
        self.saved = jobs.stale_book_chars

    def tearDown(self):
        jobs.stale_book_chars = self.saved

    def _settle(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            out = acc.settle_run(self.conn, None, self.speech, "b1", [0, 1], [],
                                 "v", "", 1.0, self.res, 40, {}, "j1")
        return out, err.getvalue()

    def test_a_run_that_cannot_be_measured_is_not_charged(self):
        jobs.stale_book_chars = _unmeasurable
        out, err = self._settle()
        self.assertEqual(out, "released")
        self.assertAlmostEqual(acc.balance(self.conn, "u1"), 100.0,
                               "an unmeasured run was charged")
        self.assertAlmostEqual(acc.available(self.conn, "u1"), 100.0)
        self.assertEqual(acc.reservation(self.conn, self.res)["state"], "released")

    def test_the_provider_is_not_told_of_a_charge(self):
        jobs.stale_book_chars = _unmeasurable
        self._settle()
        self.assertEqual(self.speech.reports, [],
                         "a charge was reported for a run nobody measured")

    def test_the_reason_is_on_the_ledger_and_on_stderr(self):
        jobs.stale_book_chars = _unmeasurable
        _out, err = self._settle()
        notes = [e["note"] for e in acc.ledger_entries(self.conn, "u1")
                 if e["kind"] == "release"]
        self.assertEqual(len(notes), 1)
        self.assertIn("could not measure", notes[0])
        self.assertIn("j1", notes[0])
        self.assertIn("the blob store did not answer", err)

    def test_a_measured_run_is_still_charged_for_what_it_voiced(self):
        # 40 quoted, 15 still unvoiced afterwards: 25 were voiced
        jobs.stale_book_chars = lambda *a, **kw: 15
        out, _err = self._settle()
        self.assertEqual(out, "settled")
        self.assertAlmostEqual(acc.balance(self.conn, "u1"), 75.0)
        self.assertEqual(self.speech.reports[0]["chars_actual"], 25)


if __name__ == "__main__":
    unittest.main()
