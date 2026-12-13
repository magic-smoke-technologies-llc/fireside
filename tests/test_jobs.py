"""Render pipeline: cache on (text, provider, voice, model, speed), progress."""

import contextlib
import io
import tempfile
import threading
import time
import unittest

from host.contracts import Audio, Book, Chapter, Quote, Report
from host import jobs, library
from host.db import connect
from storage.local import LocalBackend

# The retry logic is under test; the waiting is not. No backoff in tests.
jobs.SYNTH_BACKOFF = 0.0


class FakeSpeech:
    id = "fake"
    ext = "mp3"
    mime = "audio/mpeg"
    needs_key = False

    def __init__(self):
        self.calls = 0

    def synth(self, text, voice, opts, cred):
        self.calls += 1
        return Audio(data=("A[%s|%s]%s" % (voice, opts.get("model", ""), text)).encode(),
                     ext="mp3", mime="audio/mpeg")

    def list_voices(self, cred):
        return []

    def quote(self, ctx):
        return Quote()

    def report(self, ctx):
        return Report(charge="charged")


def _book(texts=("aa", "bb", "cc")):
    return Book(title="B", chapters=[Chapter("c%d" % i, t) for i, t in enumerate(texts)])


class TestRender(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="fireside-jobs-")
        self.storage = LocalBackend(self.tmp + "/blobs")
        self.conn = connect(":memory:")
        library.create_user(self.conn, "u1")
        self.bid = library.add_book(self.conn, self.storage, "u1", _book())
        self.speech = FakeSpeech()

    def test_render_book_sets_audio_refs_and_job(self):
        jid = jobs.render_book(self.conn, self.storage, self.speech, "u1", self.bid,
                               voice="v1", model="m1")
        j = jobs.job(self.conn, jid)
        self.assertEqual(j["status"], "done")
        self.assertEqual(j["current"], 3)
        rows = library.chapters(self.conn, self.bid)
        self.assertTrue(all(r["audio_ref"] for r in rows))
        for r in rows:
            self.assertTrue(self.storage.has(r["audio_ref"]))

    def test_second_render_hits_cache(self):
        jobs.render_book(self.conn, self.storage, self.speech, "u1", self.bid, voice="v1")
        before = self.speech.calls
        jobs.render_book(self.conn, self.storage, self.speech, "u1", self.bid, voice="v1")
        self.assertEqual(self.speech.calls, before, "same voice must reuse the cache")

    def test_voice_change_is_a_new_render(self):
        jobs.render_book(self.conn, self.storage, self.speech, "u1", self.bid, voice="v1")
        before = self.speech.calls
        jobs.render_book(self.conn, self.storage, self.speech, "u1", self.bid, voice="v2")
        self.assertGreater(self.speech.calls, before, "new voice must synthesize again")

    def test_every_voice_is_kept(self):
        jobs.render_book(self.conn, self.storage, self.speech, "u1", self.bid, voice="v1")
        jobs.render_book(self.conn, self.storage, self.speech, "u1", self.bid, voice="v2")
        rs = library.renditions(self.conn, self.bid)
        self.assertEqual({r["voice"] for r in rs}, {"v1", "v2"})
        per = {}
        for r in rs:
            per.setdefault(r["idx"], set()).add(r["voice"])
        self.assertTrue(all(v == {"v1", "v2"} for v in per.values()),
                        "a chapter re-voiced keeps both renditions")
        rows = {r["idx"]: r for r in library.chapters(self.conn, self.bid)}
        self.assertEqual(rows[0]["voice"], "v2", "the chapter row points at the newest")
        self.assertEqual(library.rendition(self.conn, self.bid, 0, voice="v1")["voice"], "v1")

    def test_backfill_seeds_renditions_from_chapters(self):
        jobs.render_book(self.conn, self.storage, self.speech, "u1", self.bid, voice="v1")
        self.conn.execute("DELETE FROM renditions")
        library.backfill_renditions(self.conn)
        self.assertEqual({r["voice"] for r in library.renditions(self.conn, self.bid)}, {"v1"})

    def test_cache_shared_across_books(self):
        b2 = library.add_book(self.conn, self.storage, "u1", _book())
        jobs.render_book(self.conn, self.storage, self.speech, "u1", self.bid, voice="v1")
        before = self.speech.calls
        jobs.render_book(self.conn, self.storage, self.speech, "u1", b2, voice="v1")
        self.assertEqual(self.speech.calls, before, "same text+voice shares the global cache")

    def test_only_subset(self):
        jid = jobs.render_book(self.conn, self.storage, self.speech, "u1", self.bid,
                               voice="v1", only=[0, 2])
        rows = {r["idx"]: r for r in library.chapters(self.conn, self.bid)}
        self.assertTrue(rows[0]["audio_ref"])
        self.assertIsNone(rows[1]["audio_ref"])
        self.assertTrue(rows[2]["audio_ref"])
        self.assertEqual(jobs.job(self.conn, jid)["current"], 2)

    def test_render_error_is_recorded(self):
        class Boom(FakeSpeech):
            def synth(self, text, voice, opts, cred):
                raise RuntimeError("no key")
        jid = jobs.render_book(self.conn, self.storage, Boom(), "u1", self.bid, voice="v1")
        j = jobs.job(self.conn, jid)
        self.assertEqual(j["status"], "error")
        self.assertIn("no key", j["error"])



class RetryAndCancel(unittest.TestCase):
    """A dropped request retries; a bad chapter skips ahead; a cancel stops."""

    def setUp(self):
        import os
        self.tmp = tempfile.mkdtemp(prefix="fireside-rc-")
        self.storage = LocalBackend(self.tmp + "/blobs")
        self.dbpath = os.path.join(self.tmp, "db.sqlite")
        self.conn = connect(self.dbpath)
        library.create_user(self.conn, "u1")
        self.bid = library.add_book(self.conn, self.storage, "u1",
                                    _book(("aa", "bb", "cc")))
        self._save = (jobs.SYNTH_ATTEMPTS, jobs.SYNTH_BACKOFF)
        jobs.SYNTH_ATTEMPTS = 4
        jobs.SYNTH_BACKOFF = 0.0          # no waiting in tests

    def tearDown(self):
        jobs.SYNTH_ATTEMPTS, jobs.SYNTH_BACKOFF = self._save

    def test_dropped_request_is_retried(self):
        class Flaky(FakeSpeech):
            def __init__(self):
                FakeSpeech.__init__(self)
                self.left = {"aa": 2}

            def synth(self, text, voice, opts, cred):
                if self.left.get(text, 0) > 0:
                    self.left[text] -= 1
                    raise RuntimeError("dropped")
                return FakeSpeech.synth(self, text, voice, opts, cred)

        jid = jobs.render_book(self.conn, self.storage, Flaky(), "u1", self.bid, voice="v1")
        self.assertEqual(jobs.job(self.conn, jid)["status"], "done")
        self.assertTrue(all(r["audio_ref"] for r in library.chapters(self.conn, self.bid)))

    def test_one_failed_chapter_does_not_abort_the_book(self):
        class BadOne(FakeSpeech):
            def synth(self, text, voice, opts, cred):
                if text == "bb":
                    raise RuntimeError("no key")
                return FakeSpeech.synth(self, text, voice, opts, cred)

        jid = jobs.render_book(self.conn, self.storage, BadOne(), "u1", self.bid, voice="v1")
        j = jobs.job(self.conn, jid)
        self.assertEqual(j["status"], "error")
        self.assertIn("no key", j["error"])
        rows = {r["idx"]: r for r in library.chapters(self.conn, self.bid)}
        self.assertTrue(rows[0]["audio_ref"], "chapter 0 still renders")
        self.assertIsNone(rows[1]["audio_ref"])
        self.assertTrue(rows[2]["audio_ref"], "chapter 2 renders though 1 failed")

    def test_a_failed_chapter_leaves_a_traceback_on_stderr(self):
        """The job text is all the reader gets; the operator needs the trace."""
        class BadOne(FakeSpeech):
            def synth(self, text, voice, opts, cred):
                if text == "bb":
                    raise RuntimeError("no key")
                return FakeSpeech.synth(self, text, voice, opts, cred)

        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            jid = jobs.render_book(self.conn, self.storage, BadOne(), "u1", self.bid,
                                   voice="v1")
        logged = err.getvalue()
        self.assertIn("Traceback (most recent call last)", logged)
        self.assertIn("RuntimeError: no key", logged)
        self.assertIn(jid, logged)
        self.assertIn("chapter 1", logged)
        # the user-facing text is unchanged: no traceback, no job id in it
        j = jobs.job(self.conn, jid)
        self.assertIn("1 chapter(s) failed after retries (ch 2): RuntimeError: no key.",
                      j["error"])
        self.assertNotIn("Traceback", j["error"])

    def test_cancel_stops_a_running_render(self):
        started = threading.Event()
        release = threading.Event()

        class Slow(FakeSpeech):
            def synth(self, text, voice, opts, cred):
                started.set()
                release.wait(5)
                return FakeSpeech.synth(self, text, voice, opts, cred)

        jid = jobs.start_job(self.conn, "u1", self.bid, "fake", "v1", "", total=3,
                             status="queued")

        def run():
            c = connect(self.dbpath)
            try:
                jobs.render_book(c, self.storage, Slow(), "u1", self.bid,
                                 voice="v1", job_id=jid)
            finally:
                c.close()

        t = threading.Thread(target=run, daemon=True)
        t.start()
        self.assertTrue(started.wait(5), "render never reached synth")
        jobs.request_cancel(jid)
        release.set()
        t.join(5)
        j = jobs.job(connect(self.dbpath), jid)
        self.assertEqual(j["status"], "cancelled")
        self.assertIn("cancel", j["error"].lower())

    def test_cancelling_a_job_not_run_here_leaves_no_registry_entry(self):
        # A render job in its own process never releases a token in this one, so
        # a cancel for it must not park one.
        before = dict(jobs._CANCELS)
        jobs.request_cancel("job-in-another-process")
        self.assertEqual(jobs._CANCELS, before)
        self.assertFalse(jobs.is_cancelled("job-in-another-process"))

    def test_a_finished_render_leaves_no_registry_entry(self):
        jid = jobs.start_job(self.conn, "u1", self.bid, "fake", "v1", "", total=3,
                             status="queued")
        jobs.render_book(self.conn, self.storage, FakeSpeech(), "u1", self.bid,
                         voice="v1", job_id=jid)
        self.assertNotIn(jid, jobs._CANCELS)

    def test_a_cancel_before_the_worker_starts_still_stops_it(self):
        jid = jobs.start_job(self.conn, "u1", self.bid, "fake", "v1", "", total=3,
                             status="queued")
        jobs.request_cancel(jid)            # no token yet: a no-op
        self.conn.execute("UPDATE jobs SET status='cancelled' WHERE id=?", (jid,))
        self.conn.commit()
        jobs.render_book(self.conn, self.storage, FakeSpeech(), "u1", self.bid,
                         voice="v1", job_id=jid)
        self.assertEqual(jobs.job(self.conn, jid)["status"], "cancelled")
        self.assertNotIn(jid, jobs._CANCELS)

    def test_start_job_can_be_queued(self):
        jid = jobs.start_job(self.conn, "u1", self.bid, "fake", "v1", "", total=3,
                             status="queued")
        self.assertEqual(jobs.job(self.conn, jid)["status"], "queued")
        self.assertEqual(jobs.sweep_stale(self.conn), 1)
        self.assertEqual(jobs.job(self.conn, jid)["status"], "stalled")


if __name__ == "__main__":
    unittest.main()

class ReservedWordColumns(unittest.TestCase):
    """MySQL reserves the word `key`; the render-cache column must be quoted so
    the dialect stays valid once FIRESIDE_DB_TYPE=mysql."""

    class _Spy:
        def __init__(self, real):
            self._real = real
            self.sql = []

        def execute(self, sql, *args):
            self.sql.append(sql)
            return self._real.execute(sql, *args)

        def commit(self):
            return self._real.commit()

    def test_render_cache_quotes_key(self):
        tmp = tempfile.mkdtemp(prefix="fireside-jobs-")
        storage = LocalBackend(tmp + "/blobs")
        real = connect(":memory:")
        library.create_user(real, "u1")
        bid = library.add_book(real, storage, "u1", _book(("aa",)))
        spy = self._Spy(real)
        jobs.render_book(spy, storage, FakeSpeech(), "u1", bid, voice="v1")
        hits = [s for s in spy.sql if "render_cache" in s.lower()]
        self.assertTrue(hits, "render cache was never touched")
        for sql in hits:
            low = sql.lower()
            self.assertNotIn(" key=", low)
            self.assertNotIn("(key", low)
            self.assertIn("`key`", low)


class TestEstimateAndResume(unittest.TestCase):
    """Pre-convert estimate, crash recovery, and resume-without-redo."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="fireside-est-")
        self.storage = LocalBackend(self.tmp + "/blobs")
        self.conn = connect(":memory:")
        library.create_user(self.conn, "u1")
        self.bid = library.add_book(self.conn, self.storage, "u1",
                                    _book(("aa", "bb", "cc")))
        self.speech = FakeSpeech()

    def test_estimate_scales_with_chars_and_provider(self):
        e = jobs.estimate(16000, "azure")
        self.assertEqual(e["chars"], 16000)
        self.assertAlmostEqual(e["audio_seconds"], 1000.0)
        self.assertAlmostEqual(e["audio_bytes"], 16000000.0)
        self.assertAlmostEqual(e["synth_seconds"], 80.0)     # 16000 / 200
        slow = jobs.estimate(16000, "local")
        self.assertGreater(slow["synth_seconds"], e["synth_seconds"])
        self.assertEqual(jobs.estimate(0, "azure")["audio_bytes"], 0)

    def test_sweep_marks_running_stalled(self):
        jid = jobs.start_job(self.conn, "u1", self.bid, "fake", "v1", "", total=3)
        self.assertEqual(jobs.job(self.conn, jid)["status"], "running")
        n = jobs.sweep_stale(self.conn)
        self.assertEqual(n, 1)
        j = jobs.job(self.conn, jid)
        self.assertEqual(j["status"], "stalled")
        self.assertIn("interrupted", j["error"])

    def test_resume_state_counts_done_chapters(self):
        jobs.render_book(self.conn, self.storage, self.speech, "u1", self.bid,
                         voice="v1", only=[0, 1])
        have, chars = jobs._resume_state(self.conn, self.bid, [0, 1, 2],
                                         "fake", "v1", "", 1.0)
        self.assertEqual(have, {0, 1})
        self.assertGreater(chars, 0)

    def test_resume_skips_done_even_without_cache(self):
        jobs.render_book(self.conn, self.storage, self.speech, "u1", self.bid,
                         voice="v1", only=[0, 1])
        # drop the global cache: only the renditions table still says 0 and 1
        # are done. Resume must still skip them, not synthesize again.
        self.conn.execute("DELETE FROM render_cache")
        self.conn.commit()
        calls = self.speech.calls
        jid = jobs.render_book(self.conn, self.storage, self.speech, "u1",
                               self.bid, voice="v1")
        j = jobs.job(self.conn, jid)
        self.assertEqual(j["status"], "done")
        self.assertEqual(j["current"], 3)
        self.assertEqual(self.speech.calls, calls + 1,
                         "only the missing chapter synthesizes")
        rows = library.chapters(self.conn, self.bid)
        self.assertTrue(all(r["audio_ref"] for r in rows))


class TestNoOneIsDrivingIt(unittest.TestCase):
    """A row that says 'running' with no worker behind it is a frozen bar.

    On 2026-12-13 Cat's book sat at 82 of 89 for ten and a half hours this way:
    the hosted render job's replica was stopped at its timeout and nothing wrote
    the row's status. These are the three ways it now gets closed.
    """

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="fireside-orphan-")
        self.storage = LocalBackend(self.tmp + "/blobs")
        self.conn = connect(":memory:")
        library.create_user(self.conn, "u1")
        self.bid = library.add_book(self.conn, self.storage, "u1", _book())

    def _running(self, worker="request"):
        jid = jobs.start_job(self.conn, "u1", self.bid, "fake", "v1", "",
                             total=3, worker=worker)
        self.conn.execute("UPDATE jobs SET updated_at='2000-01-01T00:00:00Z'"
                          " WHERE id=?", (jid,))
        self.conn.commit()
        return jid

    def test_reap_closes_a_request_row_no_worker_owns(self):
        jid = self._running()
        self.assertEqual(jobs.reap_orphans(self.conn, stale_seconds=60), 1)
        j = jobs.job(self.conn, jid)
        self.assertEqual(j["status"], "stalled")
        self.assertIn("run the convert again", j["error"])

    def test_reap_spares_a_row_this_process_is_driving(self):
        jid = self._running()
        jobs._live_mark(jid)
        try:
            self.assertEqual(jobs.reap_orphans(self.conn, stale_seconds=60), 0)
            self.assertEqual(jobs.job(self.conn, jid)["status"], "running")
        finally:
            jobs._live_clear(jid)

    def test_reap_leaves_the_hosted_workers_row_alone(self):
        # its heartbeat lives in another container; this process cannot judge it
        jid = self._running(worker="worker")
        self.assertEqual(jobs.reap_orphans(self.conn, stale_seconds=60), 0)
        self.assertEqual(jobs.job(self.conn, jid)["status"], "running")

    def test_a_stopped_worker_hands_its_row_back_to_the_queue(self):
        jid = self._running(worker="worker")
        jobs.requeue_worker(self.conn, jid)
        j = jobs.job(self.conn, jid)
        self.assertEqual(j["status"], "queued")
        self.assertEqual(j["worker"], "worker")

    def test_a_cancelled_row_is_not_requeued(self):
        jid = self._running(worker="worker")
        self.conn.execute("UPDATE jobs SET status='cancelled' WHERE id=?", (jid,))
        self.conn.commit()
        jobs.requeue_worker(self.conn, jid)
        self.assertEqual(jobs.job(self.conn, jid)["status"], "cancelled")

    def test_a_wedged_render_is_named_by_its_silence(self):
        jid = "wedged"
        jobs._live_mark(jid)
        try:
            hits = jobs.wedged_jobs(now=time.monotonic() + jobs.ORPHAN_SECONDS + 5)
            self.assertIn(jid, hits)
            self.assertGreater(hits[jid], jobs.ORPHAN_SECONDS)
        finally:
            jobs._live_clear(jid)
