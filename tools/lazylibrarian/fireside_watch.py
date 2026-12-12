#!/usr/bin/env python3
"""Send new ebooks from a folder to fireside.

LazyLibrarian (or any downloader) drops a finished book into its library
folder. This walks that folder, and for every file it has not sent yet it
POSTs the bytes to fireside's /ingest door, which imports the book into the
account the key belongs to. It never voices anything: a book arrives on the
shelf and waits for a person to play it.

State is one JSON file, so a restart does not re-send the shelf. A re-send is
harmless anyway: fireside answers "you already have this book" and this treats
that as sent.

Environment:
  FIRESIDE_URL        https://readfireside.com   no trailing slash
  FIRESIDE_INGEST_KEY fsk_...                    keys are minted in the app
  BOOK_DIR            /books/ebook               folder to watch
  STATE_FILE          /state/sent.json           where sent files are recorded
  INTERVAL_SECONDS    300                        scan interval
  MIN_AGE_SECONDS     90                         skip files still being written
  EXTENSIONS          .epub,.pdf,.docx
  BACKFILL            1 sends files already present at the first scan,
                      otherwise the first scan only records them as seen

Exit code 0 means one pass ran when --once is given; the loop otherwise runs
until it is told to stop.
"""

import base64
import hashlib
import json
import os
import sys
import time
import urllib.error
import urllib.request

URL = (os.environ.get("FIRESIDE_URL") or "").rstrip("/")
KEY = (os.environ.get("FIRESIDE_INGEST_KEY") or "").strip()
BOOK_DIR = os.environ.get("BOOK_DIR") or "/books/ebook"
STATE_FILE = os.environ.get("STATE_FILE") or "/state/sent.json"
INTERVAL = int(os.environ.get("INTERVAL_SECONDS") or 300)
MIN_AGE = int(os.environ.get("MIN_AGE_SECONDS") or 90)
EXTS = tuple(e.strip().lower() for e in
             (os.environ.get("EXTENSIONS") or ".epub,.pdf,.docx").split(",") if e.strip())
BACKFILL = (os.environ.get("BACKFILL") or "").strip().lower() in ("1", "true", "yes")
MAX_ATTEMPTS = 5


def log(msg):
    print("%s %s" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg), flush=True)


def load_state():
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_state(state):
    d = os.path.dirname(os.path.abspath(STATE_FILE))
    if d:
        os.makedirs(d, exist_ok=True)
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=1, sort_keys=True)
    os.replace(tmp, STATE_FILE)


def sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def books(root):
    for dirpath, _dirnames, filenames in os.walk(root):
        for name in filenames:
            if name.lower().endswith(EXTS):
                yield os.path.join(dirpath, name)


def post(path):
    with open(path, "rb") as f:
        data = f.read()
    body = json.dumps({"key": KEY,
                       "filename": os.path.basename(path),
                       "data_b64": base64.b64encode(data).decode("ascii")}).encode()
    req = urllib.request.Request(URL + "/ingest", data=body,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=120) as r:
            return r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read() or b"{}")
        except ValueError:
            return e.code, {"error": "unreadable response"}


def pass_once(state):
    if not URL or not KEY:
        log("FIRESIDE_URL and FIRESIDE_INGEST_KEY are both required")
        return False
    seen = 0
    sent = 0
    for path in books(BOOK_DIR):
        seen += 1
        try:
            st = os.stat(path)
        except OSError:
            continue
        if time.time() - st.st_mtime < MIN_AGE:
            continue                    # still being written, or just landed
        ref = state.get(path) or {}
        if ref.get("size") == st.st_size and ref.get("status") == "sent":
            continue
        try:
            digest = sha256(path)
        except OSError as e:
            log("cannot read %s: %s" % (path, e))
            continue
        if ref.get("sha256") == digest and ref.get("status") == "sent":
            continue
        if ref.get("sha256") == digest and ref.get("status") == "skip":
            continue
        if not BACKFILL and ref.get("baseline"):
            continue
        if ref.get("attempts", 0) >= MAX_ATTEMPTS:
            continue
        status, out = post(path)
        now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        if status == 200:
            state[path] = {"sha256": digest, "size": st.st_size, "status": "sent",
                           "book_id": out.get("book_id", ""), "at": now,
                           "duplicate": bool(out.get("duplicate"))}
            sent += 1
            log("sent %s -> %s%s" % (path, out.get("book_id") or "?",
                                     " (already on the shelf)" if out.get("duplicate") else ""))
        elif status == 401:
            log("key refused; nothing will send until FIRESIDE_INGEST_KEY is right")
            return False
        elif status in (400, 422):
            state[path] = {"sha256": digest, "size": st.st_size, "status": "skip",
                           "error": (out or {}).get("error", "refused"), "at": now}
            log("refused %s: %s" % (path, (out or {}).get("error", "?")))
        elif status == 507:
            state[path] = dict(ref, sha256=digest, size=st.st_size,
                               attempts=ref.get("attempts", 0) + 1,
                               status="failed",
                               error=(out or {}).get("detail") or "no storage room")
            log("no room for %s: %s" % (path, state[path]["error"]))
        else:
            state[path] = dict(ref, sha256=digest, size=st.st_size,
                               attempts=ref.get("attempts", 0) + 1,
                               status="failed", error=(out or {}).get("error", ""))
            log("failed %s (%s): %s" % (path, status, state[path]["error"]))
        save_state(state)
    if BACKFILL and not state.get("__baseline_done"):
        state["__baseline_done"] = True
        save_state(state)
    log("scanned %d file(s), sent %d" % (seen, sent))
    return True


def first_scan(state):
    """Record what is already there so only new drops are sent."""
    n = 0
    for path in books(BOOK_DIR):
        if path in state:
            continue
        try:
            st = os.stat(path)
        except OSError:
            continue
        state[path] = {"size": st.st_size, "status": "skip", "baseline": True,
                       "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
        n += 1
    if n:
        save_state(state)
        log("baseline: %d existing file(s) recorded, nothing sent" % n)


def main():
    once = "--once" in sys.argv[1:]
    state = load_state()
    if not BACKFILL and not state.get("__baseline_done"):
        first_scan(state)
        state["__baseline_done"] = True
        save_state(state)
        if once:
            return 0
    while True:
        try:
            pass_once(state)
        except Exception as e:                    # never die on one bad pass
            log("pass failed: %s: %s" % (type(e).__name__, e))
        if once:
            return 0
        time.sleep(INTERVAL)


if __name__ == "__main__":
    sys.exit(main())
