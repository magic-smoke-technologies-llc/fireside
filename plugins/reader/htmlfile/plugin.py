"""v2 reader plugin: a saved HTML page, including AO3's own export.

Order 3, before pdf (6) and txt (4), and matching on content, not extension: a
saved page is claimed because its first bytes are HTML, not because someone
named it .html. The parse is host/htmlfile_import.py, which knows the AO3
workskin shape and falls back to a generic page read.

This is the file answer to "AO3 gives me an HTML download": the same work the
URL reader can fetch, imported from disk with no session cookie and no site
load.
"""
import os
import sys

_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from host import draft as drafts
from host import htmlfile_import, textdecode
from host.contracts import Refused


class HtmlFile:
    id = "htmlfile"
    label = "HTML page"

    def matches(self, req) -> bool:
        if req.get("kind") != "upload":
            return False
        data = req.get("data") or b""
        if htmlfile_import.looks_like_html(data):
            return True
        name = (req.get("filename") or "").lower()
        if name.endswith((".html", ".htm", ".xhtml")) and b"<" in data[:4096]:
            return True
        return False

    def read(self, req, fetch, cred=None):
        data = req.get("data") or b""
        try:
            page = textdecode.decode_html(data)
        except textdecode.NotText as e:
            raise Refused("not a web page", e.reason)
        try:
            parsed = htmlfile_import.extract(page)
        except textdecode.NotText as e:
            raise Refused("no story in this page", e.reason)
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