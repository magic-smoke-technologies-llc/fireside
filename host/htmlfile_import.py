"""A saved HTML page -> chapters of paragraphs, for the files AO3 hands you.

AO3's "Download -> HTML" is the work page itself with the skin inlined: a
#workskin, a #chapters container, one div per chapter with id="chapter-N", and
the prose in div.userstuff. The same shape arrives when somebody saves a work
page from their browser. So this reader looks for that shape first and falls
back to the page's largest text block only when the shape is not there.

It does not try to be a browser. The chapter text is what a voice can say, so
tags, summary, notes, kudos and the comment thread are left out of it: on AO3
the story is in div.userstuff and the preface's summary and notes are also
userstuff, which is why a chapter-scoped read is not optional. The one place
this reader guesses is the single-chapter page that has no #chapters container,
and there it takes the longest userstuff block, which is the story and not the
summary.
"""

import hashlib
import re

from host import textdecode
from host.textutil import clean_fragment, page_title, best_fragment, slice_element

# An AO3 chapter opens with a div carrying id="chapter-N".
_CHAPTER = re.compile(r'(?is)<div\b[^>]*\bid="chapter-\d+"[^>]*>')
_CHAPTERS_BOX = re.compile(r'(?is)<div\b[^>]*\bid="chapters"[^>]*>')
_WORKSKIN = re.compile(r'(?is)<div\b[^>]*\bid="workskin"[^>]*>')
_USERSTUFF = re.compile(r'(?is)<div\b[^>]*class="[^"]*\buserstuff\b[^"]*"[^>]*>(.*?)</div>')
_TITLE = re.compile(r'(?is)<h[1-6][^>]*class="[^"]*\btitle\b[^"]*"[^>]*>(.*?)</h[1-6]>')
_AUTHOR = re.compile(r'(?is)<a\b[^>]*\brel="author"[^>]*>(.*?)</a>')
# AO3 injects a screen-reader landmark at the top of a chapter body; the words
# survive tag-stripping and would be read aloud every time.
_LANDMARK = re.compile(r'(?is)<h[1-6][^>]*\blandmark\b[^>]*>.*?</h[1-6]>')
_WORK_ID = re.compile(r'/works/(\d+)/')
_HTML_HEAD = re.compile(rb'(?is)^\s*(?:<!doctype\s+html|<html|<body|<div|<head)')


def looks_like_html(data: bytes) -> bool:
    """True for bytes that are a web page rather than a story or a zip."""
    if not data:
        return False
    head = data[:4096]
    if head.startswith(b"PK\x03\x04") or head.startswith(b"%PDF"):
        return False
    return bool(_HTML_HEAD.match(head))


def _title_of(segment: str) -> str:
    m = _TITLE.search(segment or "")
    if not m:
        return ""
    return clean_fragment(m.group(1))[:160]


def _work_id(page: str) -> str:
    """The work id this page belongs to, when the page names exactly one.

    A bare /works/N link is how AO3 points at ANOTHER work (the next one in a
    series, a gift, a related fic). This work's own id appears with a sub-path:
    /works/N/bookmarks, /comments, /kudos. So only those count, and only when
    they name a single work. Two ids is a guess, and a guess must not decide
    which book on the shelf gets replaced.
    """
    ids = {m.group(1) for m in _WORK_ID.finditer(page or "")}
    return ids.pop() if len(ids) == 1 else ""


def _story_from_box(page: str) -> list:
    """userstuff bodies in one chapter, joined in reading order."""
    parts = [clean_fragment(_LANDMARK.sub(" ", b))
             for b in _USERSTUFF.findall(page or "")]
    parts = [p for p in parts if len(p.strip()) >= 2]
    return parts


def _chapters(page: str) -> list:
    """[{title, text}] for an AO3 work page or an exported work."""
    # The chapter container when the file has one: AO3 puts the afterword (and
    # its series links) after the chapters but still inside the workskin, so a
    # region that starts at the skin would let the last chapter swallow it.
    box = _CHAPTERS_BOX.search(page) or _WORKSKIN.search(page)
    region = slice_element(page, box.start(), "div") if box else page

    starts = [m.start() for m in _CHAPTER.finditer(region)]
    found = []
    for i, pos in enumerate(starts):
        seg = region[pos:starts[i + 1]] if i + 1 < len(starts) else region[pos:]
        parts = _story_from_box(seg)
        if not parts:
            continue
        found.append({"title": _title_of(seg), "text": "\n\n".join(parts)})
    if found:
        return found

    # A single-chapter work: #chapters holds the prose directly.
    box = _CHAPTERS_BOX.search(region)
    if box:
        parts = _story_from_box(slice_element(region, box.start(), "div"))
        if parts:
            return [{"title": "", "text": "\n\n".join(parts)}]

    # No container at all: the longest userstuff on the page is the story. The
    # preface's summary and notes are shorter than the chapter they summarize.
    best = ""
    for body in _USERSTUFF.findall(region):
        text = clean_fragment(_LANDMARK.sub(" ", body))
        if len(text) > len(best):
            best = text
    if len(best.strip()) >= 2:
        return [{"title": "", "text": best}]
    return []


def extract(page: str) -> dict:
    """HTML -> a draft: title, author, identity, chapters of blocks, words."""
    page = page or ""
    if not page.strip():
        raise textdecode.NotText("the file arrived empty")

    chapters = _chapters(page)
    if not chapters:
        # Any other saved page: read its main body, the same way the web reader
        # does, and be honest that it is one chapter.
        text = best_fragment(page)
        if len(text.strip()) < 2:
            raise textdecode.NotText("no story text was found in this page")
        chapters = [{"title": "", "text": text}]

    out = []
    for ch in chapters:
        paras = [p.strip() for p in re.split(r"\n{2,}", ch["text"]) if p.strip()]
        blocks = [{"id": "c%db%d" % (len(out), i), "text": p}
                  for i, p in enumerate(paras)]
        out.append({"title": ch["title"], "blocks": blocks,
                    "words": sum(len(p.split()) for p in paras)})

    # One chapter names itself after the work, the way the AO3 URL reader does
    # it: the same story imported by link and by file must look the same on the
    # shelf, or a replace between them reads as a different book.
    if len(out) == 1 and not out[0]["title"]:
        out[0]["title"] = (_title_of(page) or page_title(page) or "")[:160]

    plain = "\n\n".join(b["text"] for ch in out for b in ch["blocks"])
    m = _AUTHOR.search(page)
    wid = _work_id(page)
    return {
        "title": _title_of(page) or page_title(page) or "Untitled",
        "author": clean_fragment(m.group(1))[:200] if m else "",
        "identity": ("ao3:" + wid) if wid else
                    "html:sha:" + hashlib.sha256(plain.encode("utf-8")).hexdigest(),
        "chapters": out,
        "flags": [],
        "words": sum(ch["words"] for ch in out),
        "chapter_source": "chapters" if len(out) > 1 else "one",
    }