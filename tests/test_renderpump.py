"""The pump that restarts a render row its worker handed back.

A Container Apps Job execution is started by the request that asked for the
render. When the platform stops that execution (its replica timeout), the worker
puts its row back in the queue, and without a pump the row waits for a human to
click Convert again. These tests pin the two halves: what the pump considers
abandoned, and that it stays completely out of the way on a box with no job.
"""

import os
import tempfile
import unittest

from host import library, jobs, renderpump
from host.contracts import Book, Chapter
from host.db import connect
from storage.local import LocalBackend


class TestAbandoned(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="fireside-pump-")
        self.storage = LocalBackend(self.tmp + "/blobs")
        self.conn = connect(":memory:")
        library.create_user(self.conn, "u1")
        self.bid = library.add_book(self.conn, self.storage, "u1",
                                    Book(title="B", chapters=[Chapter("c0", "aa")]))

    def _queued(self, worker="worker", updated_at="2000-01-01T00:00:00Z"):
        jid = jobs.start_job(self.conn, "u1", self.bid, "fake", "v1", "",
                             total=1, status="queued", worker=worker)
        self.conn.execute("UPDATE jobs SET updated_at=? WHERE id=?",
                          (updated_at, jid))
        self.conn.commit()
        return jid

    def test_a_row_a_worker_handed_back_is_found(self):
        jid = self._queued()
        row = renderpump.abandoned_row(self.conn, quiet_s=90)
        self.assertEqual(row["id"], jid)

    def test_a_row_that_just_queued_is_left_to_its_own_request(self):
        jid = self._queued(updated_at=jobs.now())
        self.assertIsNone(renderpump.abandoned_row(self.conn, quiet_s=90))

    def test_a_request_owned_row_is_not_the_pumps_business(self):
        self._queued(worker="request")
        self.assertIsNone(renderpump.abandoned_row(self.conn, quiet_s=90))

    def test_no_job_configured_means_no_thread(self):
        old = os.environ.pop("FIRESIDE_RENDER_JOB", None)
        try:
            self.assertIsNone(renderpump.start())
            self.assertIsNone(renderpump._started)
        finally:
            if old is not None:
                os.environ["FIRESIDE_RENDER_JOB"] = old
