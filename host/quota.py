"""Per-user storage accounting: a held book bills its own bytes.

Every distinct blob a user's shelf names (chapter text, chapter audio, the
renditions kept for it, and the cover) counts against that user's storage. There
is no sharing discount and no reference count: if two people each hold the same
book, each of them bills its bytes, because each is holding it in their own
library. Content addressing still stores one physical copy on disk; billing is
per shelf, never per copy.

The launch rule, in one line: drop a book and it consumes storage. The first
`PLATFORM_ALLOWANCE_BYTES` are included with the platform tier; bytes above that
bill. A write that would cross the allowance is refused up front - existing bytes
are never silently removed to make room.

Promote-to-shared (hand a book to the shared catalog so it stops billing you) is
a real later feature and is deliberately NOT implemented here. Nothing in this
module frees a user's storage automatically; only the user deleting their own
book does, and that is handled by the library, not by a background pass.
"""

import sys

# ---- policy constants ------------------------------------------------------
# Two tiers and one add-on, all named here and nowhere else.
#
#   free      500 MB, no charge       the account you get by signing up
#   platform  2 GB, monthly           the tier that pays for the server
#   storage   +5 GB per block, monthly, as many blocks as you buy
#
# An add-on adds its bytes on top of whatever tier the account is on. Prices are
# not here on purpose - the payment provider is the authority on what a tier or a
# block costs; this module only knows what it includes.
FREE_PLAN = "free"
PLATFORM_PLAN = "platform"
LISTENER_PLAN = "listener"
STUDIO_PLAN = "studio"
STORAGE_ADDON = "storage"

# The paid ladder (2026-11-06). Storage is capped at 10 GB on purpose: once a
# book is voiced its bytes stop growing, so what a heavy user really spends is
# characters. Each rung's allowance costs about a third of its price, and the
# top rung is deliberately at parity with buying the same characters outright -
# subscribing is the better deal, which is the point of a ladder.
PAID_TIERS = (PLATFORM_PLAN, LISTENER_PLAN, STUDIO_PLAN)
TIERS = (FREE_PLAN,) + PAID_TIERS

FREE_ALLOWANCE_BYTES = 500 * 1000 ** 2          # 500 MB free, the sign-up default
PLATFORM_ALLOWANCE_BYTES = 2 * 1000 ** 3        # 2 GB included with the tier
LISTENER_ALLOWANCE_BYTES = 5 * 1000 ** 3        # 5 GB
STUDIO_ALLOWANCE_BYTES = 10 * 1000 ** 3         # 10 GB

# The platform tier also hands over a monthly character allowance, so the first
# thing a new subscriber sees is a book they can already listen to. It is
# characters, not money: a render spends it exactly like bought credit, and a
# month that is not used does not roll over (the grant is keyed to the paid
# period, not to a balance that accumulates).

# Included narration characters per paid period, by tier. The grant itself lives
# in host/allowance.py and is keyed to the paid period, so these are ceilings for
# the period, not a balance that accumulates.
# What a paid plan carries each period, in DOLLARS of wallet credit. Money, not
# characters, because the wallet is the thing a reader can also top up and spend
# on anything else we sell later, and because a dollar grant survives a change
# to the per-character rate while a character count does not. It rolls: the
# grant is a top-up, and a balance does not expire.
PLAN_GRANT = {FREE_PLAN: 0.0,
              PLATFORM_PLAN: 1.0,
              LISTENER_PLAN: 3.0,
              STUDIO_PLAN: 15.0}
PLATFORM_MONTH_GRANT = PLAN_GRANT[PLATFORM_PLAN]
# The welcome credit: what a new subscriber starts with, once in the life of the
# account. It is wallet dollars, so it buys narration at the published rate
# instead of being a discount on it, and an unused grant costs us nothing. It is
# deliberately not tied to a plan or a period: the point of a taste is that
# someone finishes a book, and the first book is the same size whichever rung
# they took.
WELCOME_GRANT = 3.0
# The character ladder an account created before the switch still holds. Read
# it only for an account whose wallet is already in characters; never grant
# characters to a dollar wallet, and never the reverse.
PLAN_CHARS = {FREE_PLAN: 0,
              PLATFORM_PLAN: 50_000,
              LISTENER_PLAN: 250_000,
              STUDIO_PLAN: 1_000_000}
PLATFORM_MONTH_CHARS = PLAN_CHARS[PLATFORM_PLAN]
STORAGE_BLOCK_BYTES = 5 * 1000 ** 3             # bytes added per storage block
PLAN_ALLOWANCE = {FREE_PLAN: FREE_ALLOWANCE_BYTES,
                  PLATFORM_PLAN: PLATFORM_ALLOWANCE_BYTES,
                  LISTENER_PLAN: LISTENER_ALLOWANCE_BYTES,
                  STUDIO_PLAN: STUDIO_ALLOWANCE_BYTES}
DEFAULT_PLAN = PLATFORM_PLAN                    # an unknown plan fails open to this


def _shelf_refs(conn, user_id):
    """Ref -> recorded bytes (or None) for every distinct blob on the shelf.

    A ref named twice (the same chapter text in two books, or a chapter row and
    its rendition pointing at the same audio) is one blob and appears once.
    `None` means the row carries no size (chapter text, cover art); the caller
    sizes those from the storage backend.
    """
    refs = {}

    def note(ref, nbytes):
        if not ref:
            return
        if ref not in refs or not refs[ref]:
            refs[ref] = nbytes

    q = ("SELECT c.text_ref AS ref, c.text_bytes AS nbytes FROM chapters c "
         "JOIN books b ON b.id = c.book_id WHERE b.user_id = ? "
         "AND c.text_ref IS NOT NULL AND c.text_ref <> ''")
    for r in conn.execute(q, (user_id,)):
        note(r["ref"], r["nbytes"])
    q = ("SELECT c.audio_ref AS ref, c.audio_bytes AS nbytes FROM chapters c "
         "JOIN books b ON b.id = c.book_id WHERE b.user_id = ? "
         "AND c.audio_ref IS NOT NULL AND c.audio_ref <> ''")
    for r in conn.execute(q, (user_id,)):
        note(r["ref"], r["nbytes"])
    q = ("SELECT r.audio_ref AS ref, r.audio_bytes AS nbytes FROM renditions r "
         "JOIN books b ON b.id = r.book_id WHERE b.user_id = ? "
         "AND r.audio_ref IS NOT NULL AND r.audio_ref <> ''")
    for r in conn.execute(q, (user_id,)):
        note(r["ref"], r["nbytes"])
    q = ("SELECT cover_ref AS ref, NULL AS nbytes FROM books "
         "WHERE user_id = ? AND cover_ref IS NOT NULL AND cover_ref <> ''")
    for r in conn.execute(q, (user_id,)):
        note(r["ref"], r["nbytes"])
    return refs


def _blob_bytes(storage, ref):
    """Size of a blob, or None when it could not be sized.

    A backend that exposes size() is asked, and only asked: when that call
    fails the blob is not read as a second try, because get() pulls (and
    checksums) the whole blob over the same connection that just failed, for a
    number the backend would have given in a HEAD. Only a backend with no
    size() at all is read. A blob the backend says is absent is 0 bytes (size()
    says so); one it could not answer for is None, which usage() counts as 0
    for this recount but reports, so an under-count is visible rather than
    silent. Never raises: a storage hiccup is not a failed storage screen.
    """
    if storage is None:
        return 0
    fn = getattr(storage, "size", None)
    try:
        if callable(fn):
            return int(fn(ref) or 0)
        return len(storage.get(ref))
    except Exception as e:
        print("quota: could not size blob %s: %s: %s"
              % (ref, type(e).__name__, e), file=sys.stderr, flush=True)
        return None


def _remember(conn, ref, nbytes):
    """Store a size the backend told us, so the next recount reads it from the
    database. Chapter text is the blob type that used to lack one; a cover or an
    audio blob still has no column of its own and keeps being asked."""
    try:
        conn.execute("UPDATE chapters SET text_bytes=? WHERE text_ref=?", (nbytes, ref))
        conn.commit()
    except Exception:
        pass


def usage(conn, storage, user_id):
    """This user's storage: the bytes their own shelf holds, counted once per
    distinct blob. `own_bytes` and `total_bytes` are the same number - nothing
    is shared away - kept as two keys so the storage screen reads the same.

    A size recorded with the row wins. Only a ref with no recorded size asks the
    backend, and the answer is written back: a shelf of 1,700 books used to cost
    56,000 HEAD requests on every recount, which is minutes, inside whatever
    request asked for it.
    """
    refs = _shelf_refs(conn, user_id)
    total = 0
    unsized = 0
    for ref, nbytes in refs.items():
        n = 0
        try:
            n = int(nbytes or 0)
        except (TypeError, ValueError):
            n = 0
        if n <= 0:
            n = _blob_bytes(storage, ref)
            if n is None:
                unsized += 1        # counted as 0 now, asked again next recount
                n = 0
            elif n > 0:
                _remember(conn, ref, n)
        total += n
    return {"user_id": user_id, "own_bytes": total, "total_bytes": total,
            "blobs": len(refs), "unsized": unsized}


def allowance_bytes(plan, blocks=0):
    """Included bytes for a plan name plus any storage blocks bought.

    A known tier gives its own allowance; an absent or unknown plan fails open
    to the platform allowance, never to zero - a plan name we do not recognise
    (an account created before the free tier existed, or a typo) must not lock a
    user out of their own library. `blocks` is how many paid storage blocks the
    account holds; each adds STORAGE_BLOCK_BYTES.
    """
    p = (plan or "").strip().lower()
    base = PLAN_ALLOWANCE.get(p, PLAN_ALLOWANCE.get(DEFAULT_PLAN,
                                                   PLATFORM_ALLOWANCE_BYTES))
    try:
        n = max(0, int(blocks or 0))
    except (TypeError, ValueError):
        n = 0
    return base + n * STORAGE_BLOCK_BYTES


def check_room(conn, storage, user_id, plan, incoming_bytes, blocks=0):
    """True when adding `incoming_bytes` of storage stays within allowance.

    Read-only: it decides, the caller refuses the write. `incoming_bytes` is the
    size of the bytes the write would add to this user's shelf. It is an upper
    bound - a caller that cannot cheaply know which of its bytes already exist
    passes the full size - so it may refuse a write that would in fact fit. A
    false "no room" is recoverable; a false "room" overspends the box.
    """
    allowed = allowance_bytes(plan, blocks)
    used = usage(conn, storage, user_id)["own_bytes"]
    return (used + int(incoming_bytes or 0)) <= allowed
