"""One author, one key.

Names arrive as whatever the epub said: "B. Arthur", "B Arthur", "Arthur, B.",
"Ursula K. Le Guin". Nothing in the library ever wrote them, so every list that
groups or matches by author got a different bucket for the same person. This
turns a display name into a comparison key.

The key is for matching only. The shelf still shows the spelling on the book;
this exists so two of those spellings land in one bucket instead of two.
"""

import re
import unicodedata

# Anything that is not a letter or a digit is a separator: periods in initials,
# commas in "Last, First", ampersands, apostrophes in O'Brien.
_SEP = re.compile(r"[^0-9a-z]+")
_INITIAL_RUN = re.compile(r"(?:\b[a-z]\s+)+[a-z]\b")


def author_key(name):
    """A stable comparison key for an author name. Never shown to anyone.

    - case folded and accent folded (Brontë and Bronte are one person)
    - punctuation dropped, so "B. Arthur" == "B Arthur"
    - "Arthur, B." flipped to "b arthur" before punctuation goes
    - runs of single letters joined, so "J. R. R. Tolkien" == "J.R.R. Tolkien"
    """
    raw = unicodedata.normalize("NFKD", str(name or ""))
    raw = "".join(c for c in raw if not unicodedata.combining(c))
    raw = raw.casefold()

    # "Last, First" -> "First Last". Only one comma, and only when both sides
    # have something in them: two commas is "Smith, John, Jr" and guessing is
    # worse than leaving it.
    parts = raw.split(",")
    if len(parts) == 2 and parts[0].strip() and parts[1].strip():
        raw = parts[1].strip() + " " + parts[0].strip()

    # keep '&' as the word it stands for before everything else is stripped
    raw = raw.replace("&", " and ")

    words = [w for w in _SEP.split(raw) if w]
    if not words:
        return ""
    key = " ".join(words)
    # "j r r tolkien" -> "jrr tolkien"
    return _INITIAL_RUN.sub(lambda m: m.group(0).replace(" ", ""), key)


# ---- naming --------------------------------------------------------------
# A book's name on the shelf is a pattern the reader sets, not a rewrite of the
# title. The stored title and author stay what the file said, so a pattern can
# be changed or cleared and nothing is lost; search, series and audio keys keep
# reading the same columns they always did. A reader's own title edit wins over
# the pattern for that book (see library.display_name).

import re as _re
from difflib import SequenceMatcher

NAME_TOKENS = ("author", "title", "series", "number", "year", "publisher", "tags")
DEFAULT_PATTERN = "{author} - [{series} {number}] - {title}"

_TOKEN = _re.compile(r"\{([a-z_]+)\}", _re.I)
_SEPCHARS = "-" + "\u2013\u2014" + ":,|/"


def fields_for(book, series=None):
    """The values a pattern can use, taken from one book.

    `series` is the book's first series membership: {"name": ..., "place": 1}.
    A number is padded to two digits because that is what sorts right in a
    list: 01, 02, 10.
    """
    b = book or {}
    sname, place = "", 0
    if series:
        sname = str(series.get("name") or "").strip()
        try:
            place = int(series.get("place") or 0)
        except (TypeError, ValueError):
            place = 0
    published = str(b.get("published") or "")
    ym = _re.search(r"(1[0-9]{3}|20[0-9]{2})", published)
    tags = b.get("tags") or []
    return {
        "author": str(b.get("author") or "").strip(),
        "title": str(b.get("title") or "").strip(),
        "series": sname,
        "number": ("%02d" % place) if place > 0 else "",
        "year": ym.group(1) if ym else "",
        "publisher": str(b.get("publisher") or "").strip(),
        "tags": ", ".join(str(t) for t in tags if t),
    }


def _segments(pattern):
    """Split on [ and ], so an optional group is one (True, text) segment."""
    segs, buf, inside = [], "", False
    for ch in pattern:
        if ch == "[" and not inside:
            if buf:
                segs.append((inside, buf))
            buf, inside = "", True
        elif ch == "]" and inside:
            segs.append((True, buf))
            buf, inside = "", False
        else:
            buf += ch
    if buf:
        segs.append((inside, buf))
    return segs


def _substitute(text, fields):
    """Replace {tokens}; report whether any of them came up empty."""
    empty = []

    def rep(m):
        v = fields.get(m.group(1).lower(), "")
        if not v:
            empty.append(m.group(1))
        return v

    return _TOKEN.sub(rep, text), bool(empty)


def _tidy(s):
    s = _re.sub(r"\s+", " ", s).strip()
    s = _re.sub(r"^(?:[" + _SEPCHARS + r"]\s*)+", "", s)
    s = _re.sub(r"(?:\s*[" + _SEPCHARS + r"])+$", "", s)
    s = _re.sub(r"\s*([" + _SEPCHARS + r"])(?:\s*[" + _SEPCHARS + r"])+\s*", r" \1 ", s)
    return s.strip()


def render_pattern(pattern, fields):
    """A book's shelf name from a pattern and its fields.

    Tokens outside brackets always render, even when empty. A [group] keeps its
    brackets and stands when every token inside it has a value; when any token
    in it is empty the whole group goes, brackets included. That is how a
    standalone book loses its "[Pern 01]" without leaving "[]" or a dangling
    dash behind. Anything unknown is left alone; an empty result falls back to
    the title.
    """
    pattern = (pattern or "").strip()
    if not pattern:
        return fields.get("title") or ""
    parts = []
    for inside, text in _segments(pattern):
        got, empty = _substitute(text, fields)
        if inside:
            if not empty:
                parts.append("[" + got + "]")
            continue
        parts.append(got)
    name = _tidy("".join(parts))
    return name or fields.get("title") or ""


# ---- same person? --------------------------------------------------------
# Eager (Chris, 12-12): ask more often. The answer is one tap and it is
# remembered as an alias or as "kept apart", so a wrong suggestion costs a
# moment and never comes back. A suggestion still has to agree on the surname
# and the shape of the first name, because a pair with nothing in common is
# noise, not a question. Every middle part has to match or be an initial of the
# other side's word ("Lois M." for "Lois McMaster"); a single-token name only
# matches a near-exact spelling.

def _tokens(key):
    return key.split(" ") if key else []


def _close(a, b, floor):
    if not a or not b:
        return False
    if a == b:
        return True
    if SequenceMatcher(None, a, b).ratio() >= floor:
        return True
    # an initial stands for the longer word when it is that word's first letter
    if len(a) == 1 and b.startswith(a):
        return True
    if len(b) == 1 and a.startswith(b):
        return True
    return False


def similarity(ka, kb):
    """0..1: how much two author keys look like one person. 0 = do not ask.

    Exact keys are 0 too: they are already one bucket, so there is nothing to
    merge and nothing to ask.
    """
    ka, kb = ka or "", kb or ""
    if not ka or not kb or ka == kb:
        return 0.0
    a, b = _tokens(ka), _tokens(kb)
    if len(a) < 2 or len(b) < 2:
        ca, cb = ka.replace(" ", ""), kb.replace(" ", "")
        if len(ca) < 3 or len(cb) < 3:
            return 0.0
        r = SequenceMatcher(None, ca, cb).ratio()
        return r if r >= 0.85 else 0.0
    if not _close(a[0], b[0], 0.7):
        return 0.0
    if not _close(a[-1], b[-1], 0.8):
        return 0.0
    ma, mb = a[1:-1], b[1:-1]
    if len(ma) == len(mb):
        for x, y in zip(ma, mb):
            if not _close(x, y, 0.8):
                return 0.0
    else:
        extra, short = (ma, mb) if len(ma) > len(mb) else (mb, ma)
        left = list(short)
        for t in extra:
            hit = next((i for i, s in enumerate(left) if _close(t, s, 0.8)), None)
            if hit is None:
                if len(t) == 1:
                    continue
                return 0.0
            left.pop(hit)
        if any(len(t) != 1 for t in left):
            return 0.0
    return round(SequenceMatcher(None, ka.replace(" ", ""),
                                 kb.replace(" ", "")).ratio(), 3)


def looks_like(ka, kb):
    return similarity(ka, kb) > 0


# ---- the account's own decisions -----------------------------------------

def aliases(conn, user_id):
    try:
        rows = conn.execute("SELECT from_key,to_name FROM author_aliases"
                            " WHERE user_id=?", (user_id,)).fetchall()
    except Exception:          # a database from before the table existed
        return {}
    return {(r["from_key"] if isinstance(r, dict) else r[0]):
            (r["to_name"] if isinstance(r, dict) else r[1]) for r in rows}


def kept_apart(conn, user_id):
    try:
        rows = conn.execute("SELECT a_key,b_key FROM author_kept_apart"
                            " WHERE user_id=?", (user_id,)).fetchall()
    except Exception:
        return set()
    return {(r["a_key"] if isinstance(r, dict) else r[0],
             r["b_key"] if isinstance(r, dict) else r[1]) for r in rows}


def remember_alias(conn, user_id, from_key, to_name):
    from_key = (from_key or "").strip()
    to_name = " ".join(str(to_name or "").split())[:255]
    if not from_key or not to_name or author_key(to_name) == from_key:
        return
    from host.db import now
    conn.execute("INSERT OR REPLACE INTO author_aliases"
                 "(user_id,from_key,to_name,created_at) VALUES(?,?,?,?)",
                 (user_id, from_key, to_name, now()))


def remember_different(conn, user_id, ka, kb):
    pair = tuple(sorted([ka or "", kb or ""]))
    if not pair[0] or pair[0] == pair[1]:
        return
    from host.db import now
    conn.execute("INSERT OR REPLACE INTO author_kept_apart"
                 "(user_id,a_key,b_key,created_at) VALUES(?,?,?,?)",
                 (user_id, pair[0], pair[1], now()))


def apply_alias(conn, user_id, book_id):
    """Rename a freshly stored book's author to the spelling this account chose.

    Returns the name now on the book (unchanged when there is no alias).
    """
    row = conn.execute("SELECT author FROM books WHERE id=?", (book_id,)).fetchone()
    author = (row["author"] if row else "") or ""
    want = aliases(conn, user_id).get(author_key(author))
    if not want or author_key(want) == author_key(author):
        return author
    conn.execute("UPDATE books SET author=? WHERE id=? AND user_id=?",
                 (want, book_id, user_id))
    conn.commit()
    return want


def groups(conn, user_id):
    """Every author spelling on this shelf, grouped by comparison key.

    One entry per key: the keeper is the spelling on the most books (ties go to
    the longest, then the alphabetically first, so the answer is stable), and
    `names` lists the spellings and how many books carry each.
    """
    rows = conn.execute("SELECT author, COUNT(*) c FROM books WHERE user_id=?"
                        " GROUP BY author", (user_id,)).fetchall()
    buckets = {}
    for r in rows:
        name = ((r["author"] if isinstance(r, dict) else r[0]) or "").strip()
        count = (r["c"] if isinstance(r, dict) else r[1]) or 0
        if not name:
            continue
        k = author_key(name)
        if not k:
            continue
        b = buckets.setdefault(k, {"key": k, "names": {}, "count": 0})
        b["names"][name] = b["names"].get(name, 0) + count
        b["count"] += count
    out = []
    for k, b in buckets.items():
        names = sorted(b["names"].items(), key=lambda x: (-x[1], -len(x[0]), x[0]))
        out.append({"key": k, "name": names[0][0], "count": b["count"],
                    "names": [{"name": n, "count": c} for n, c in names]})
    out.sort(key=lambda g: (-g["count"], g["name"].lower()))
    return out


def suggestions(conn, user_id, author="", limit=3, exclude_book=""):
    """Authors already on the shelf that look like `author`, most alike first.

    `author` empty means "all of them": every group is compared against every
    other, which is what the Authors page shows. Pairs the reader marked
    different are never offered again.
    """
    gs = groups(conn, user_id)
    if not gs:
        return []
    apart = kept_apart(conn, user_id)
    if author:
        target = author_key(author)
        if not target:
            return []
        found = []
        for g in gs:
            if g["key"] == target:
                continue
            score = similarity(target, g["key"])
            if score and tuple(sorted([target, g["key"]])) not in apart:
                found.append({"key": g["key"], "name": g["name"],
                              "count": g["count"], "score": score})
        found.sort(key=lambda x: (-x["score"], -x["count"]))
        return found[:limit]
    # every pair, cheap-prefiltered so a 500-author shelf is not 125k compares
    pairs = []
    by_len = sorted(gs, key=lambda g: len(g["key"]))
    for i, g in enumerate(by_len):
        for h in by_len[i + 1:]:
            if abs(len(g["key"]) - len(h["key"])) > max(3, int(0.3 * len(h["key"]))):
                continue
            if g["key"][0] != h["key"][0] and g["key"][-1] != h["key"][-1]:
                continue
            if tuple(sorted([g["key"], h["key"]])) in apart:
                continue
            score = similarity(g["key"], h["key"])
            if score:
                pairs.append({"a": g, "b": h, "score": score})
    pairs.sort(key=lambda p: -p["score"])
    return pairs


def merge(conn, user_id, from_names, to_name):
    """Fold every book under `from_names` onto the one spelling `to_name`.

    Only books this account holds are touched. The merge is remembered as an
    alias per source key, so a later import of the same misspelling lands on
    the chosen name without asking. Marks the books user_edited, because this
    is the reader's decision and a later ISBN lookup must not undo it.
    """
    to = " ".join(str(to_name or "").split())[:255]
    if not to:
        raise ValueError("a merge needs a name to keep")
    want = author_key(to)
    keys = set()
    for n in (from_names or []):
        k = author_key(n)
        if k:
            keys.add(k)
    if not keys:
        return {"moved": 0, "alias": []}
    rows = conn.execute("SELECT id,author FROM books WHERE user_id=?",
                        (user_id,)).fetchall()
    ids = [(r["id"] if isinstance(r, dict) else r[0])
           for r in rows
           if author_key((r["author"] if isinstance(r, dict) else r[1]) or "") in keys]
    for book_id in ids:
        conn.execute("UPDATE books SET author=?,user_edited=1 WHERE id=? AND user_id=?",
                     (to, book_id, user_id))
    for k in keys:
        if k != want:
            remember_alias(conn, user_id, k, to)
    conn.commit()
    return {"moved": len(ids), "alias": sorted(k for k in keys if k != want)}
