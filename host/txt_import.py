"""Plain text -> chapters of paragraphs, for a .txt a person already has.

Nothing is deleted: every paragraph a person wrote is a block, because they are
about to pay characters for whatever survives. The only judgement made here is
where a chapter begins, and it is made conservatively: a line counts as a
heading only when it stands alone and looks like one.

Two real-world shapes drive the rules:

1. Hard-wrapped prose. A text file exported from a word processor wraps at 70
   or 80 columns, so every line ends mid-sentence. If those lines were kept
   apart, the narrator would pause at every line break. A paragraph whose lines
   (but the last) are all full is joined back into one line; a paragraph of
   short lines is left alone, which is what verse and lists need.

2. A heading that is a sentence. "Chapter 1 was the worst of them" is prose
   that happens to start with the word Chapter, so a heading must either end
   after the number or continue with a separator and a title.
"""

import hashlib
import os
import re

from host import textdecode

_NAME = re.compile(r"[ _]+")
_NUM = r"(?:\d{1,3}|[ivxlcdm]{1,7}|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|thirteen|fourteen|fifteen|sixteen|seventeen|eighteen|nineteen|twenty)"
# After the number comes either a separator and a title ("Chapter 1: The Fall")
# or nothing but punctuation ("Chapter I.", "CHAPTER II.", "Chapter I.]"), which
# is how Gutenberg and a lot of exported text files write it.
_TRAIL = r"[.:\]\)\u2013\u2014\-]*"
_CHAPTER = re.compile(r"(?i)^(?:chapter|part|book)\s+" + _NUM +
                      r"(?:\s*[:.\-\u2013\u2014]\s*\S.*|\s*" + _TRAIL + r"\s*)$")
_NAMED = re.compile(r"(?i)^(?:prologue|epilogue|interlude|foreword|afterword)"
                    r"(?:\s*[:.\-\u2013\u2014]\s*\S.*|\s*" + _TRAIL + r"\s*)$")

# Project Gutenberg says where the book is. Taking that at its word is not a
# guess, and it keeps the licence and the header stamp out of the narration.
_PG_START = re.compile(r"(?im)^\*\*\*\s*START OF (?:THE|THIS) PROJECT GUTENBERG EBOOK.*$")
_PG_END = re.compile(r"(?im)^\*\*\*\s*END OF (?:THE|THIS) PROJECT GUTENBERG EBOOK.*$")
_MARKDOWN = re.compile(r"^#{1,6}\s+(\S.*?)\s*#*$")
# A line this long is a wrapped line of prose, not a line of verse.
FULL_LINE = 40
MAX_HEADING = 80


def heading_of(line: str):
    """The chapter title this line opens, or None.

    Kept whole ("Chapter 1: The Fall") because that is what the player shows
    and what a person scans for.
    """
    s = (line or "").strip()
    if not s or len(s) > MAX_HEADING:
        return None
    m = _MARKDOWN.match(s)
    if m:
        return m.group(1).strip()
    if _CHAPTER.match(s) or _NAMED.match(s):
        # "Chapter I.]" is the caption in a Gutenberg scan; the bracket is not
        # part of the title the reader sees.
        return s.rstrip(" .:])-\u2013\u2014").strip()
    return None


def _unwrap(lines):
    """One paragraph's lines -> its text, rejoining hard-wrapped prose."""
    if len(lines) > 1 and all(len(l.strip()) >= FULL_LINE for l in lines[:-1]):
        return " ".join(l.strip() for l in lines)
    return "\n".join(lines)


def paragraphs(chunk: str):
    """Blank-line separated paragraphs, hard wraps undone."""
    out = []
    for para in re.split(r"\n{2,}", (chunk or "").strip()):
        if not para.strip():
            continue
        out.append(_unwrap(para.split("\n")).strip())
    return [p for p in out if p]


def title_from(filename: str) -> str:
    """The file's own name, made presentable: no folder, no extension, no
    underscores. A title the reader can edit beats a guess at one."""
    base = os.path.basename((filename or "").replace("\\", "/"))
    stem = os.path.splitext(base)[0] if "." in base else base
    stem = _NAME.sub(" ", stem).strip(" .-")
    return stem[:200]


def _key(title: str) -> str:
    return re.sub(r"\s+", " ", (title or "")).strip().casefold()


_SECTION = re.compile(r"(?i)^(?:chapter|part|book)\b")
# A rule a person drew across the page: dashes, equals, stars, underscores.
# Only punctuation, so it cannot swallow a sentence that happens to be short.
_RULE = re.compile(r"^[^\w]{3,}$")
# A line long enough to be prose is not a stamp repeated on every chapter.
FIXTURE_MAX = 120


def _fixtures(out):
    """Lines that stand in more than one chapter: a stamp, not writing.

    Cat's AO3 dump repeats the work's own title between each chapter heading
    (`Chapter 1`, a rule, the work title, `Chapter 1` again, then the prose),
    so the copy that has no prose in it still holds two blocks and is not
    empty in the literal sense. Whether a line recurs is something the file
    itself can be asked, which is sturdier than guessing at its shape.
    """
    seen = {}
    for ch in out:
        for text in {_key(b.get("text")) for b in ch["blocks"]}:
            if text:
                seen[text] = seen.get(text, 0) + 1
    return {t for t, n in seen.items() if n > 1 and len(t) <= FIXTURE_MAX}


# A story page saved as text opens with the work's own record: "Rating: Mature",
# "Tags: Harry Time Travels Back To The Past, Slash", "Words: 233,425". Those
# lines are the page's fields, not the book's first paragraph, and a reader
# that narrates them reads the metadata out loud.
_META = re.compile(r"(?i)^([a-z][a-z0-9 /'&.-]{0,24}):\s*(.*)$")
_META_KEYS = {
    "rating", "warnings", "warning", "archive warning", "category",
    "fandom", "fandoms", "relationships", "relationship", "characters",
    "character", "tags", "additional tags", "language", "published",
    "updated", "updated/completed", "words", "chapters", "comments",
    "kudos", "bookmarks", "hits", "summary", "notes", "series",
    "collections", "stats", "status", "completed",
}


def _is_card(ch) -> bool:
    """Is this leading chapter the work's record rather than its opening?"""
    if ch["title"]:
        return False
    keys = set()
    for b in ch["blocks"]:
        for line in (b.get("text") or "").split("\n"):
            m = _META.match(line.strip())
            if m and m.group(1).strip().casefold() in _META_KEYS:
                keys.add(m.group(1).strip().casefold())
    return len(keys) >= 3


def without_card(out):
    """Drop a leading metadata card: the work's record, not a chapter.

    Counted, not guessed at: three different field names a story page writes,
    standing before the first heading. A dedication, a title page or a part
    divider does not carry a run of fields, so it stays where the reader can
    see it.
    """
    if out and _is_card(out[0]):
        return out[1:]
    return out


def _has_words(ch, fixtures) -> bool:
    """Is there anything in this chapter a narrator would read out?"""
    for b in ch["blocks"]:
        t = (b.get("text") or "").strip()
        if not t or _RULE.match(t) or _key(t) in fixtures:
            continue
        return True
    return False


def without_contents(out):
    """Drop a hollow copy of a chapter the file carries twice.

    A text dump can open with its own chapter list: the titles stand together
    at the top, then the work starts and every title appears again over its own
    prose. Read literally that is the book twice, the first copy blank, and the
    shelf shows every chapter two times over. Same shape one line at a time: a
    heading broken over two lines ("Chapter 2", then "Chapter 2: Cold Water")
    leaves the first one with nothing under it. Same shape once per chapter:
    the heading, a rule, and the work's title standing alone before the heading
    is written again over the prose.

    A chapter is dropped only when it holds no words at all - every block is a
    rule or a line the file repeats - and a chapter that does have words
    carries the same title, or a longer one that begins with it. Nothing a
    person wrote leaves the file: the words of the book are never touched, and
    what goes is a copy of a heading with nothing under it.
    """
    fixtures = _fixtures(out)
    keep = []
    for i, ch in enumerate(out):
        title = ch["title"]
        if title and not _has_words(ch, fixtures):
            later = out[i + 1:]
            key = _key(title)
            same = any(_key(o["title"]) == key and _has_words(o, fixtures)
                       for o in later)
            nxt = later[0] if later else None
            longer = bool(
                nxt and _has_words(nxt, fixtures) and _SECTION.match(title)
                and len(_key(nxt["title"])) > len(key)
                and _key(nxt["title"]).startswith(key))
            if same or longer:
                continue
        keep.append(ch)
    return keep


def extract(data: bytes, filename: str = "") -> dict:
    """A .txt -> a draft: title, identity, chapters of blocks, words.

    The identity is the words, not the bytes, so the same story saved twice
    under two names is a replace rather than a second copy on the shelf.
    """
    text = textdecode.normalise(textdecode.decode(data))
    m = _PG_START.search(text)
    if m:
        text = text[m.end():]
    m = _PG_END.search(text)
    if m:
        text = text[:m.start()]
    if not text.strip():
        raise textdecode.NotText("there is no text in this file")

    chapters = []
    cur = {"title": "", "lines": []}
    for line in text.split("\n"):
        h = heading_of(line)
        if h is not None:
            if cur["lines"] or cur["title"]:
                chapters.append(cur)
            cur = {"title": h, "lines": []}
            continue
        cur["lines"].append(line)
    chapters.append(cur)

    out = []
    for ch in chapters:
        paras = paragraphs("\n".join(ch["lines"]))
        if not paras and not ch["title"]:
            continue
        blocks = [{"id": "c%db%d" % (len(out), i), "text": p}
                  for i, p in enumerate(paras)]
        out.append({"title": ch["title"], "blocks": blocks,
                    "words": sum(len(p.split()) for p in paras)})
    out = without_contents(without_card(out))
    if not out:
        raise textdecode.NotText("there is no text in this file")

    return {
        "title": title_from(filename),
        "author": "",
        "identity": "txt:sha:" + hashlib.sha256(text.encode("utf-8")).hexdigest(),
        "chapters": out,
        "flags": [],
        "words": sum(ch["words"] for ch in out),
        "chapter_source": "headings" if any(ch["title"] for ch in out) else "one",
    }