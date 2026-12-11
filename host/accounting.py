"""Plugin-led accounting: reserve, then settle on the plugin's report.

The plugin is the sole authority on counts, price, eligibility and the external
balance. The host never infers a charge from a successful request or from saved
audio, and never turns `unknown` into zero.

Only ONE designated connection sells Fireside credits: a (provider, voice,
model) triple. Every other connection is pass-through - no reserve, no debit.
`unknown`/`pending` a report leaves the reservation standing and visibly
pending; it is never guessed or auto-released. A later reconciliation settles it
without a duplicate debit.
"""

import sqlite3
import sys
import uuid

from host.db import (now, savepoint, release_savepoint, exclusive,
                     rollback_to_savepoint, nested_transactions)

_OPEN = ("reserved", "pending")        # reservation states still holding credits


class Insufficient(Exception):
    """The reservation would overdraw the user's Fireside balance."""


def sale_connection_matches(spec, provider, voice, model, connection_id=None):
    """True if this render goes through the ONE designated sale connection.

    When the switch names a connection id, that id is the whole test: every
    voice on the sale connection is resold, and a render through any other
    connection (a BYO key, the local engine) is never metered even if it names
    the same voice. Without an id (the shorthand spec) it falls back to the
    (provider, voice, model) triple.
    """
    if not spec:
        return False
    scid = spec.get("connection_id")
    if scid:
        return scid == (connection_id or "")
    if spec.get("provider") != provider:
        return False
    if spec.get("voice") != voice:
        return False
    m = spec.get("model") or ""
    return (not m) or (m == (model or ""))


def balance(conn, user_id):
    r = conn.execute("SELECT amount FROM balances WHERE user_id=?", (user_id,)).fetchone()
    return float(r["amount"]) if r else 0.0


def currency(conn, user_id):
    """The unit this user's balance is held in, or "" for an account with no
    balance row yet. Read it instead of assuming - a cutover leaves both
    units live until the last row moves."""
    r = conn.execute("SELECT currency FROM balances WHERE user_id=?",
                     (user_id,)).fetchone()
    return (r["currency"] or "") if r else ""


_unit_of = currency          # topup()'s `currency` argument shadows the name


def absorbed(conn, user_id):
    """Ledger rows where a run cost more than we held and we ate the gap. The
    wallet history shows these with estimate vs final; anything else here is a
    bug wearing an overage's clothes."""
    rows = conn.execute(
        "SELECT * FROM ledger WHERE user_id=? AND note LIKE '%absorbed overage%'"
        " ORDER BY created_at", (user_id,))
    return [dict(r) for r in rows]


def reserved_total(conn, user_id):
    r = conn.execute(
        "SELECT COALESCE(SUM(amount),0) s FROM reservations WHERE user_id=? AND state IN (?,?)",
        (user_id,) + _OPEN).fetchone()
    return float(r["s"])


def available(conn, user_id):
    return balance(conn, user_id) - reserved_total(conn, user_id)


class WrongUnit(ValueError):
    """A credit in one unit for a wallet that holds the other.

    Both units are live: a character wallet from before the dollar switch keeps
    its characters (allowance.due follows the account's unit). There is no
    exchange rate here to convert with, so the credit is refused and the caller
    decides how to record it; see paymentapply.credit_once.
    """

    def __init__(self, user_id, held, wanted, amount):
        self.user_id, self.held, self.wanted = user_id, held, wanted
        self.amount = float(amount)
        super().__init__("wallet of %s holds %s, cannot credit %s %s"
                         % (user_id, held, _fmt(amount, wanted), wanted))


def _fmt(amount, unit):
    return ("%d" % round(float(amount))) if unit == "chars" else "%.2f" % float(amount)


def topup(conn, user_id, amount, currency="USD", note="", entry_id=""):
    """Add credit. `entry_id` makes the credit idempotent: the ledger row's id is
    the primary key, so a second call with the same id raises IntegrityError
    instead of paying twice (a retried webhook, a re-read of the same period).

    Raises WrongUnit, writing nothing, when the wallet holds a balance (or an
    open reservation) in the other unit. This used to relabel the whole balance:
    50,000 characters plus a $10 load became $50,010. An empty wallet takes the
    new unit, since there is nothing left to misread."""
    # The ledger row and the balance move together or not at all. On SQLite a
    # savepoint makes that true (and, as in reserve(), undoes only this credit on
    # the shared connection). On MySQL, which runs autocommit, db.savepoint writes
    # nothing, so the order carries it: the ledger row first. A repeated
    # entry_id then raises before the balance has moved, and a failure after the
    # ledger row leaves a row with no balance change - a credit that is missing
    # and visible in the ledger, which support can restore with adjust(), rather
    # than one that is paid twice. credit_once() logs that case loudly.
    save = "topup_" + uuid.uuid4().hex[:12]
    with exclusive(conn):         # from SAVEPOINT to commit, no other thread's savepoint
        savepoint(conn, save)
        try:
            held = _unit_of(conn, user_id)
            if held and held != currency and (
                    balance(conn, user_id) != 0 or reserved_total(conn, user_id) != 0):
                raise WrongUnit(user_id, held, currency, amount)
            conn.execute("INSERT OR IGNORE INTO balances(user_id,currency,amount) "
                         "VALUES(?,?,0)", (user_id, currency))
            _entry(conn, user_id, "topup", float(amount), currency, None, None,
                   note, entry_id=entry_id)
            conn.execute("UPDATE balances SET amount=amount+?,currency=? "
                         "WHERE user_id=?", (float(amount), currency, user_id))
        except Exception:
            rollback_to_savepoint(conn, save)
            raise
        release_savepoint(conn, save)
        conn.commit()
    return balance(conn, user_id)


def record_held(conn, user_id, entry_id, amount, unit, note):
    """Put a payment we received but could not credit into the wallet history.

    A zero-delta row: the balance does not move, but the buyer and support both
    see the money arrived, in what unit and how much, and the row's id (the
    payment's ledger id) stops a retry from posting it twice. Support settles
    it by hand with adjust(). Not committed here; the caller commits.
    """
    _entry(conn, user_id, "held", 0.0, unit, None, None,
           note or ("held %s %s" % (_fmt(amount, unit), unit)),
           entry_id=entry_id)


class BelowZero(Exception):
    """An adjustment would take the balance under zero."""


def adjust(conn, user_id, amount, note="", who=""):
    """Add or remove credit by hand, for support and comps.

    Signed like the ledger: +5.00 adds, -5.00 removes. A removal that would
    take the balance below zero is refused, not clamped and not allowed: a
    negative balance is the signature of an absorbed overage, and an admin
    debit is not one. The row says who did it and why, so a balance that moved
    without a card payment always has a name on it.
    """
    amount = float(amount)
    if amount == 0:
        raise ValueError("amount must not be zero")
    cur = currency(conn, user_id) or "USD"
    held = balance(conn, user_id)
    if held + amount < 0:
        raise BelowZero("balance %.2f, cannot remove %.2f" % (held, abs(amount)))
    conn.execute("INSERT OR IGNORE INTO balances(user_id,currency,amount) VALUES(?,?,0)",
                 (user_id, cur))
    conn.execute("UPDATE balances SET amount=amount+? WHERE user_id=?",
                 (amount, user_id))
    _entry(conn, user_id, "adjust", amount, cur, None, None, note)
    conn.commit()
    return balance(conn, user_id)


def reserve(conn, user_id, amount, currency="USD", job_id=None, note=""):
    """Atomically hold `amount`. Raises Insufficient rather than overdrawing."""
    amount = float(amount)
    if amount <= 0:
        raise ValueError("reserve amount must be positive")
    # A SAVEPOINT, not BEGIN IMMEDIATE: the host serves requests from a thread
    # pool over one shared connection, so a transaction opened here is the same
    # transaction another thread is writing into. (On MySQL, which runs with
    # autocommit on, db.savepoint writes nothing: the savepoint cannot survive
    # the statement that sets it. The read-then-insert below is still guarded by
    # the balance UPDATE, which is atomic on its own.) BEGIN IMMEDIATE raises
    # "cannot start a transaction within a transaction" the moment a concurrent
    # write is pending, and the ROLLBACK that used to follow discarded that
    # other thread's work along with ours (a session row not yet committed, so
    # the cookie the client already holds stops resolving). A savepoint nests,
    # and rolling back to it undoes only what this reservation did.
    save = "reserve_" + uuid.uuid4().hex[:12]
    with exclusive(conn):         # no other thread's savepoint between ours and the commit
        savepoint(conn, save)
        try:
            # The check and the hold are ONE statement. They used to be a read
            # of available() and then an insert, which only db.exclusive held
            # together, and that lock is per connection: two processes (two
            # render jobs, two replicas) or MySQL's autocommit let both holds
            # pass the same check and overdraw. A single INSERT ... SELECT is
            # atomic on SQLite, and on InnoDB the SELECT half is a locking read
            # of the balance and the open holds, so the second statement waits
            # and then sees the first hold (or fails a deadlock), never both.
            # FROM balances rather than a bare WHERE, which MySQL 5.7 rejects;
            # no balance row means nothing to hold against.
            rid = uuid.uuid4().hex
            cur = conn.execute(
                "INSERT INTO reservations(id,user_id,amount,currency,state,job_id,"
                "created_at,updated_at) SELECT ?,?,?,?,?,?,?,? FROM balances "
                "WHERE user_id=? AND amount - (SELECT COALESCE(SUM(r.amount),0) "
                "FROM reservations r WHERE r.user_id=? AND r.state IN (?,?)) >= ?",
                (rid, user_id, amount, currency, "reserved", job_id or "", now(),
                 now(), user_id, user_id) + _OPEN + (amount,))
            if cur.rowcount != 1:
                avail = available(conn, user_id)
                raise Insufficient("available %.4f < %.4f" % (avail, amount))
        except Exception:
            rollback_to_savepoint(conn, save)
            raise
        release_savepoint(conn, save)
        conn.commit()
    return rid


def settle(conn, res_id, report):
    """Apply the plugin's report to a reservation. Returns the final state.

    The state change is the gate, not a read before it: a reservation moves
    out of reserved/pending only by an UPDATE conditioned on it still being
    open, and only the caller whose UPDATE changed the row debits. It used to
    read the state and then debit, which db.exclusive kept honest between
    threads on one connection but not between two processes (a render job and
    the request that started it, two replicas): both read "reserved", both
    debited, and a release landing in the gap was charged anyway.
    """
    res = _get(conn, res_id)
    if res["state"] not in _OPEN:
        return res["state"]                      # already terminal; no double apply
    charge = getattr(report, "charge", "unknown")
    cost = getattr(report, "cost", None)
    currency = getattr(report, "currency", "") or res["currency"]
    if charge == "charged" and cost is not None:
        save = "settle_" + uuid.uuid4().hex[:12]
        with exclusive(conn):
            savepoint(conn, save)
            try:
                if not _claim_state(conn, res_id, "settled"):
                    release_savepoint(conn, save)
                    return _get(conn, res_id)["state"]   # someone else ended it
                try:
                    _debit(conn, res["user_id"], float(cost), currency, res)
                except Exception:
                    if not nested_transactions(conn):
                        # No savepoint to undo the claim (MySQL autocommit): put
                        # the run back to open so a retry can charge it, rather
                        # than leaving it settled and never paid for.
                        conn.execute(
                            "UPDATE reservations SET state=?,updated_at=? "
                            "WHERE id=? AND state='settled'",
                            (res["state"], now(), res_id))
                    raise
            except Exception:
                rollback_to_savepoint(conn, save)
                raise
            release_savepoint(conn, save)
            conn.commit()
        return "settled"
    # unknown or pending: hold the reservation, visibly pending
    if not _claim_state(conn, res_id, "pending"):
        return _get(conn, res_id)["state"]
    conn.commit()
    return "pending"


def reconcile(conn, res_id, report):
    """Settle a pending reservation later. No duplicate debit for a settled one."""
    return settle(conn, res_id, report)


def release(conn, res_id, reason="released"):
    """Return held credits to the user (a run that never happened)."""
    res = _get(conn, res_id)
    if res["state"] in _OPEN:
        _set_state(conn, res_id, "released")
        _entry(conn, res["user_id"], "release", 0.0, res["currency"], None,
               None, reason)
        conn.commit()
    return "released"


def release_unsettled(conn, res_id, reason="run failed"):
    """Give back a hold its run never settled, and leave any other state alone.

    This is what a run that fails, or that the boot sweep finds dead, calls on
    its way out, so the quoted credit does not stay held for good. Only a
    'reserved' hold is released: a 'pending' one is a charge the provider could
    not yet confirm and may still be owed, and a settled or released one is
    already closed. The state change is one conditional UPDATE, so two
    releases of the same hold (a failing run and the boot sweep) write the
    ledger once.

    Returns the reservation's state afterwards, or None when there is no such
    reservation (a free run has none; callers need not check first).
    """
    if not res_id:
        return None
    r = conn.execute("SELECT user_id,currency,state FROM reservations WHERE id=?",
                     (res_id,)).fetchone()
    if not r:
        return None
    cur = conn.execute("UPDATE reservations SET state='released',updated_at=? "
                       "WHERE id=? AND state='reserved'", (now(), res_id))
    if (getattr(cur, "rowcount", 0) or 0) == 1:
        _entry(conn, r["user_id"], "release", 0.0, r["currency"], None, None, reason)
        conn.commit()
        return "released"
    return _get(conn, res_id)["state"]


def ledger_entries(conn, user_id):
    rows = conn.execute("SELECT * FROM ledger WHERE user_id=? ORDER BY created_at",
                        (user_id,))
    return [dict(r) for r in rows]


def reservation(conn, res_id):
    return _get(conn, res_id)


# ---- internals -----------------------------------------------------------------

def _get(conn, res_id):
    r = conn.execute("SELECT * FROM reservations WHERE id=?", (res_id,)).fetchone()
    if not r:
        raise KeyError("no reservation %s" % res_id)
    return dict(r)


def _claim_state(conn, res_id, state):
    """Move an OPEN reservation to `state`. True only for the caller whose
    statement changed it; one that lost the race to another process gets
    False and must not act on the reservation."""
    cur = conn.execute(
        "UPDATE reservations SET state=?,updated_at=? WHERE id=? AND state IN (?,?)",
        (state, now(), res_id) + _OPEN)
    return cur.rowcount == 1


def _set_state(conn, res_id, state):
    conn.execute("UPDATE reservations SET state=?,updated_at=? WHERE id=?",
                 (state, now(), res_id))


def _debit(conn, user_id, cost, currency, res):
    """Debit the settled cost. Never clamps.

    The only legitimate way a balance goes negative is a final cost above the
    estimate we held, and we absorb that: the run already happened, so
    refusing the debit would leave the ledger disagreeing with reality. The
    row therefore says so, with both numbers, and an `absorbed` charge is
    greppable - a negative balance without one is a bug.
    """
    held = float(res.get("amount") or 0.0)
    note = "reservation %s" % res["id"]
    if cost > held:
        note = ("reservation %s absorbed overage %.2f: estimate %.2f final %.2f"
                % (res["id"], cost - held, held, cost))
    conn.execute("INSERT OR IGNORE INTO balances(user_id,currency,amount) VALUES(?,?,0)",
                 (user_id, currency))
    conn.execute("UPDATE balances SET amount=amount-? WHERE user_id=?",
                 (cost, user_id))
    _entry(conn, user_id, "charge", -cost, currency, None, res.get("job_id"),
           note)


def _entry(conn, user_id, kind, delta, currency, book_id, job_id, note,
           entry_id=""):
    conn.execute(
        "INSERT INTO ledger(id,user_id,kind,delta,currency,book_id,job_id,note,created_at)"
        " VALUES(?,?,?,?,?,?,?,?,?)",
        (entry_id or uuid.uuid4().hex, user_id, kind, delta, currency, book_id or "",
         job_id or "", note or "", now()))


def settle_run(conn, storage, speech, book_id, todo, rules, voice, model, speed,
               res_id, fresh, cred, job_id):
    """Charge a finished run for the text it actually voiced.

    One implementation for the two places a run can end: the request process
    that started it, and a render job in its own process (python3 -m
    host.renderjob) that picked the row up later. The reservation was made by
    the request and remembered on the job row, so this only has to do the same
    arithmetic in both places. settle() ignores a reservation that is already
    terminal, so a retried run cannot charge twice.
    """
    from host import jobs as _jobs          # local: accounting must stay importable
    if not res_id:
        return None
    try:
        remaining = _jobs.stale_book_chars(conn, storage, speech, book_id, todo,
                                           rules, voice, model, speed)
    except Exception as e:
        # A charge has to be measured. Taking `remaining` as 0 here billed the
        # whole quote, voiced or not, in silence. Unmeasured is charged what a
        # failed run is charged: nothing. The hold goes back, the provider is
        # not told of a charge, and the reason is on the ledger and stderr.
        why = "could not measure run %s: %s: %s" % (job_id, type(e).__name__, e)
        print("fireside: settle_run " + why, file=sys.stderr)
        return release_unsettled(conn, res_id, why[:250])
    actual = max(0, int(fresh or 0) - int(remaining or 0))
    rep = speech.report({"chars_actual": actual, "cred": cred, "job_id": job_id,
                         "sale": True})
    return settle(conn, res_id, rep)
