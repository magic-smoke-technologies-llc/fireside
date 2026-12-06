"""Bytes from a dropped text file -> a string, by a rule that can be checked.

A .txt is not a format with one encoding. Notepad's "Unicode" option writes
UTF-16LE with a BOM; old Windows exports are cp1252; new ones are UTF-8. So the
order here is evidence first: a BOM is a statement the file makes about itself,
strict UTF-8 is a test the bytes can fail, and cp1252 only wins when both are
silent. cp1252 rejects a handful of undefined bytes, so latin-1 is the floor
that never refuses anything.

That last fallback is why the binary check comes before it: latin-1 will
cheerfully decode a JPEG into prose-shaped mojibake. A file with NULs or a known
binary header is refused as not-text instead of being read aloud as noise.
"""

import codecs
import re

# Files that are not text no matter what the name says.
_BINARY_HEADS = (
    (b"%PDF", "a PDF"),
    (b"PK\x03\x04", "a zip container, such as an EPUB or a Word document"),
    (b"\x89PNG", "a PNG image"),
    (b"GIF8", "a GIF image"),
    (b"\xff\xd8\xff", "a JPEG image"),
    (b"\x1f\x8b", "a gzip archive"),
    (b"RIFF", "a RIFF container, such as a WAV or WebP"),
)

_BOMS = (
    (codecs.BOM_UTF8, "utf-8-sig"),
    (codecs.BOM_UTF16_LE, "utf-16"),
    (codecs.BOM_UTF16_BE, "utf-16"),
    (codecs.BOM_UTF32_LE, "utf-32"),
    (codecs.BOM_UTF32_BE, "utf-32"),
)

_META_CHARSET = re.compile(rb"""(?i)<meta[^>]+charset\s*=\s*["']?\s*([a-z0-9_\-]+)""")
_NEWLINES = re.compile(r"\r\n|\r")


class NotText(Exception):
    """The bytes are not something a person wrote; `reason` is shown to them."""

    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


def decode(data: bytes) -> str:
    """Text bytes -> str, or NotText with a sentence a person can act on."""
    if not data:
        raise NotText("the file arrived empty")
    for head, what in _BINARY_HEADS:
        if data.startswith(head):
            raise NotText("this is %s, not a text file" % what)
    for bom, enc in _BOMS:
        if data.startswith(bom):
            try:
                return data.decode(enc)
            except UnicodeDecodeError:
                raise NotText("this file declares %s but its bytes do not decode" % enc)
    head = data[:4096]
    if b"\x00" in head:
        # UTF-16 without a BOM is rare and indistinguishable from binary with
        # confidence; guessing it would one day read a broken file aloud.
        raise NotText("this file contains binary bytes, not text")
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        try:
            text = data.decode("cp1252")
        except UnicodeDecodeError:
            text = data.decode("latin-1")
    _refuse_if_noise(text)
    return text


def decode_html(data: bytes) -> str:
    """HTML bytes -> str. A declared <meta charset> outranks a guess."""
    if not data:
        raise NotText("the file arrived empty")
    head = data[:4096]
    m = _META_CHARSET.search(head)
    if m:
        enc = m.group(1).decode("ascii", "ignore")
        try:
            return data.decode(enc)
        except (LookupError, UnicodeDecodeError):
            pass
    return decode(data)


def _refuse_if_noise(text: str) -> None:
    """A page of control characters is a binary file that happened to decode."""
    sample = text[:4096]
    if not sample:
        raise NotText("the file arrived empty")
    weird = sum(1 for ch in sample if ord(ch) < 32 and ch not in "\n\r\t\f")
    if weird > max(4, len(sample) // 50):
        raise NotText("this file is mostly control characters, not text")


def normalise(text: str) -> str:
    """One shape for every text source: LF, no NBSP, no trailing spaces, at
    most one blank line between paragraphs."""
    text = _NEWLINES.sub("\n", text or "")
    text = (text.replace("\ufeff", "")
                .replace("\u00a0", " ")
                .replace("\u2028", "\n")
                .replace("\u2029", "\n\n"))
    text = "\n".join(line.rstrip() for line in text.split("\n"))
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip("\n")