"""Start a render execution for a row that is queued and going nowhere.

On the hosted box a render runs in a Container Apps Job execution. An execution
is started by whichever request asked for the render, so a run that the platform
stops (its replica timeout, a node eviction) leaves its row queued with nobody
left to start it again, and the reader's book sits at 82 of 89 until they happen
to click Convert once more.

This pump is the missing hand: once a minute it looks for a queued row that has
waited long enough to be certainly abandoned, and asks ARM for one execution.
The container drains whatever is queued, so one execution serves every waiting
row it can claim. Nothing here runs on a box without a render job: no resource
id, no thread, no cost.

Why a pump and not an event on the row: the worker hands its row back with
SIGTERM, and the app is the only process that can call ARM. A row is data; a
start is an authenticated action, and this is where the credential already is.
"""

import os
import threading
import time

from host import db, renderjob_runner

INTERVAL_S = 60
# A row this fresh may still be inside its own request's start call, so the
# pump leaves it alone; only a row nobody started is its business.
MIN_QUEUED_S = 90
# One start attempt every ten minutes. An execution that starts and finds
# nothing to do is cheap but not free, and a retry storm against ARM helps
# nobody.
COOLDOWN_S = 600

_started = None
_lock = threading.Lock()


def _say(msg):
    print("renderpump: " + msg, flush=True)


def _resource_id():
    return (os.environ.get("FIRESIDE_RENDER_JOB") or "").strip()


def abandoned_row(conn, quiet_s=MIN_QUEUED_S):
    """The oldest queued row a worker handed back and nobody restarted, or None.

    `worker='worker'` is the tell: only a row that once ran in the render job
    can come back with that owner. A row still owned by its request either has
    a thread running it or fell back to one.
    """
    cutoff = time.strftime("%Y-%m-%dT%H:%M:%SZ",
                           time.gmtime(time.time() - int(quiet_s)))
    return conn.execute(
        "SELECT id FROM jobs WHERE status='queued' AND worker='worker'"
        " AND updated_at < ? ORDER BY created_at ASC LIMIT 1", (cutoff,)).fetchone()


def _loop(interval_s=INTERVAL_S):
    last = 0.0
    while True:
        time.sleep(interval_s)
        if time.monotonic() - last < COOLDOWN_S:
            continue
        conn = None
        try:
            conn = db.connect(None)
            row = abandoned_row(conn)
            if not row:
                continue
            last = time.monotonic()
            _say("row %s is queued with no execution; starting one" % row["id"])
            renderjob_runner.start_hosted(row["id"], _resource_id())
        except Exception as e:              # a pump must never take the app down
            _say("check failed: %s: %s" % (type(e).__name__, e))
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass


def start():
    """Start the pump once per process. A no-op without a configured render job."""
    global _started
    if not _resource_id():
        return None
    with _lock:
        if _started is not None:
            return _started
        _started = threading.Thread(target=_loop, name="fireside-render-pump",
                                    daemon=True)
        _started.start()
    return _started


__all__ = ["start", "abandoned_row", "MIN_QUEUED_S", "COOLDOWN_S"]
