"""Job status, progress, chapter text and audio.

A mixin of host.app.App: its methods are the handlers the route tables name,
moved here verbatim so no one file holds the whole server. They use the App's
own state (self.conn, self.host, ...) and each other through self.
"""

import re
import urllib.parse

from host import db, dividers, jobs, library, pron, reading


def _safe_name(name):
    """A filename, not a path: strip what a filesystem or a header refuses."""
    n = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', " ", name or "")
    n = " ".join(n.split())
    return n[:120].strip(" .")


def _chapter_disposition(name, idx):
    """The name a saved chapter carries.

    `inline`, because the player still streams this bytes-by-bytes and must not
    be forced into a save dialog; the filename rides along for the times a
    reader does save or share it. filename* carries the real (possibly
    non-ASCII) name; filename= is the ASCII fallback every client understands.
    """
    base = _safe_name(name) or "fireside"
    fn = "%s - chapter %02d.mp3" % (base, int(idx) + 1)
    ascii_fn = fn.encode("ascii", "replace").decode("ascii").replace("?", "_")
    return "inline; filename=\"%s\"; filename*=UTF-8''%s" % (
        ascii_fn.replace('"', "'"), urllib.parse.quote(fn))


class JobRoutes:
    def job(self, q, body):
        j = self._own_job(self._uid(q, body), q.get("id", ""))
        return (200, j) if j else (404, {"error": "no job"})

    def jobs_list(self, q, body):
        """This user's recent conversions, newest first, so the client can show
        a queued or running one and let the reader cancel it after a reload."""
        uid = self._uid(q, body)
        # Before the page reads the list: a row no worker is driving is closed
        # here, so the reader sees "stopped" rather than a bar that never moves.
        jobs.reap_orphans(self.conn)
        return 200, {"jobs": jobs.list_for(self.conn, uid, limit=20)}

    def cancel_job(self, q, body):
        """Stop a queued or running render. The row is marked at once so the
        page sees it, and the worker is signalled so it unwinds before its next
        chapter. A job that already finished is reported, not restarted."""
        uid = self._uid(q, body)
        jid = body.get("job") or q.get("job") or q.get("id") or ""
        j = self._own_job(uid, jid)
        if not j:
            return 404, {"error": "no job"}
        if j["status"] in ("done", "error", "cancelled"):
            return 200, {"cancel": False, "job": j, "reason": j["status"]}
        # The row first, then the signal: a worker that has not parked its token
        # yet reads the row, and one that has gets the signal.
        self.conn.execute(
            "UPDATE jobs SET status='cancelled',error=?,updated_at=? WHERE id=?",
            ("cancelled by user", db.now(), jid))
        self.conn.commit()
        jobs.request_cancel(jid)
        return 200, {"cancel": True, "job": jobs.job(self.conn, jid)}

    def estimate(self, q, body):
        """Pre-convert time and disk, before the user commits to a long job."""
        book_id = q.get("book", "")
        if not self._own_book(self._uid(q, body), book_id):
            return 404, {"error": "no such book"}
        provider = q.get("provider", "")
        rows = library.chapters(self.conn, book_id)
        idxs = [c["idx"] for c in rows]
        only = q.get("chapters")
        if only:
            sel = set()
            for x in str(only).split(","):
                x = x.strip()
                if x:
                    try:
                        sel.add(int(x))
                    except ValueError:
                        pass
            idxs = [i for i in idxs if i in sel]
        chars = sum((c["chars"] or 0) for c in rows if c["idx"] in set(idxs))
        return 200, jobs.estimate(chars, provider)

    def progress(self, q, body):
        book_id = q.get("book", "")
        if not self._own_book(self._uid(q, body), book_id):
            return 404, {"error": "no such book"}
        ch = library.chapters(self.conn, book_id)
        rends = {}
        for r in library.renditions(self.conn, book_id):
            rends.setdefault(r["idx"], []).append({
                "provider": r["provider"], "voice": r["voice"],
                "voice_label": r["voice_label"], "model": r["model"],
                "audio_ref": r["audio_ref"], "audio_bytes": r["audio_bytes"]})
        return 200, {"book": self._book_payload(book_id),
                     "chapters": [
            {"idx": c["idx"], "title": c["title"], "chars": c["chars"],
             "rendered": bool(c["audio_ref"]),
             "audio_ref": c["audio_ref"], "audio_bytes": c["audio_bytes"],
             "provider": c["provider"], "voice": c["voice"], "model": c["model"],
             "renditions": rends.get(c["idx"], [])}
            for c in ch]}

    def text(self, q, body):
        """The chapter's text, for the now-playing page. Not the audio path."""
        if not self._own_book(self._uid(q, body), q.get("book", "")):
            return 404, {"error": "no such book"}
        try:
            idx = int(q["idx"])
            t = library.chapter_text(self.conn, self.storage, q["book"], idx)
        except (KeyError, ValueError):
            return 404, {"error": "no chapter"}
        rows = [c for c in library.chapters(self.conn, q["book"]) if c["idx"] == idx]
        # Reading blocks: the same text cut into sentences, each weighted by how
        # long the voice takes to say it, so the player can mark the one it is
        # speaking. Weights use the pronounced text, because that is what was
        # recorded. A client that does not know this field renders `text`.
        uid = self._uid(q, body)
        rules = pron.load(self.conn, uid) if uid else []
        # A scene break is blanked before the engine hears it, so it weighs
        # nothing here either; `locate` then skips it instead of holding
        # the highlight on a line nobody will ever hear.
        blocks = reading.sentences(
            t, weigh=lambda s: len(dividers.speakable(pron.spoken(s, rules))))
        return 200, {"text": t, "title": rows[0]["title"] if rows else "",
                     "sentences": blocks}

    def chapter(self, q, body):
        idx = int(q["idx"])
        book_id = q["book"]
        uid = self._uid(q, body)
        if not self._own_book(uid, book_id):
            return 404, {"error": "no such book"}
        # The bytes carry the name the reader sees. A saved chapter should land
        # as "Anne McCaffrey - Dragonflight - chapter 01.mp3" and not as
        # "chapter.mp3" or the raw stored title, which is the one thing a
        # naming pattern must also reach. Chris, 12-12: "if they download, the file
        # is named correctly".
        disp = _chapter_disposition(library.shelf_name(self.conn, book_id, uid), idx)
        voice = q.get("voice") or ""
        provider = q.get("provider") or ""
        model = q.get("model") or ""
        speed = q.get("speed") or ""
        if voice or provider:
            # a named voice: serve that rendition, and say so if it is not there
            r = library.rendition(self.conn, book_id, idx, provider, voice, model,
                                  speed=speed)
            if not r:
                return 409, {"error": "not rendered in that voice"}
            data = self.storage.get(r["audio_ref"])
            return 200, {"_raw": data, "_mime": "audio/mpeg", "bytes": len(data),
                         "checksum": r["audio_ref"], "_disposition": disp}
        rows = [r for r in library.chapters(self.conn, book_id) if r["idx"] == idx]
        if not rows:
            return 404, {"error": "no chapter"}
        r = rows[0]
        if not r["audio_ref"]:
            return 409, {"error": "not rendered"}
        data = self.storage.get(r["audio_ref"])
        return 200, {"_raw": data, "_mime": "audio/mpeg", "bytes": len(data),
                     "checksum": r["audio_ref"], "_disposition": disp}
