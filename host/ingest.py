"""Ingest keys: a per-account token that lets an outside tool add books.

The door is for automation the account owner runs themselves - a download
client finishing a book, a folder watcher, a script. It is deliberately narrow:
a key names one account and opens exactly one route, POST /ingest. It is not a
session, so it cannot read a shelf, render, or change anything.

A key is random and stored only as a hash, so the database alone cannot be
replayed against the door. The plaintext is shown once, when it is minted, and
revoking a key is deleting its row.
"""

import hashlib
import secrets

from host.db import now

PREFIX = "fsk_"
TOKEN_BYTES = 32
MAX_LEN = 128


def _hash(token):
    return hashlib.sha256((token or "").strip().encode("utf-8")).hexdigest()


def looks_like(token):
    t = (token or "").strip()
    return t.startswith(PREFIX) and len(PREFIX) < len(t) <= MAX_LEN


def mint(conn, user_id, label=""):
    """Create a key for `user_id`. This is the only time it exists in clear."""
    token = PREFIX + secrets.token_urlsafe(TOKEN_BYTES)
    conn.execute(
        "INSERT INTO ingest_keys(token_hash,user_id,label,created_at,last_used_at)"
        " VALUES(?,?,?,?,?)",
        (_hash(token), user_id, (label or "").strip()[:64], now(), ""))
    conn.commit()
    return token


def user_for(conn, token, touch=True):
    """The account a presented key belongs to, or '' when it names none."""
    if not looks_like(token):
        return ""
    h = _hash(token)
    row = conn.execute("SELECT user_id FROM ingest_keys WHERE token_hash=?",
                       (h,)).fetchone()
    if not row:
        return ""
    uid = row["user_id"] if isinstance(row, dict) else row[0]
    if uid and touch:
        conn.execute("UPDATE ingest_keys SET last_used_at=? WHERE token_hash=?",
                     (now(), h))
        conn.commit()
    return uid or ""


def keys(conn, user_id):
    """Every key this account holds, addressed by a short public id."""
    rows = conn.execute(
        "SELECT token_hash,label,created_at,last_used_at FROM ingest_keys"
        " WHERE user_id=? ORDER BY created_at DESC", (user_id,)).fetchall()
    out = []
    for r in rows:
        d = r if isinstance(r, dict) else {"token_hash": r[0], "label": r[1],
                                           "created_at": r[2], "last_used_at": r[3]}
        out.append({"id": (d.get("token_hash") or "")[:12],
                    "label": d.get("label") or "",
                    "created_at": d.get("created_at") or "",
                    "last_used_at": d.get("last_used_at") or ""})
    return out


def revoke(conn, user_id, key_id):
    """Delete the key whose public id is `key_id`. Returns how many went."""
    key_id = (key_id or "").strip()
    if len(key_id) < 6:
        return 0
    rows = conn.execute("SELECT token_hash FROM ingest_keys WHERE user_id=?",
                        (user_id,)).fetchall()
    n = 0
    for r in rows:
        h = r["token_hash"] if isinstance(r, dict) else r[0]
        if (h or "").startswith(key_id):
            n += conn.execute(
                "DELETE FROM ingest_keys WHERE token_hash=? AND user_id=?",
                (h, user_id)).rowcount or 0
    conn.commit()
    return n
