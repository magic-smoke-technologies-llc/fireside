"""The render job pipeline: book text -> per-chapter audio behind refs.

A render is per (chapter text, provider, voice, model, speed). The cache is
global on the server's storage layer, so the same chapter text spoken by the
same voice is one render no matter which user or which book asked for it. The
job row carries progress; the client knows nothing about the pipeline.
"""

import os
import sys
import threading
import traceback
import time
import json
import uuid

from host import accounting, chunks, disambig, dividers, library, pron
from host.db import now


# ---- what a render costs, before committing to it --------------------------
# Rough factors, corrected against measured renders (1.86M chars ~= 31h of
# audio, ~1.7GB, ~10h to synthesize on the CPU engine). The point is the right
# order of magnitude before a job measured in hours, not a promise. Correct
# these when a real render disagrees.
CHARS_PER_AUDIO_SEC = 16.0      # ~1000 chars/min of speech audio
AUDIO_BYTES_PER_SEC = 16000.0   # ~128 kbps mp3
DEFAULT_CHARS_PER_SEC = 60.0    # synth wall-clock when the provider is unknown
PROVIDER_CHARS_PER_SEC = {
    "azure": 200.0, "minimax": 120.0, "openai": 200.0, "local": 48.0,
}

# One render at a time: the CPU engine pegs the box, and two at once makes the
# whole tower unresponsive. A second job waits its turn instead of fighting.
_RENDER_LOCK = threading.Lock()


# ---- retry: one dropped request is not a dead book ------------------------
# A speech server can drop a single request (a 429, a reset socket, a cold
# GPU). That is transient, so a chunk is retried with backoff before it counts
# as a failure, and one failed chapter no longer aborts the rest of the book.
SYNTH_ATTEMPTS = int(os.environ.get("FIRESIDE_SYNTH_ATTEMPTS", "4") or 4)
SYNTH_BACKOFF = float(os.environ.get("FIRESIDE_SYNTH_BACKOFF", "1.5") or 1.5)


class Cancelled(Exception):
    """The user asked this render to stop; the worker unwinds quietly."""


# A running render parks a threading.Event under its job id, so a cancel that
# arrives on the request thread reaches the worker without a DB round trip on
# every chunk. The registry is process-local: a restart clears it, and any job
# still marked active at boot is swept to stalled and resumed by hand.
_CANCELS = {}
_CANCELS_LOCK = threading.Lock()


def cancel_token(job_id):
    with _CANCELS_LOCK:
        ev = _CANCELS.get(job_id)
        if ev is None:
            ev = threading.Event()
            _CANCELS[job_id] = ev
        return ev


def request_cancel(job_id):
    """Mark a job for cancellation. The worker stops before its next chunk.

    Only a token a render in this process already parked is set. A job running
    in its own process (host.renderjob) reads its flag from the row and never
    calls release_cancel here, so creating an entry for it would leave one
    behind for every such cancel, for the life of the process. A job that has
    not parked its token yet is covered by the status check in _render_book,
    which runs after it parks one.
    """
    with _CANCELS_LOCK:
        ev = _CANCELS.get(job_id)
    if ev is not None:
        ev.set()


def is_cancelled(job_id):
    with _CANCELS_LOCK:
        ev = _CANCELS.get(job_id)
    return bool(ev is not None and ev.is_set())


def release_cancel(job_id):
    with _CANCELS_LOCK:
        _CANCELS.pop(job_id, None)


# ---- a renderer that stops moving is not a renderer ------------------------
# A row that says 'running' while no thread here is driving it blocks its book
# and reads as progress that never comes. Cat's book sat at 82 of 89 for ten
# and a half hours on 2026-12-13 that way: the row was stale, the process was
# healthy, and every later convert queued behind a worker that would never
# finish. A live renderer now beats here at every request chunk; anything that
# stops beating is either reaped (a dead thread) or restarted (a hung one, which
# Python cannot interrupt). One 834k-character chapter is why the beat is per
# chunk, not per chapter: that chapter alone can take an hour.
_LIVE = {}                       # job id -> time.monotonic() of its last beat
_LIVE_LOCK = threading.Lock()
_WATCHER = None
ORPHAN_SECONDS = int(os.environ.get("FIRESIDE_ORPHAN_SECONDS", "600") or 600)


def _beat(job_id):
    with _LIVE_LOCK:
        _LIVE[job_id] = time.monotonic()


def live_jobs():
    with _LIVE_LOCK:
        return set(_LIVE)


def _live_mark(job_id):
    _beat(job_id)


def _live_clear(job_id):
    with _LIVE_LOCK:
        _LIVE.pop(job_id, None)


def wedged_jobs(now=None):
    """{job id: seconds quiet} for renderers in this process that stopped beating."""
    t = time.monotonic() if now is None else now
    with _LIVE_LOCK:
        return {j: t - b for j, b in _LIVE.items() if t - b > ORPHAN_SECONDS}


def _watch(interval=30):
    while True:
        time.sleep(interval)
        hits = wedged_jobs()
        if not hits:
            continue
        for jid, age in sorted(hits.items(), key=lambda kv: -kv[1]):
            sys.stderr.write("fireside: render %s has not moved in %d s: "
                             "dumping every thread and restarting\n" % (jid, age))
        sys.stderr.flush()
        try:
            import faulthandler
            faulthandler.dump_traceback()
        except Exception:
            pass
        # A thread stuck in a blocking read cannot be cancelled, so the honest
        # recovery is a clean process exit: the platform restarts the replica
        # and the boot sweep marks the row stalled with its converted chapters
        # kept, which is exactly what a manual restart did by hand.
        os._exit(1)


def start_watchdog():
    """Start the beat watchdog once per process. The server calls it at boot."""
    global _WATCHER
    with _LIVE_LOCK:
        if _WATCHER is not None:
            return
        _WATCHER = threading.Thread(target=_watch, name="fireside-render-watchdog",
                                    daemon=True)
    _WATCHER.start()


def reap_orphans(conn, stale_seconds=None):
    """Mark running rows this process is not driving as stalled.

    Covers the quiet death: a worker whose thread ended (a connection that
    raised inside the failure path, a killed thread) without writing a status.
    A row whose heartbeat has stopped and that no live renderer owns cannot be
    doing anything, so the reader gets "run the convert again to resume"
    instead of a bar that never moves. The chapters already converted are kept.
    """
    window = ORPHAN_SECONDS if stale_seconds is None else int(stale_seconds)
    cutoff = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - window))
    live = sorted(live_jobs())
    msg = ("worker stopped; converted chapters are kept, run the convert again "
           "to resume")
    # A row a separate worker owns (the hosted render job) is not this
    # process's to judge: its beat lives in another container, so only a
    # request-owned row with a dead heartbeat is certainly dead here.
    sql = ("UPDATE jobs SET status='stalled',error=?,updated_at=?"
           " WHERE status='running' AND updated_at < ?"
           " AND (worker IS NULL OR worker='' OR worker='request')")
    params = [msg, now(), cutoff]
    if live:
        sql += " AND id NOT IN (%s)" % ",".join("?" * len(live))
        params.extend(live)
    cur = conn.execute(sql, tuple(params))
    conn.commit()
    return getattr(cur, "rowcount", 0) or 0


class VoiceServerUnavailable(RuntimeError):
    """The speech server was not there when we knocked.

    A local engine (Kokoro on a tower) goes away while it restarts, and a
    tunnel in front of it drops the connection for a few seconds. The raw
    traceback for that is `<urlopen error [Errno 111] Connection refused>`,
    which tells a reader nothing. This says what happened and what to do.
    """

_CONNECTION_WAITS = (3.0, 8.0, 15.0)   # a restart takes seconds, not 1.5


def _is_connection_loss(e):
    """A refused/reset/dropped connection, as opposed to a bad request."""
    seen = []
    cur = e
    for _ in range(4):
        if cur is None:
            break
        seen.append(cur)
        cur = getattr(cur, "reason", None) or getattr(cur, "__cause__", None)
    text = " ".join(str(x).lower() for x in seen)
    return ("connection refused" in text or "connection reset" in text
            or "errno 111" in text or "errno 104" in text
            or "remote end closed" in text)


def _synth(speech, text, voice, opts, cred, attempts=None, backoff=None,
           should_stop=None, sleep=time.sleep):
    """Speak one chunk, retrying a dropped request with exponential backoff.

    `should_stop` is polled between attempts so a cancel ends the loop instead
    of waiting out the backoff. On the last failure the original exception is
    re-raised, and the caller decides whether to skip the chapter or stop.
    """
    attempts = SYNTH_ATTEMPTS if attempts is None else attempts
    backoff = SYNTH_BACKOFF if backoff is None else backoff
    attempts = max(1, int(attempts))
    last = None
    waits = []
    for n in range(attempts):
        if should_stop and should_stop():
            raise Cancelled()
        try:
            return speech.synth(text, voice, opts, cred)
        except Exception as e:
            last = e
            if n < attempts - 1:
                if should_stop and should_stop():
                    raise Cancelled()
                if _is_connection_loss(e):
                    # the server is down or restarting: give it real seconds
                    waits.append(_CONNECTION_WAITS[min(n, len(_CONNECTION_WAITS) - 1)])
                else:
                    waits.append(max(0.0, backoff) * (2 ** n))
                sleep(waits[-1])
    if _is_connection_loss(last):
        raise VoiceServerUnavailable(
            "the voice server refused the connection, so it was down or "
            "restarting; check the connection is answering, then convert again") from last
    raise last


def synth_rate(provider):
    return PROVIDER_CHARS_PER_SEC.get(provider or "", DEFAULT_CHARS_PER_SEC)


def estimate(chars, provider=""):
    """Estimated time and disk for rendering `chars`, before the user commits."""
    chars = int(chars or 0)
    audio_s = chars / CHARS_PER_AUDIO_SEC
    return {
        "chars": chars,
        "audio_seconds": audio_s,
        "audio_bytes": int(audio_s * AUDIO_BYTES_PER_SEC),
        "synth_seconds": chars / synth_rate(provider),
        "chars_per_sec": synth_rate(provider),
    }


def set_worker(conn, job_id, worker):
    """Record who owns the run, so a boot can tell a dead thread from a live one."""
    conn.execute("UPDATE jobs SET worker=?,updated_at=? WHERE id=?",
                 (worker or "", now(), job_id))
    conn.commit()


def requeue_worker(conn, job_id):
    """Hand a running row back to the queue, keeping everything it made.

    The platform stops a Container Apps Job replica with SIGTERM when the
    execution's timeout is up. A run that is simply killed leaves its row
    'running' with nothing behind it, and no client ever moves again from
    there: that is the ten-hour freeze Cat's book sat in on 2026-12-13. The
    worker calls this before it exits, so the next execution resumes at the
    first chapter that is not done. Only a row this worker still owns moves;
    a row the reader cancelled in the meantime stays cancelled.
    """
    conn.execute("UPDATE jobs SET status='queued',worker='worker',updated_at=?"
                 " WHERE id=? AND status='running' AND worker='worker'",
                 (now(), job_id))
    conn.commit()


def sweep_stale(conn, stale_seconds=0, worker=None):
    """Close out jobs whose worker is gone.

    `worker` narrows the sweep to one kind of owner. A boot can only prove that
    a *request* thread died with the process: a worker started outside it (a
    Container Apps Job, a detached local process) may still be running while a
    new replica boots, and sweeping it would throw away a live render. Callers
    sweep request rows with a zero window and worker rows with a long one.

    A swept run will never settle, and resuming it reserves afresh, so the hold
    it took on the reader's credit is given back here. Rows are stalled one at
    a time with the sweep's own conditions still in force, and only a row this
    sweep actually stalled has its hold released: a worker that touched its row
    between the look and the update is alive and keeps it.
    """
    ts = now()
    msg = "interrupted; converted chapters are kept, run the convert again to resume"
    where = " WHERE status IN ('running','queued')"
    args = ()
    if worker == "request":
        where += " AND (worker IS NULL OR worker='' OR worker='request')"
    elif worker:
        where += " AND worker=?"
        args = (worker,)
    if stale_seconds and stale_seconds > 0:
        cutoff = time.strftime("%Y-%m-%dT%H:%M:%SZ",
                               time.gmtime(time.time() - stale_seconds))
        where += " AND updated_at < ?"
        args += (cutoff,)
    rows = conn.execute("SELECT id, reservation_id FROM jobs" + where, args).fetchall()
    swept = 0
    for r in rows:
        cur = conn.execute(
            "UPDATE jobs SET status='stalled',error=?,updated_at=?" + where + " AND id=?",
            (msg, ts) + args + (r["id"],))
        conn.commit()
        if (getattr(cur, "rowcount", 0) or 0) != 1:
            continue                    # it moved on between the look and the update
        swept += 1
        accounting.release_unsettled(conn, r["reservation_id"] or "",
                                     "run interrupted: " + r["id"])
    return swept


def render_key(text_ref, provider, voice, model, speed, extra=""):
    return chunks.cache_key(text_ref, provider, voice, model, speed, extra)


def _chapter_row(conn, book_id, idx):
    r = conn.execute("SELECT * FROM chapters WHERE book_id=? AND idx=?",
                     (book_id, idx)).fetchone()
    if not r:
        raise KeyError("no chapter %s/%s" % (book_id, idx))
    return r


def _stop_fn(job_id, should_stop=None):
    """How a render learns it was cancelled.

    In the request process that is a threading.Event parked under the job id.
    In a render job (its own process, python3 -m host.renderjob) there is no
    such event: the flag lives in the row, so the caller passes a function that
    reads it. One seam, two sources.
    """
    if should_stop is not None:
        return should_stop
    if job_id:
        return lambda: is_cancelled(job_id)
    return None


def render_chapter(conn, storage, speech, book_id, idx, voice="", model="", speed=1.0,
                   cred=None, opts=None, voice_label="", pron_rules=None, job_id=None,
                   should_stop=None):
    """Render one chapter. Returns "cached" or "rendered".

    Pronunciation fixes are applied to the text here, before the engine sees
    it, so every engine gets them (including the local one that cannot take
    phonemes). The chapter cache key carries a tag for only the rules that
    match this chapter, so a rule elsewhere leaves this chapter's audio alone.

    When the chapter has to be built, it is built from the provider's request
    chunks and each chunk is cached on its own key. A word change that lands in
    one chunk re-synthesises just that chunk and reuses the rest, so the user
    waits for a fraction of the audio, not the whole chapter.
    """
    row = _chapter_row(conn, book_id, idx)
    text = storage.get(row["text_ref"]).decode("utf-8")
    rules = pron_rules or []
    extra = pron.cache_tag(text, rules)
    key = render_key(row["text_ref"], speech.id, voice, model, speed, extra)
    cached = conn.execute("SELECT * FROM render_cache WHERE `key`=?", (key,)).fetchone()
    if cached:
        _write_chapter_audio(conn, book_id, idx, cached, speech.id, voice, model, speed,
                             voice_label=voice_label, pron_tag=extra)
        conn.commit()
        return "cached"
    o = dict(opts or {})
    o.setdefault("speed", speed)
    o.setdefault("model", model)
    buf = bytearray()
    stop = _stop_fn(job_id, should_stop)
    for ch in chunks.split(speech, text):
        if stop and stop():
            raise Cancelled()
        ctag = pron.cache_tag(ch, rules)
        ckey = chunks.cache_key(chunks.cid(ch), speech.id, voice, model, speed, ctag)
        hit = conn.execute("SELECT * FROM render_cache WHERE `key`=?", (ckey,)).fetchone()
        if hit:
            buf += storage.get(hit["audio_ref"])
            continue
        spoken = dividers.speakable(pron.spoken(ch, rules))
        if not chunks.has_speech(spoken):
            # a scene break is not a sentence: nothing to say, nothing to ask.
            # Sending it anyway is how a strict server kills a whole chapter.
            continue
        audio = _synth(speech, spoken, voice, o, cred, should_stop=stop)
        ref = storage.put(audio.data)
        conn.execute(
            "INSERT OR REPLACE INTO render_cache"
            "(`key`,audio_ref,audio_bytes,duration_s,provider,voice,model,created_at)"
            " VALUES(?,?,?,?,?,?,?,?)",
            (ckey, ref, len(audio.data), None, speech.id, voice, model, now()))
        if job_id:
            # the job row is the image of a live worker; a long chapter that
            # beats only at its end is indistinguishable from a dead one.
            conn.execute("UPDATE jobs SET updated_at=? WHERE id=?", (now(), job_id))
            _beat(job_id)
        # commit per chunk: a chapter that fails on its last piece used to throw
        # away every chunk it had already spoken, so each retry re-synthesised
        # the whole chapter (and re-billed it, on a metered provider).
        conn.commit()
        buf += audio.data
    data = bytes(buf)
    ref = storage.put(data)
    conn.execute(
        "INSERT OR REPLACE INTO render_cache"
        "(`key`,audio_ref,audio_bytes,duration_s,provider,voice,model,created_at)"
        " VALUES(?,?,?,?,?,?,?,?)",
        (key, ref, len(data), None, speech.id, voice, model, now()))
    entry = {"audio_ref": ref, "audio_bytes": len(data), "duration_s": None}
    _write_chapter_audio(conn, book_id, idx, entry, speech.id, voice, model, speed,
                         voice_label=voice_label, pron_tag=extra)
    conn.commit()
    return "rendered"


def stale_chars(conn, storage, text, rules, split, provider, voice, model, speed):
    """How many characters a re-render actually has to synthesise.

    Walks the same chunks the renderer would, and counts only those with no
    cached audio for the current rules. `split` is the provider's chunk
    function; without one, the text is a single unit and the whole thing counts.
    """
    if not callable(split):
        return len(text or "")
    stale = 0
    for ch in split(text):
        ctag = pron.cache_tag(ch, rules)
        ckey = chunks.cache_key(chunks.cid(ch), provider, voice, model, speed, ctag)
        if conn.execute("SELECT 1 FROM render_cache WHERE `key`=?", (ckey,)).fetchone():
            continue
        stale += len(ch)
    return stale


def stale_book_chars(conn, storage, speech, book_id, idxs, rules, voice, model, speed):
    """Characters a re-render of `idxs` would actually synthesise in this voice.

    Mirrors the renderer chunk for chunk: a chapter already voiced in this exact
    (voice, model, speed, rules) contributes nothing, and a chunk already cached
    contributes nothing. A metered run holds this number before it starts and,
    measured again after, charges only the difference, so re-voicing a cached
    book costs nothing (Chris, 2026-10-21).
    """
    split = (lambda text: chunks.split(speech, text))
    total = 0
    for i in idxs:
        row = _chapter_row(conn, book_id, i)
        if not row:
            continue
        try:
            text = storage.get(row["text_ref"]).decode("utf-8")
        except Exception:
            continue
        total += stale_chars(conn, storage, text, rules, split,
                             speech.id, voice, model, speed)
    return total


def _write_chapter_audio(conn, book_id, idx, entry, provider, voice, model, speed,
                         voice_label="", pron_tag=""):
    conn.execute(
        "UPDATE chapters SET audio_ref=?,audio_bytes=?,duration_s=?,"
        "provider=?,voice=?,model=?,speed=? WHERE book_id=? AND idx=?",
        (entry["audio_ref"], entry["audio_bytes"], entry["duration_s"],
         provider, voice, model, float(speed or 1.0), book_id, idx))
    # keep every voice, not just the newest: the chapter row points at the
    # default, the renditions table is what lets the player offer a choice
    library.add_rendition(conn, book_id, idx, provider, voice, model, speed,
                          entry["audio_ref"], entry["audio_bytes"], entry["duration_s"],
                          voice_label=voice_label, pron=pron_tag)


def start_job(conn, user_id, book_id, provider, voice="", model="", total=0, kind="render",
              status="running", connection_id="", speed=1.0, worker="request",
              only=None):
    job_id = uuid.uuid4().hex
    # A selection is part of the work order, not of the request that queued it:
    # the process that runs the row may not be the process that took the click.
    only_idx = "" if only is None else json.dumps(sorted({int(i) for i in only}))
    conn.execute(
        "INSERT INTO jobs(id,user_id,book_id,kind,provider,voice,model,status,"
        "total,current,error,created_at,updated_at,connection_id,speed,"
        "reservation_id,quoted_chars,worker,only_idx)"
        " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (job_id, user_id, book_id, kind, provider, voice, model, status,
         total, 0, "", now(), now(), connection_id or "", float(speed or 1.0),
         "", 0, worker or "request", only_idx))
    conn.commit()
    return job_id


def set_reservation(conn, job_id, reservation_id, quoted_chars):
    """Remember what the request reserved and how much text it quoted, so a
    worker in another process can settle the charge when the run ends."""
    conn.execute("UPDATE jobs SET reservation_id=?,quoted_chars=?,updated_at=? "
                 "WHERE id=?", (reservation_id or "", int(quoted_chars or 0),
                                now(), job_id))
    conn.commit()


def mark_error(conn, job_id, msg):
    """Say a row failed, so a reader sees a reason instead of "stopped"."""
    conn.execute("UPDATE jobs SET status='error',error=?,updated_at=? WHERE id=?",
                 (str(msg or "")[:500], now(), job_id))
    conn.commit()


def claim_queued(conn):
    """Take the oldest queued render for a worker outside the request process.

    The claim is the UPDATE, not the SELECT: two workers may look at the same
    row, and only one of them may leave with it. Returns the id or None.
    """
    for _ in range(5):
        r = conn.execute("SELECT id FROM jobs WHERE status='queued'"
                         " ORDER BY created_at ASC LIMIT 1").fetchone()
        if not r:
            return None
        jid = r["id"]
        cur = conn.execute("UPDATE jobs SET status='running',worker='worker',"
                           "updated_at=? WHERE id=? AND status='queued'",
                           (now(), jid))
        conn.commit()
        if (getattr(cur, "rowcount", 0) or 0) == 1:
            return jid
    return None


def status_of(conn, job_id):
    j = job(conn, job_id)
    return (j or {}).get("status") or ""


def _resume_state(conn, book_id, idxs, provider, voice, model, speed, tokens=None):
    """Which of `idxs` are already converted in this exact voice.

    A restart must not throw away an hour of work: chapters that already have
    a rendition for (provider, voice, model, speed) are done, and the render
    resumes at the first one that is not. The pronunciation tag counts too:
    a chapter voiced under a different rule set is not done for the current
    one, so changing a rule re-renders exactly the chapters it affects.
    """
    tokens = tokens or {}
    want = set(idxs)
    have = set()
    for r in library.renditions(conn, book_id):
        if (r["idx"] in want and r["provider"] == provider and r["voice"] == voice
                and (r["model"] or "") == (model or "")
                and abs(float(r["speed"] or 1.0) - float(speed or 1.0)) < 1e-6
                and (r.get("pron") or "") == (tokens.get(r["idx"], ""))):
            have.add(r["idx"])
    chars = 0
    for r in conn.execute("SELECT idx,chars FROM chapters WHERE book_id=?",
                          (book_id,)):
        if r["idx"] in have:
            chars += (r["chars"] or 0)
    return have, chars


# A render lives in this process. The hosted deployment may sleep when it sees
# no traffic, and sleeping kills the thread: three of Cat's four queued books
# did exactly that on 11-11. This counter is the in-process truth about work in
# flight (waiting for the lock counts), and host/keepwarm.py reads it to decide
# whether to ask the platform for another minute of life. A count, not a DB
# query: the keeper must not fail because a connection was refused, and a row
# swept to stalled is not work anyway.
_ACTIVE = 0
_ACTIVE_LOCK = threading.Lock()


def active_renders():
    """How many renders are live in this process right now."""
    return _ACTIVE


def _active_enter():
    global _ACTIVE
    with _ACTIVE_LOCK:
        _ACTIVE += 1


def _active_leave():
    global _ACTIVE
    with _ACTIVE_LOCK:
        _ACTIVE = max(0, _ACTIVE - 1)


def _log_render_fault(job_id, where):
    """Put the traceback of a failed render step on stderr.

    The job row keeps only `Type: message`, which is what the reader is shown
    and is too little to find a bug from. host/app.py `_log_fault` and
    host/appsupport.py `_swallowed` do this for requests; this is the same
    principle for a worker thread, which has no request to hang it on. Called
    from inside an `except`, so it prints the exception being handled. It is
    not imported from those modules: both import this one. Never raises.
    """
    try:
        print("fireside: render %s failed in %s" % (job_id, where), file=sys.stderr)
        traceback.print_exc()
    except Exception:                                  # noqa: BLE001
        pass


def render_book(conn, storage, speech, user_id, book_id, voice="", model="",
                speed=1.0, cred=None, opts=None, only=None, job_id=None,
                voice_label="", plugins_root=None, should_stop=None):
    """Render a book, counted while it runs so the replica is not allowed to
    sleep underneath it. See _render_book for the work itself."""
    _active_enter()
    try:
        return _render_book(conn, storage, speech, user_id, book_id, voice, model,
                            speed, cred, opts, only, job_id, voice_label,
                            plugins_root, should_stop)
    finally:
        _active_leave()


def _render_book(conn, storage, speech, user_id, book_id, voice="", model="",
                 speed=1.0, cred=None, opts=None, only=None, job_id=None,
                 voice_label="", plugins_root=None, should_stop=None):
    """Render all (or `only`) chapters of a book. Returns the job id.

    Resumable: chapters already converted in this voice are counted, not
    redone, so a run restarted after a crash picks up where it stopped. The
    loop runs under a server-wide lock so only one render ever pegs the box.
    """
    rows = conn.execute("SELECT idx FROM chapters WHERE book_id=? ORDER BY idx",
                        (book_id,)).fetchall()
    idxs = [r["idx"] for r in rows]
    if only is not None:
        idxs = [i for i in idxs if i in set(only)]
    # A chapter is already done for this (voice, model, speed) only if its
    # pronunciation tag matches too, so a run restarted after a crash skips
    # what it finished while a changed rule makes just the affected chapters
    # redo. The tag covers only the rules that match each chapter's text.
    rules = pron.for_book(pron.load(conn, user_id), book_id,
                          pron.book_author(conn, book_id),
                          pron.book_series(conn, book_id))
    # The optional model pass, before a single character is voiced: for an
    # account that has it switched on, a book's two-reading words are decided
    # once and stored as ordinary rules, so the first render is already right
    # and a re-render costs nothing. Off for every other account (it is checked
    # inside, before any call), and a failure here never fails the render.
    disambig_rules, disambig_error = disambig.ensure(conn, storage, user_id,
                                                     book_id, idxs,
                                                     plugins_root=plugins_root,
                                                     job_id=job_id or "")
    if disambig_rules:
        rules = pron.for_book(pron.load(conn, user_id), book_id,
                              pron.book_author(conn, book_id),
                              pron.book_series(conn, book_id))
    tokens = {}
    for i in idxs:
        try:
            text = storage.get(_chapter_row(conn, book_id, i)["text_ref"]).decode("utf-8")
        except Exception:
            text = ""
        tokens[i] = pron.cache_tag(text, rules)
    already, done_chars = _resume_state(conn, book_id, idxs, speech.id, voice,
                                        model, speed, tokens)
    todo = [i for i in idxs if i not in already]
    if job_id is None:
        job_id = start_job(conn, user_id, book_id, speech.id, voice, model, len(idxs))
    if should_stop is None:
        # Park the token before the status read below: request_cancel no longer
        # creates one, so a cancel that lands after this point finds it, and one
        # that landed before is already in the row.
        cancel_token(job_id)
    stop = _stop_fn(job_id, should_stop)
    if (job(conn, job_id) or {}).get("status") == "cancelled" or (stop and stop()):
        release_cancel(job_id)
        return job_id
    if disambig_error:
        # the render is fine; say out loud that the model pass was skipped so a
        # silent box cannot look like a book with no two-reading words
        conn.execute("UPDATE jobs SET error=?,updated_at=? WHERE id=?",
                     ("model pass: " + disambig_error, now(), job_id))
    done = len(already)
    conn.execute("UPDATE jobs SET current=?,done_chars=?,updated_at=? WHERE id=?",
                 (done, done_chars, now(), job_id))
    conn.commit()
    with _RENDER_LOCK:
        # A cancel can land while this job waits its turn for the lock, so the
        # status is read again here: a job told to stop never starts.
        if (job(conn, job_id) or {}).get("status") == "cancelled" or (stop and stop()):
            release_cancel(job_id)
            return job_id
        try:
            if os.nice(0) < 10:            # stay a guest on the box, but never
                os.nice(10 - os.nice(0))    # drift past nice 10 across renders
        except Exception:
            pass
        failed = []
        cancelled = False
        try:
            conn.execute("UPDATE jobs SET status='running',updated_at=? WHERE id=?",
                         (now(), job_id))
            conn.commit()
            _live_mark(job_id)
            for i in todo:
                if stop and stop():
                    cancelled = True
                    break
                try:
                    render_chapter(conn, storage, speech, book_id, i, voice, model, speed,
                                   cred=cred, opts=opts, voice_label=voice_label,
                                   pron_rules=rules, job_id=job_id, should_stop=stop)
                except Cancelled:
                    cancelled = True
                    break
                except Exception as e:              # one bad chapter is not the book
                    _log_render_fault(job_id, "chapter %d" % i)
                    failed.append((i, "%s: %s" % (type(e).__name__, e)))
                    continue
                done += 1
                cr = conn.execute("SELECT chars FROM chapters WHERE book_id=? AND idx=?",
                                  (book_id, i)).fetchone()
                done_chars += (cr["chars"] if cr and cr["chars"] else 0)
                conn.execute("UPDATE jobs SET current=?,done_chars=?,updated_at=? WHERE id=?",
                             (done, done_chars, now(), job_id))
                conn.commit()
            if cancelled:
                conn.execute("UPDATE jobs SET status='cancelled',error=?,updated_at=?"
                             " WHERE id=?", ("cancelled by user", now(), job_id))
            elif failed:
                chs = ", ".join(str(i + 1) for i, _ in failed)
                why = "; ".join(msg for _, msg in failed)
                conn.execute("UPDATE jobs SET status='error',error=?,updated_at=? WHERE id=?",
                             ("%d chapter(s) failed after retries (ch %s): %s. "
                              "Convert again to resume; the finished chapters are kept."
                              % (len(failed), chs, why), now(), job_id))
            else:
                conn.execute("UPDATE jobs SET status='done',current=?,updated_at=? WHERE id=?",
                             (done, now(), job_id))
        except Exception as e:                      # a failed run must say so, not lie
            _log_render_fault(job_id, "the run")
            conn.execute("UPDATE jobs SET status='error',error=?,updated_at=? WHERE id=?",
                         ("%s: %s" % (type(e).__name__, e), now(), job_id))
        finally:
            _live_clear(job_id)
            release_cancel(job_id)
        conn.commit()
    return job_id


def active_for_book(conn, book_id):
    """True when a render for this book is queued or running. The caller waits:
    deleting a book mid-render would let the worker write rows back for it."""
    r = conn.execute("SELECT 1 FROM jobs WHERE book_id=? AND status IN "
                     "('queued','running') LIMIT 1", (book_id,)).fetchone()
    return bool(r)


def any_active(conn):
    """True while some render is queued or still running.

    A render is a thread in this process. The hosted deployment sleeps when no
    request arrives, and sleeping kills the thread, so the server asks itself
    for /health while this is true (see host/keepwarm.py).
    """
    r = conn.execute("SELECT 1 FROM jobs WHERE status IN "
                     "('queued','running') LIMIT 1").fetchone()
    return bool(r)


def list_for(conn, user_id, limit=20):
    """Recent jobs for one user, newest first. The client shows the active
    ones (queued or running) so a conversion the page forgot is cancellable."""
    rows = conn.execute(
        "SELECT * FROM jobs WHERE user_id=? ORDER BY created_at DESC, id DESC LIMIT ?",
        (user_id, int(limit))).fetchall()
    return [dict(r) for r in rows]


def job(conn, job_id):
    r = conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
    return dict(r) if r else None
