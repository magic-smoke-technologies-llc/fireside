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


_APOSTROPHE = str.maketrans("", "", "\'\u2019\u2018\"`")
_DOUBLED = re.compile(r"(.)\1+")


def _fx_key(text: str) -> str:
    """A repeated line's identity, tolerant of the typos dumps really carry.

    The same stamp is not always typed the same way twice: one of Cat's files
    writes the work's title as "Willing" on every chapter but one, where it is
    "Wiling", and that single chapter came back as a duplicate. Repeating a
    letter and an apostrophe are the two differences that do not change which
    line is meant, so they are the two this forgives.
    """
    t = _key(text).translate(_APOSTROPHE)
    return _DOUBLED.sub(r"\1", t)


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
        for text in {_fx_key(b.get("text")) for b in ch["blocks"]}:
            if text:
                seen[text] = seen.get(text, 0) + 1
    return {t for t, n in seen.items() if n > 1 and len(t) <= FIXTURE_MAX}


# AO3 writes the chapter's blurb above its prose: "Chapter summary:" and a
# line or two about what happens. That is the page's field, not the chapter, so
# a copy of a chapter holding nothing but rules, the blurb and the work's title
# repeated over it has no words of its own.
_SUMMARY = re.compile(r"(?i)^\s*(?:chapter\s+)?summary\s*:")


def _is_summary(text: str) -> bool:
    return bool(_SUMMARY.match((text or "").lstrip()))


def _extends(short: str, long: str) -> bool:
    """Is one heading the other with more on the same title?

    "Chapter 2" and "Chapter 2: Cold Water" are one chapter announced twice:
    the dump writes the full title over the blurb and the bare number over the
    prose. The boundary matters, or "Chapter 2" would swallow "Chapter 20".
    """
    if not short or not long or short == long:
        return False
    if len(short) > len(long):
        short, long = long, short
    if not long.startswith(short):
        return False
    return not long[len(short)].isalnum()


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
        if not t or _RULE.match(t) or _fx_key(t) in fixtures or _is_summary(t):
            continue
        return True
    return False


# A chapter's announcement is a heading, a rule, sometimes the blurb, and the
# work's title dropped in over it. It never runs to a chapter's length, so a
# copy bounded by this is an announcement even when it carries a sentence or
# two; longer than this, a chapter that starts with a rule is a real chapter.
ANNOUNCE_MAX_WORDS = 200


def _carryable(blocks, fixtures):
    """What an announcement holds that is not the announcement itself.

    A rule, the work's title stamped over every chapter, the blurb, and any
    line that is itself a heading are the announcement. Anything else - an
    end note, a dedication, a line the author put between the heading and the
    prose - is written material and travels to the chapter it belongs to.
    """
    out = []
    for b in blocks:
        t = (b.get("text") or "").strip()
        if not t or _RULE.match(t) or _fx_key(t) in fixtures or _is_summary(t):
            continue
        if heading_of(t) is not None:
            continue
        out.append({"id": b.get("id", ""), "text": b.get("text")})
    return out


def _named_after_numbered(title: str, other: str) -> bool:
    """"Chapter 46" then "Epilogue": the number announced, the name written.

    A dump announces the chapter by number and then gives the section its own
    title, so the last chapter of the file reads `Chapter 46`, a rule, the
    work title, `Chapter 46` again, then `Epilogue`. Counting the section
    under its name is what AO3 does, so the announcement belongs to it.
    """
    return bool(_SECTION.match(title or "") and _NAMED.match(other or ""))


def _owner(out, i, fixtures):
    """Index of the chapter an announcement at i belongs to, or None.

    The owner is the next chapter that has words in it and whose title is the
    same section: the same title, a longer form of it ("Chapter 2" over the
    prose for "Chapter 2: Cold Water" over the blurb), or the name a numbered
    chapter turned out to have.
    """
    key = _key(out[i]["title"])
    for j in range(i + 1, len(out)):
        other = out[j]
        if not _has_words(other, fixtures):
            continue
        okey = _key(other["title"])
        if (okey == key or _extends(key, okey)
                or _named_after_numbered(out[i]["title"], other["title"])):
            return j
    return None


def _is_announcement(ch, fixtures) -> bool:
    """Is this chapter a second announcement of one the file states again?"""
    blocks = ch["blocks"]
    if not blocks:
        return True                       # nothing under a heading at all
    if ch.get("words", 0) > ANNOUNCE_MAX_WORDS:
        return False                      # too long to be an announcement
    if _RULE.match((blocks[0].get("text") or "").strip()):
        return True                       # a rule straight under the heading
    return not _has_words(ch, fixtures)    # nothing but stamps and blurb


def without_contents(out):
    """Drop a hollow copy of a chapter the file carries twice.

    A text dump can open with its own chapter list: the titles stand together
    at the top, then the work starts and every title appears again over its own
    prose. Read literally that is the book twice, the first copy blank, and the
    shelf shows every chapter two times over. Same shape one line at a time: a
    heading broken over two lines ("Chapter 2", then "Chapter 2: Cold Water")
    leaves the first one with nothing under it. Same shape once per chapter:
    the heading, a rule, the work's title and the chapter's blurb standing
    alone before the heading is written again over the prose - and, in Cat's
    files of 01-02, that copy sometimes also holds the author's note.

    A chapter is dropped only when the file states that section again later
    over prose, and the copy holds nothing worth keeping: it is empty, it is
    nothing but rules, stamps and blurb, or it starts with a rule and runs
    shorter than any chapter does. Whatever the copy holds that is written
    material travels to the chapter it belongs to, so nothing written leaves
    the file and no chapter boundary survives without its words.
    """
    fixtures = _fixtures(out)
    drop = set()
    carry = {}
    for i, ch in enumerate(out):
        if not ch["title"]:
            continue
        j = _owner(out, i, fixtures)
        if j is None or not _is_announcement(ch, fixtures):
            continue
        drop.add(i)
        blocks = _carryable(ch["blocks"], fixtures)
        if blocks:
            carry.setdefault(j, []).extend(blocks)
    keep = []
    for i, ch in enumerate(out):
        if i in drop:
            continue
        extra = carry.get(i)
        if extra:
            blocks = extra + ch["blocks"]
            ch = {"title": ch["title"], "blocks": blocks,
                  "words": sum(len((b.get("text") or "").split())
                               for b in blocks)}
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