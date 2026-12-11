"""A paid run's hold on credit ends when the run does, however it ends.

A render reserves the quoted price before it starts, and `available` is the
balance minus every open reservation. Settling the reservation was the only
way one closed, and settling only happened on the happy path: a render that
raised, a worker that crashed, a process stopped mid-run (the boot sweep then
marks the job "stalled", and "run the convert again" reserves afresh) or a
job row that could not be written all left the hold in place for good. Nothing
called accounting.release(), so that credit was gone from the reader's
available balance with no run to show for it.

The rule these tests hold: a run that fails gives back a hold it never
settled. A hold that has already been settled, or that a provider reported as
"pending" (a charge that may yet land), is never given back by a failure.
"""

import os
import tempfile
import time
import unittest

from host import accounting as acc
from host import jobs, library, renderjob
from host.app import App
from host.contracts import Book, Chapter
from host.db import connect
from tests.test_app import READER_BODY, STORAGE_BODY
from tests.test_pluginhost import write_plugin
from tests.test_renderjob import PLUGINS, _Quiet
from tests.test_resale import SPEECH_BODY


class _Boom(RuntimeError):
    pass


def _boom(*a, **kw):
    raise _Boom("the disk went away")


class _Patch:
    """Swap one module attribute for the length of a with-block."""

    def __init__(self, mod, name, value):
        self.mod, self.name, self.value = mod, name, value

    def __enter__(self):
        self.saved = getattr(self.mod, self.name)
        setattr(self.mod, self.name, self.value)

    def __exit__(self, *exc):
        setattr(self.mod, self.name, self.saved)


# ---- the rule itself ----------------------------------------------------------

class TestReleaseUnsettled(unittest.TestCase):
    def setUp(self):
        self.conn = connect(os.path.join(tempfile.mkdtemp(), "db.sqlite"))
        acc.topup(self.conn, "u1", 10.0)

    def test_an_unsettled_hold_is_given_back(self):
        res = acc.reserve(self.conn, "u1", 4.0)
        self.assertAlmostEqual(acc.available(self.conn, "u1"), 6.0)
        self.assertEqual(acc.release_unsettled(self.conn, res, "run failed"), "released")
        self.assertEqual(acc.reservation(self.conn, res)["state"], "released")
        self.assertAlmostEqual(acc.available(self.conn, "u1"), 10.0)
        self.assertAlmostEqual(acc.balance(self.conn, "u1"), 10.0)

    def test_a_pending_charge_is_kept(self):
        # the provider could not say what it charged; that money may yet be owed
        res = acc.reserve(self.conn, "u1", 4.0)
        acc.settle(self.conn, res, type("R", (), {"charge": "unknown"})())
        self.assertEqual(acc.release_unsettled(self.conn, res, "run failed"), "pending")
        self.assertEqual(acc.reservation(self.conn, res)["state"], "pending")
        self.assertAlmostEqual(acc.available(self.conn, "u1"), 6.0)

    def test_a_settled_charge_is_untouched(self):
        res = acc.reserve(self.conn, "u1", 4.0)
        acc.settle(self.conn, res, type("R", (), {"charge": "charged", "cost": 3.0,
                                                  "currency": "USD"})())
        entries = len(acc.ledger_entries(self.conn, "u1"))
        self.assertEqual(acc.release_unsettled(self.conn, res, "run failed"), "settled")
        self.assertAlmostEqual(acc.balance(self.conn, "u1"), 7.0)
        self.assertEqual(len(acc.ledger_entries(self.conn, "u1")), entries,
                         "a no-op release still wrote to the ledger")

    def test_a_second_release_writes_nothing(self):
        res = acc.reserve(self.conn, "u1", 4.0)
        acc.release_unsettled(self.conn, res, "run failed")
        entries = len(acc.ledger_entries(self.conn, "u1"))
        self.assertEqual(acc.release_unsettled(self.conn, res, "again"), "released")
        self.assertEqual(len(acc.ledger_entries(self.conn, "u1")), entries)

    def test_no_reservation_is_no_error(self):
        # a free run has no hold; the failure paths call this unconditionally
        self.assertIsNone(acc.release_unsettled(self.conn, "", "run failed"))
        self.assertIsNone(acc.release_unsettled(self.conn, None, "run failed"))
        self.assertIsNone(acc.release_unsettled(self.conn, "no-such-id", "run failed"))


# ---- a render inside the web process -------------------------------------------

class TestInProcessRender(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        root = os.path.join(self.tmp, "plugins")
        write_plugin(root, "reader", "fake", order=10, body=READER_BODY)
        write_plugin(root, "speech", "sale", body=SPEECH_BODY)
        write_plugin(root, "storage", "mem", body=STORAGE_BODY)
        self.app = App(root, db_path=os.path.join(self.tmp, "db.sqlite"),
                       storage_id="mem",
                       sale_connection={"provider": "sale", "voice": "v"})
        acc.topup(self.app.conn, "u1", 100.0, currency="chars")
        s, imp = self.app.import_book({}, {"user": "u1", "kind": "upload",
                                           "filename": "x.epub"})
        self.assertEqual(s, 200)
        self.bid = imp["book_id"]

    def _render(self):
        return self.app.render({}, {"user": "u1", "book": self.bid,
                                    "provider": "sale", "voice": "v"})

    def _wait_for(self, pred, what, timeout=10):
        end = time.time() + timeout
        while time.time() < end:
            if pred():
                return
            time.sleep(0.05)
        self.fail(what)

    def test_a_render_that_raises_gives_the_hold_back(self):
        with _Patch(jobs, "render_book", _boom):
            s, out = self._render()
            self.assertEqual(s, 200, out)
            jid = out["job_id"]
            self._wait_for(lambda: (jobs.job(self.app.conn, jid) or {}).get("status")
                           == "error", "a render that raised was not marked as failed")
        self._wait_for(lambda: acc.reserved_total(self.app.conn, "u1") == 0.0,
                       "the hold of a render that raised was never given back")
        self.assertAlmostEqual(acc.available(self.app.conn, "u1"), 100.0)
        self.assertAlmostEqual(acc.balance(self.app.conn, "u1"), 100.0)

    def test_a_job_row_that_cannot_be_written_gives_the_hold_back(self):
        with _Patch(jobs, "start_job", _boom):
            with self.assertRaises(_Boom):
                self._render()
        self.assertEqual(acc.reserved_total(self.app.conn, "u1"), 0.0,
                         "the hold outlived a render that never got a job")
        self.assertAlmostEqual(acc.available(self.app.conn, "u1"), 100.0)


# ---- a render in a worker process ------------------------------------------------

class TestWorkerRender(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="fireside-hold-")
        self._old_data = os.environ.get("FIRESIDE_DATA")
        os.environ["FIRESIDE_DATA"] = self.dir
        os.environ.pop("FIRESIDE_DB_TYPE", None)
        os.environ.pop("FIRESIDE_DB_CONN", None)
        self.conn = connect(None)
        library.create_user(self.conn, "u1")
        from storage.local import LocalBackend
        storage = LocalBackend(os.path.join(self.dir, "blobs"))
        book = Book(title="W", chapters=[Chapter("c0", "aa"), Chapter("c1", "bb")])
        self.bid = library.add_book(self.conn, storage, "u1", book)
        acc.topup(self.conn, "u1", 10.0)

    def tearDown(self):
        if self._old_data is None:
            os.environ.pop("FIRESIDE_DATA", None)
        else:
            os.environ["FIRESIDE_DATA"] = self._old_data
        self.conn.close()

    def test_a_worker_run_that_raises_gives_the_hold_back(self):
        res = acc.reserve(self.conn, "u1", 1.0)
        jid = jobs.start_job(self.conn, "u1", self.bid, "local", "tone", total=2,
                             status="queued")
        jobs.set_reservation(self.conn, jid, res, quoted_chars=4)
        with _Patch(jobs, "render_book", _boom):
            code = renderjob.run(jid, plugins_root=PLUGINS, echo=_Quiet())
        self.assertEqual(code, 1)
        self.assertEqual(jobs.job(self.conn, jid)["status"], "error")
        self.assertEqual(acc.reservation(self.conn, res)["state"], "released")
        self.assertAlmostEqual(acc.available(self.conn, "u1"), 10.0)


# ---- a run the process did not live to finish -----------------------------------

class TestBootSweep(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.db = os.path.join(self.tmp, "db.sqlite")
        self.conn = connect(self.db)
        library.create_user(self.conn, "u1")
        acc.topup(self.conn, "u1", 10.0)

    def _running(self, worker, res):
        jid = jobs.start_job(self.conn, "u1", "b1", "local", "tone", total=2,
                             status="running")
        jobs.set_worker(self.conn, jid, worker)
        jobs.set_reservation(self.conn, jid, res, quoted_chars=4)
        return jid

    def test_a_run_swept_as_stalled_gives_its_hold_back(self):
        res = acc.reserve(self.conn, "u1", 4.0)
        jid = self._running("request", res)
        jobs.sweep_stale(self.conn, worker="request")
        self.assertEqual(jobs.job(self.conn, jid)["status"], "stalled")
        self.assertEqual(acc.reservation(self.conn, res)["state"], "released")
        self.assertAlmostEqual(acc.available(self.conn, "u1"), 10.0)

    def test_a_pending_charge_survives_the_sweep(self):
        res = acc.reserve(self.conn, "u1", 4.0)
        acc.settle(self.conn, res, type("R", (), {"charge": "unknown"})())
        self._running("request", res)
        jobs.sweep_stale(self.conn, worker="request")
        self.assertEqual(acc.reservation(self.conn, res)["state"], "pending")

    def test_a_live_worker_keeps_its_hold(self):
        # a worker row touched just now is not swept, so its hold must stay
        res = acc.reserve(self.conn, "u1", 4.0)
        jid = self._running("worker", res)
        jobs.sweep_stale(self.conn, stale_seconds=3600, worker="worker")
        self.assertEqual(jobs.job(self.conn, jid)["status"], "running")
        self.assertEqual(acc.reservation(self.conn, res)["state"], "reserved")

    def test_a_restart_gives_back_the_hold_of_the_run_it_killed(self):
        # the real sequence: a request-thread run is in flight, the process
        # stops, and the next App to open this database finds it
        res = acc.reserve(self.conn, "u1", 4.0)
        self._running("request", res)
        self.conn.close()
        root = os.path.join(self.tmp, "plugins")
        write_plugin(root, "storage", "mem", body=STORAGE_BODY)
        app = App(root, db_path=self.db, storage_id="mem")
        self.assertEqual(acc.reservation(app.conn, res)["state"], "released")
        self.assertAlmostEqual(acc.available(app.conn, "u1"), 10.0)


if __name__ == "__main__":
    unittest.main()
