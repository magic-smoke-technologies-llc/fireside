"""v2 reader plugin: txt. The parse is host/txt_import.py; this is the contract.

Order 4, before pdf (6), because a text file is the least specific thing a
reader can claim and the last one that should win when bytes say otherwise. A
file is claimed by its extension when that extension is a text one, and by its
content only when the name is missing or unknown: an upload called "story" that
reads as prose is a text file, an upload called "notes.json" is not a book.
"""
import os
import sys

_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from host import draft as drafts
from host import textdecode, txt_import
from host.contracts import Refused

_TEXT_EXT = (".txt", ".text", ".md", ".markdown")


def _extension(name: str) -> str:
    base = os.path.basename((name or "").replace("\\", "/")).lower()
    return os.path.splitext(base)[1] if "." in base else ""


def _reads_as_prose(data: bytes):
    """True/False when the bytes answer the question, None when they cannot."""
    if not data:
        return False
    if data[:4] == b"PK\x03\x04" or data.startswith(b"%PDF"):
        return False
    if data.lstrip()[:1] == b"<":
        return False
    try:
        text = textdecode.decode(data)
    except textdecode.NotText:
        return False
    sample = text[:4096]
    printable = sum(1 for ch in sample if ch.isprintable() or ch in "\n\t")
    if sample and printable / len(sample) < 0.95:
        return False
    # Prose has paragraph breaks; a config file or a data dump does not.
    return "\n\n" in text


class Txt:
    id = "txt"
    label = "Text file"

    def matches(self, req) -> bool:
        if req.get("kind") != "upload":
            return False
        data = req.get("data") or b""
        if not data:
            return False
        name = req.get("filename") or ""
        ext = _extension(name)
        if ext in _TEXT_EXT:
            # A PDF or a zip that someone renamed .txt is still a PDF or a zip:
            # its own reader should have it, and the format, not the name, is
            # what decides how it is read.
            return not (data[:4] == b"PK\x03\x04" or data.startswith(b"%PDF"))
        if ext:
            return False
        return _reads_as_prose(data) is True

    def read(self, req, fetch, cred=None):
        data = req.get("data") or b""
        try:
            parsed = txt_import.extract(data, req.get("filename") or "")
        except textdecode.NotText as e:
            raise Refused("not a text file", e.reason)
        book = drafts.draft_to_book(parsed, self.id)
        book.meta["draft"] = parsed
        return book

    def same(self, stored, incoming) -> bool:
        a = (stored or {}).get("identity") or ""
        b = (incoming or {}).get("identity") or ""
        return bool(a and a == b)

    def settings(self):
        return []

    def credential_hosts(self):
        return []