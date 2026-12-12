"""Voice-server connections, kept on the server.

A connection is one configured way to reach a speech provider: an Azure key, the
local Kokoro, the tower. They live here, not in a browser, so a user never holds
a key and an admin sets one up once for the whole household.

Two scopes:

  system    set by an admin. every signed-in user may use it, may override its
            non-secret fields, and may switch it off for themselves. only an
            admin changes the stored values.
  personal  owned by one user, and visible only to them.

A secret is never returned by a listing: the caller sees the field name and
whether it is set. The one place a secret is materialised is `resolve`, which
runs in-process and hands the merged settings straight to the provider.
"""

import json
import uuid

from host.db import now

SYSTEM = "system"
PERSONAL = "personal"


def _loads(s):
    try:
        return json.loads(s or "{}")
    except ValueError:
        return {}


def audience(conn, conn_id):
    """The accounts a shared connection is narrowed to. Empty means everyone.

    A shared server is for the household by default. When the admin names
    people, only they see it; an empty list is the old behaviour and is kept
    as the meaning of "everyone", so an existing row needs no migration.

    Only ids that still name an account count. A list left naming nobody but
    accounts that are gone would otherwise hide the server from everyone, with
    no box on the admin's page to clear.
    """
    return [r["user_id"] for r in conn.execute(
        "SELECT a.user_id FROM connection_audience a "
        "JOIN users u ON u.id=a.user_id WHERE a.connection_id=? "
        "ORDER BY a.user_id", (conn_id,))]


def _write_audience(conn, conn_id, user_ids):
    """Replace the list inside the caller's transaction; the caller commits."""
    conn.execute("DELETE FROM connection_audience WHERE connection_id=?",
                 (conn_id,))
    for u in dict.fromkeys(user_ids or []):
        if u:
            conn.execute("INSERT INTO connection_audience(connection_id,user_id)"
                         " VALUES(?,?)", (conn_id, u))


def set_audience(conn, conn_id, user_ids):
    """Replace the people a shared connection is narrowed to."""
    _write_audience(conn, conn_id, user_ids)
    conn.commit()


def get(conn, conn_id):
    r = conn.execute("SELECT * FROM connections WHERE id=?", (conn_id,)).fetchone()
    if not r:
        return None
    return {"id": r["id"], "owner_id": r["owner_id"], "scope": r["scope"],
            "provider": r["provider"], "label": r["label"], "data": _loads(r["data"]),
            "shared_with": audience(conn, conn_id)}


def list_for(conn, uid, is_admin=False):
    """Every connection a user may see: shared ones (everyone, or the people an
    admin named), plus their own."""
    rows = conn.execute(
        "SELECT * FROM connections WHERE scope=? OR owner_id=? "
        "ORDER BY scope, provider, label, id", (SYSTEM, uid)).fetchall()
    narrowed = {}
    ids = [r["id"] for r in rows if r["scope"] == SYSTEM]
    if ids:
        marks = ",".join("?" * len(ids))
        for a in conn.execute(
                "SELECT a.connection_id,a.user_id FROM connection_audience a "
                "JOIN users u ON u.id=a.user_id "
                "WHERE a.connection_id IN (%s)" % marks, tuple(ids)).fetchall():
            narrowed.setdefault(a["connection_id"], set()).add(a["user_id"])
    out = []
    for r in rows:
        shared = narrowed.get(r["id"])
        if r["scope"] == SYSTEM and shared and uid not in shared and not is_admin:
            continue
        c = {"id": r["id"], "owner_id": r["owner_id"], "scope": r["scope"],
             "provider": r["provider"], "label": r["label"], "data": _loads(r["data"]),
             "shared_with": sorted(shared or ()),
             "mine": r["owner_id"] == uid, "system": r["scope"] == SYSTEM}
        ov = conn.execute("SELECT enabled,data FROM connection_overrides "
                          "WHERE user_id=? AND connection_id=?", (uid, r["id"])).fetchone()
        c["override"] = _loads(ov["data"]) if ov else {}
        c["enabled"] = True if not ov or ov["enabled"] is None else bool(ov["enabled"])
        out.append(c)
    return out


def may_use(c, uid, is_admin=False):
    if c is None:
        return False
    if c["scope"] == SYSTEM:
        if is_admin:
            return True
        named = c.get("shared_with") or []
        return (not named) or (uid in named)
    return c["owner_id"] == uid or bool(is_admin)


def may_edit(c, uid, is_admin=False):
    if c is None:
        return False
    if c["scope"] == SYSTEM:
        return bool(is_admin)
    return c["owner_id"] == uid


def upsert(conn, owner_id, provider, label, data, scope=PERSONAL, conn_id=None,
           shared_with=None):
    """Create a connection, or update one in place.

    An update merges: a field sent empty (or absent) keeps its stored value, so
    saving a form that does not re-type a secret never blanks it.

    `shared_with`, when given, replaces the audience list in the same commit as
    the row: a server must never be shared with everyone, not even for the
    moment between writing its scope and writing who it is for. None leaves
    the list alone.
    """
    if conn_id:
        cur = get(conn, conn_id)
        if cur is None:
            raise KeyError("no connection %s" % conn_id)
        merged = dict(cur["data"])
        for k, v in (data or {}).items():
            if v not in (None, ""):
                merged[k] = v
        conn.execute("UPDATE connections SET provider=?,label=?,data=?,scope=?,updated_at=? "
                     "WHERE id=?",
                     (provider or cur["provider"],
                      cur["label"] if label is None else label,
                      json.dumps(merged), scope or cur["scope"], now(), conn_id))
        if shared_with is not None:
            _write_audience(conn, conn_id, shared_with)
        conn.commit()
        return conn_id
    cid = uuid.uuid4().hex
    conn.execute("INSERT INTO connections"
                 "(id,owner_id,scope,provider,label,data,created_at,updated_at)"
                 " VALUES(?,?,?,?,?,?,?,?)",
                 (cid, owner_id, scope, provider, label or "", json.dumps(data or {}),
                  now(), now()))
    if shared_with is not None:
        _write_audience(conn, cid, shared_with)
    conn.commit()
    return cid


def delete(conn, conn_id):
    conn.execute("DELETE FROM connections WHERE id=?", (conn_id,))
    conn.execute("DELETE FROM connection_overrides WHERE connection_id=?", (conn_id,))
    conn.execute("DELETE FROM connection_audience WHERE connection_id=?", (conn_id,))
    conn.commit()


def set_override(conn, uid, conn_id, enabled=None, data=None):
    row = conn.execute("SELECT enabled,data FROM connection_overrides "
                       "WHERE user_id=? AND connection_id=?", (uid, conn_id)).fetchone()
    cur_enabled = True if not row or row["enabled"] is None else bool(row["enabled"])
    cur_data = _loads(row["data"]) if row else {}
    if enabled is not None:
        cur_enabled = bool(enabled)
    for k, v in (data or {}).items():
        if v not in (None, ""):
            cur_data[k] = v
    conn.execute(
        "INSERT OR REPLACE INTO connection_overrides"
        "(user_id,connection_id,enabled,data,updated_at) VALUES(?,?,?,?,?)",
        (uid, conn_id, 1 if cur_enabled else 0, json.dumps(cur_data), now()))
    conn.commit()


def resolve(conn, uid, conn_id):
    """The effective settings for one render. Secrets materialise here only."""
    c = get(conn, conn_id)
    if c is None:
        return None
    row = conn.execute("SELECT enabled,data FROM connection_overrides "
                       "WHERE user_id=? AND connection_id=?", (uid, conn_id)).fetchone()
    if row and row["enabled"] is not None and not bool(row["enabled"]):
        return None
    merged = dict(c["data"])
    if row:
        merged.update(_loads(row["data"]))
    return merged


# How the player reads along. Highlight is the sentence mark; scroll follows
# it, either always (center) or only when it leaves the screen (follow).
READING_DEFAULTS = {"highlight": True, "scroll": True, "mode": "follow"}
READING_MODES = ("center", "follow")

# Themes the client can draw. Kept here, not in the UI alone, because a stored
# value from an older or a hand-edited client must not become an attribute the
# page cannot render: an unknown theme would be a page with no colours at all.
THEMES = ("light", "dark", "hc", "cvd")


def theme_value(raw):
    """A theme name, or '' for follow-this-device."""
    return raw if raw in THEMES else ""


def reading_prefs(raw, base=None):
    """One reading-preferences bag, defaults filled in.

    Unknown keys are dropped and a mode nobody offers falls back, so a stored
    value from an older or a hand-edited client cannot leave the player in a
    state with no behaviour.
    """
    out = dict(READING_DEFAULTS if base is None else base)
    if not isinstance(raw, dict):
        return out
    for k in ("highlight", "scroll"):
        if k in raw:
            out[k] = bool(raw[k])
    if "mode" in raw:
        out["mode"] = raw["mode"] if raw["mode"] in READING_MODES else out["mode"]
    return out


def get_prefs(conn, uid):
    r = conn.execute("SELECT default_connection_id,default_voice,reading,theme,"
                     "name_pattern FROM user_prefs WHERE user_id=?",
                     (uid,)).fetchone()
    reading = _loads(r["reading"]) if r else {}
    return {"default_connection_id": (r["default_connection_id"] if r else "") or "",
            "default_voice": (r["default_voice"] if r else "") or "",
            "reading": reading_prefs(reading),
            "name_pattern": (r["name_pattern"] if r else "") or "",
            "theme": theme_value(r["theme"] if r else "")}


def get_name_pattern(conn, uid):
    """Just the naming pattern: how the shelf names a book, or '' for titles."""
    if not uid:
        return ""
    try:
        r = conn.execute("SELECT name_pattern FROM user_prefs WHERE user_id=?",
                         (uid,)).fetchone()
    except Exception:          # a database from before the column existed
        return ""
    return ((r["name_pattern"] if r else "") or "").strip()


def get_theme(conn, uid):
    """Just the theme, for the page render, which has no other business here."""
    if not uid:
        return ""
    try:
        r = conn.execute("SELECT theme FROM user_prefs WHERE user_id=?",
                         (uid,)).fetchone()
    except Exception:      # a database from before the column existed
        return ""
    return theme_value(r["theme"] if r else "")


def set_prefs(conn, uid, connection_id=None, voice=None, reading=None, theme=None,
              name_pattern=None):
    """None leaves a field alone; "" clears it."""
    cur = get_prefs(conn, uid)
    cid = cur["default_connection_id"] if connection_id is None else connection_id
    v = cur["default_voice"] if voice is None else voice
    th = cur["theme"] if theme is None else theme_value(theme)
    # carry `pron` and `reading` through: INSERT OR REPLACE drops any column
    # left out of the list, so saving a default voice must not wipe either.
    row = conn.execute("SELECT pron,reading FROM user_prefs WHERE user_id=?", (uid,)).fetchone()
    bag = (row["pron"] if row and row["pron"] else "") or ""
    rd = (row["reading"] if row and row["reading"] else "") or ""
    if reading is not None:
        rd = json.dumps(reading_prefs(reading, cur["reading"]))
    # carry the naming pattern too, for the same reason as pron and reading:
    # INSERT OR REPLACE forgets every column the list leaves out.
    prow = conn.execute("SELECT name_pattern FROM user_prefs WHERE user_id=?",
                        (uid,)).fetchone()
    pat = ((prow["name_pattern"] if prow and prow["name_pattern"] else "") or "")
    if name_pattern is not None:
        pat = " ".join(str(name_pattern).split())[:200]
    conn.execute(
        "INSERT OR REPLACE INTO user_prefs"
        "(user_id,default_connection_id,default_voice,pron,reading,theme,"
        "name_pattern,updated_at) VALUES(?,?,?,?,?,?,?,?)",
        (uid, cid or "", v or "", bag, rd, th, pat, now()))
    conn.commit()

