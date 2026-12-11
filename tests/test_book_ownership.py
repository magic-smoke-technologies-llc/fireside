"""A book id or a job id is not a permission.

Every route that acts on one book (render it, read its text, stream its audio,
change or fetch its cover, look up its details) or on one job (status, cancel)
used to trust the id it was handed. On a hosted box that let one signed-in
account render into another's book on its own money, read its chapters, and
replace its cover. Each case below is the same three questions: the owner gets
in, another account is refused as if the book did not exist, and the book is
exactly as it was.

The hosted cases set require_auth and pass the caller as q["_user"], which is
how the dispatch layer hands a signed-in request to a handler. The open-mode
cases pin what --open keeps: identity there is whatever the caller says, so an
anonymous caller is the box's own user, but a caller who names someone else is
still that someone else.
"""

import base64
import time
import unittest

from host import jobs, library
from tests.test_app_branches import Base

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16


def me(uid):
    return {"_user": uid}


class HostedBookOwnership(Base):
    def setUp(self):
        super().setUp()
        self.app.require_auth = True
        s, imp = self.app.import_book(me("u1"), {"kind": "upload",
                                                 "filename": "x.epub"})
        self.assertEqual(s, 200, imp)
        self.bid = imp["book_id"]
        self.app._cover_by_isbn = lambda isbn: (PNG, "image/png")
        self.app._details_by_isbn = lambda isbn: {
            "author": "Somebody Else", "publisher": "P", "title": "Other"}

    # ---- helpers -------------------------------------------------------
    def _snapshot(self):
        """Everything a non-owner's request could have changed on the book."""
        b = library.get_book(self.conn, self.bid)
        ch = [(c["idx"], c["audio_ref"]) for c in
              library.chapters(self.conn, self.bid)]
        js = self.conn.execute("SELECT COUNT(*) n FROM jobs WHERE book_id=?",
                               (self.bid,)).fetchone()["n"]
        return (b["title"], b["author"], b["cover"], b.get("isbn"), ch, js)

    def _render_as_owner(self):
        s, out = self.app.render(me("u1"), {"book": self.bid, "provider": "muted",
                                            "voice": "x"})
        self.assertEqual(s, 200, out)
        end = time.time() + 10
        while time.time() < end:
            j = jobs.job(self.conn, out["job_id"])
            if j["status"] in ("done", "error", "cancelled"):
                return out["job_id"]
            time.sleep(0.05)
        self.fail("render did not finish")

    def _refused(self, status_out):
        s, out = status_out
        self.assertEqual(s, 404, out)
        return out

    # ---- render: the caller is charged, the owner's book gets the audio --
    def test_render_refuses_another_accounts_book(self):
        before = self._snapshot()
        self._refused(self.app.render(me("u2"), {"book": self.bid,
                                                 "provider": "sale", "voice": "v"}))
        self.assertEqual(self._snapshot(), before)
        self.assertEqual(jobs.list_for(self.conn, "u2"), [])
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) n FROM reservations WHERE user_id='u2'"
        ).fetchone()["n"], 0)

    def test_render_lets_the_owner_in(self):
        jid = self._render_as_owner()
        self.assertEqual(jobs.job(self.conn, jid)["user_id"], "u1")

    # ---- reading the book --------------------------------------------
    def test_chapter_audio(self):
        self._render_as_owner()
        s, out = self.app.chapter(dict(me("u1"), book=self.bid, idx="0"), {})
        self.assertEqual(s, 200, out)
        out = self._refused(self.app.chapter(dict(me("u2"), book=self.bid, idx="0"), {}))
        self.assertNotIn("_raw", out)

    def test_chapter_text(self):
        s, out = self.app.text(dict(me("u1"), book=self.bid, idx="0"), {})
        self.assertEqual(s, 200, out)
        out = self._refused(self.app.text(dict(me("u2"), book=self.bid, idx="0"), {}))
        self.assertNotIn("text", out)

    def test_progress(self):
        s, out = self.app.progress(dict(me("u1"), book=self.bid), {})
        self.assertEqual(s, 200, out)
        self.assertEqual(out["book"]["title"], "T")
        out = self._refused(self.app.progress(dict(me("u2"), book=self.bid), {}))
        self.assertNotIn("chapters", out)

    def test_estimate(self):
        s, out = self.app.estimate(dict(me("u1"), book=self.bid, provider="muted"), {})
        self.assertEqual(s, 200, out)
        self.assertGreater(out["chars"], 0)
        self._refused(self.app.estimate(dict(me("u2"), book=self.bid,
                                             provider="muted"), {}))

    # ---- covers and details -------------------------------------------
    def test_cover_get(self):
        library.set_cover(self.conn, self.app.storage, self.bid, PNG, "image/png")
        s, out = self.app.cover_get(dict(me("u1"), book=self.bid), {})
        self.assertEqual(s, 200)
        out = self._refused(self.app.cover_get(dict(me("u2"), book=self.bid), {}))
        self.assertNotIn("_raw", out)

    def test_put_cover(self):
        img = base64.b64encode(PNG).decode()
        before = self._snapshot()
        self._refused(self.app.put_cover(me("u2"), {"book": self.bid,
                                                    "data_b64": img}))
        self.assertEqual(self._snapshot(), before)
        s, out = self.app.put_cover(me("u1"), {"book": self.bid, "data_b64": img,
                                               "mime": "image/png"})
        self.assertEqual(s, 200, out)
        self.assertTrue(out["cover"])

    def test_clear_cover(self):
        library.set_cover(self.conn, self.app.storage, self.bid, PNG, "image/png")
        before = self._snapshot()
        self._refused(self.app.clear_cover(me("u2"), {"book": self.bid}))
        self.assertEqual(self._snapshot(), before)
        self.assertTrue(before[2])
        s, out = self.app.clear_cover(me("u1"), {"book": self.bid})
        self.assertEqual(s, 200, out)
        self.assertFalse(library.get_book(self.conn, self.bid)["cover"])

    def test_cover_auto(self):
        before = self._snapshot()
        self._refused(self.app.cover_auto(me("u2"), {"book": self.bid,
                                                     "isbn": "9780306406157"}))
        self.assertEqual(self._snapshot(), before)
        s, out = self.app.cover_auto(me("u1"), {"book": self.bid,
                                                "isbn": "9780306406157"})
        self.assertEqual(s, 200, out)

    def test_fetch_details(self):
        before = self._snapshot()
        self._refused(self.app.fetch_details(me("u2"), {"book": self.bid,
                                                        "isbn": "9780306406157"}))
        self.assertEqual(self._snapshot(), before)
        s, out = self.app.fetch_details(me("u1"), {"book": self.bid,
                                                   "isbn": "9780306406157"})
        self.assertEqual(s, 200, out)
        self.assertEqual(out["book"]["author"], "Somebody Else")

    # ---- the body cannot name a different owner on a hosted box --------
    def test_a_body_user_does_not_override_the_session(self):
        self._refused(self.app.progress(dict(me("u2"), book=self.bid, user="u1"),
                                        {"user": "u1"}))

    # ---- an admin reads accounts, not other people's books -------------
    def test_an_admin_is_not_the_books_owner(self):
        self._refused(self.app.progress(dict(me("admin"), book=self.bid), {}))
        self._refused(self.app.render(me("admin"), {"book": self.bid,
                                                    "provider": "muted", "voice": "x"}))


class HostedJobOwnership(Base):
    def setUp(self):
        super().setUp()
        self.app.require_auth = True
        for jid, user, status in (("j1", "u1", "done"), ("j2", "u1", "running")):
            self.conn.execute(
                "INSERT INTO jobs(id,user_id,book_id,provider,voice,status,current,total,"
                "created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
                (jid, user, "b", "fake", "v", status, 0, 1, "t", "t"))
        self.conn.commit()

    def test_job_status(self):
        s, out = self.app.job(dict(me("u1"), id="j1"), {})
        self.assertEqual(s, 200, out)
        s, out = self.app.job(dict(me("u2"), id="j1"), {})
        self.assertEqual(s, 404, out)
        self.assertNotIn("user_id", out)

    def test_an_admin_may_see_and_stop_any_job(self):
        # the cancel route already let an admin stop a runaway job; status is
        # the read half of that, so it follows the same rule.
        s, _ = self.app.job(dict(me("admin"), id="j1"), {})
        self.assertEqual(s, 200)
        s, out = self.app.cancel_job(me("admin"), {"job": "j2"})
        self.assertEqual(s, 200, out)
        self.assertTrue(out["cancel"])

    def test_cancel_refuses_another_accounts_job(self):
        s, out = self.app.cancel_job(me("u2"), {"job": "j2"})
        self.assertEqual(s, 404, out)
        self.assertEqual(jobs.job(self.conn, "j2")["status"], "running")


class OpenModeOwnership(Base):
    """--open: nobody signs in, so the caller is whoever it says it is."""

    def setUp(self):
        super().setUp()
        self.assertFalse(self.app.require_auth)
        self.bid = self.import_book("u1")

    def test_an_anonymous_caller_is_the_boxs_own_user(self):
        # the page in open mode asks for audio, text and covers without naming
        # anyone; refusing it would break the single-user box and protect
        # nothing, since any caller there may name any user.
        s, _ = self.app.progress({"book": self.bid}, {})
        self.assertEqual(s, 200)
        s, _ = self.app.text({"book": self.bid, "idx": "0"}, {})
        self.assertEqual(s, 200)

    def test_a_named_caller_is_held_to_that_name(self):
        s, _ = self.app.progress({"book": self.bid, "user": "u2"}, {})
        self.assertEqual(s, 404)
        s, _ = self.app.clear_cover({}, {"user": "u2", "book": self.bid})
        self.assertEqual(s, 404)


if __name__ == "__main__":
    unittest.main()
