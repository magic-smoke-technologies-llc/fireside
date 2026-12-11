"""A cover is an image, and the server is the one who decides that.

The cover route used to store whatever bytes it was handed and serve them back
with whatever Content-Type the uploader named. An HTML or SVG "cover" was then
a page on this origin: a link to /cover?book=<id> ran the uploader's script as
whoever opened it, an admin included, with the money endpoints one fetch away.

So the type of a cover comes from its own bytes, never from a claim (a client's
"mime", a remote Content-Type, an epub manifest): only the raster formats a
browser cannot execute are kept, a cover already stored that is not one of them
is not served, and every response tells the browser not to second-guess the
type it was given.
"""

import base64
import json
import os
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from host.app import App, make_handler
from tests.test_app import SPEECH_BODY, STORAGE_BODY
from tests.test_pluginhost import write_plugin

PNG = b"\x89PNG\r\n\x1a\n" + b"Q" * 300
JPEG = b"\xff\xd8\xff\xe0" + b"J" * 300
GIF = b"GIF89a" + b"G" * 300
WEBP = b"RIFF" + (308).to_bytes(4, "little") + b"WEBPVP8 " + b"W" * 300
HTML = b"<!doctype html><script>fetch('/admin/credit',{method:'POST'})</script>"
SVG = (b'<svg xmlns="http://www.w3.org/2000/svg">'
       b'<script>fetch("/admin/credit",{method:"POST"})</script></svg>')

# A reader that hands over an SVG cover and names it as one: the shape a hostile
# epub's manifest takes ("cover-image", media-type image/svg+xml).
READER_SVG = """
import types
COVER = %r
class Plugin:
    def matches(self, req):
        return req.get("kind") == "upload"
    def read(self, req, fetch, cred):
        return types.SimpleNamespace(title="Svg", id=None, meta={"source": "svg"},
            cover=COVER, cover_mime="image/svg+xml",
            chapters=[types.SimpleNamespace(title="c0", text="hi")])
    def settings(self): return []
    def credential_hosts(self): return []
""" % (SVG,)


class _Server:
    """Answers any GET with `body` under `ctype`, like a remote image host."""

    def __init__(self, body, ctype):
        class H(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *a):
                pass

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.port = self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def stop(self):
        self.httpd.shutdown()


class TestCoverIsAnImage(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        root = os.path.join(self.tmp, "plugins")
        write_plugin(root, "reader", "svg", order=10, body=READER_SVG)
        write_plugin(root, "speech", "fake", body=SPEECH_BODY)
        write_plugin(root, "storage", "mem", body=STORAGE_BODY)
        self.app = App(root, db_path=os.path.join(self.tmp, "db.sqlite"),
                       storage_id="mem")
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.app))
        self.port = self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def tearDown(self):
        self.httpd.shutdown()

    # ---- plumbing ----------------------------------------------------------

    def _url(self, path):
        return "http://127.0.0.1:%d%s" % (self.port, path)

    def _post(self, path, obj):
        """(status, json) for a POST, whether it succeeded or not."""
        req = urllib.request.Request(self._url(path), data=json.dumps(obj).encode(),
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read() or b"{}")

    def _get(self, path):
        """(status, headers, body) for a GET, whether it succeeded or not."""
        try:
            with urllib.request.urlopen(self._url(path)) as r:
                return r.status, r.headers, r.read()
        except urllib.error.HTTPError as e:
            return e.code, e.headers, e.read()

    def _book(self):
        s, imp = self._post("/import", {"user": "u1", "kind": "upload",
                                        "filename": "a.epub"})
        self.assertEqual(s, 200, imp)
        return imp["book_id"]

    def _plain_book(self):
        """A book with no cover at all, to upload one onto."""
        bid = self._book()
        self.app.conn.execute(
            "UPDATE books SET cover_ref='',cover_mime='' WHERE id=?", (bid,))
        self.app.conn.commit()
        return bid

    def _upload(self, bid, data, mime):
        return self._post("/cover", {"user": "u1", "book": bid, "mime": mime,
                                     "data_b64": base64.b64encode(data).decode()})

    def _assert_no_cover(self, bid):
        s, _h, _b = self._get("/cover?book=%s" % bid)
        self.assertEqual(s, 404, "a refused cover must not be stored or served")

    # ---- uploads -----------------------------------------------------------

    def test_an_html_upload_is_refused_and_not_stored(self):
        bid = self._plain_book()
        s, out = self._upload(bid, HTML, "text/html")
        self.assertEqual(s, 415, out)
        self._assert_no_cover(bid)

    def test_an_svg_upload_is_refused_even_named_as_an_image(self):
        bid = self._plain_book()
        s, out = self._upload(bid, SVG, "image/svg+xml")
        self.assertEqual(s, 415, out)
        self._assert_no_cover(bid)

    def test_bytes_that_are_no_image_are_refused_whatever_they_claim(self):
        bid = self._plain_book()
        s, out = self._upload(bid, HTML, "image/jpeg")
        self.assertEqual(s, 415, out)
        self._assert_no_cover(bid)

    def test_each_raster_format_is_kept_and_served_as_what_it_is(self):
        for data, want in ((PNG, "image/png"), (JPEG, "image/jpeg"),
                           (GIF, "image/gif"), (WEBP, "image/webp")):
            with self.subTest(want=want):
                bid = self._plain_book()
                # the claim is a lie in the dangerous direction; the bytes win
                s, out = self._upload(bid, data, "text/html")
                self.assertEqual(s, 200, out)
                s, h, body = self._get("/cover?book=%s" % bid)
                self.assertEqual(s, 200)
                self.assertEqual(body, data)
                self.assertEqual(h.get("Content-Type"), want)

    # ---- covers that arrive from elsewhere ---------------------------------

    def test_a_cover_url_that_answers_with_svg_is_refused(self):
        bid = self._plain_book()
        srv = _Server(SVG, "image/svg+xml")
        self.app._url_allowed = lambda u: True
        try:
            s, out = self._post("/cover", {"user": "u1", "book": bid,
                                           "url": "http://127.0.0.1:%d/c" % srv.port})
        finally:
            srv.stop()
        self.assertEqual(s, 415, out)
        self._assert_no_cover(bid)

    def test_a_cover_url_whose_header_lies_is_judged_by_its_bytes(self):
        bid = self._plain_book()
        srv = _Server(HTML, "image/png")
        self.app._url_allowed = lambda u: True
        try:
            s, out = self._post("/cover", {"user": "u1", "book": bid,
                                           "url": "http://127.0.0.1:%d/c" % srv.port})
        finally:
            srv.stop()
        self.assertEqual(s, 415, out)
        self._assert_no_cover(bid)

    def test_an_imported_svg_cover_is_dropped_and_the_book_still_imports(self):
        bid = self._book()                      # the svg reader hands one over
        s, _h, lib = self._get("/library?user=u1")
        self.assertEqual(s, 200)
        self.assertIn(bid, [b["id"] for b in json.loads(lib)])
        self._assert_no_cover(bid)

    def test_an_isbn_lookup_that_returns_svg_is_not_stored(self):
        bid = self._plain_book()
        self.app._cover_by_isbn = lambda isbn: (SVG, "image/svg+xml")
        s, out = self.app.cover_auto({}, {"user": "u1", "book": bid,
                                          "isbn": "9780306406157"})
        self.assertEqual(s, 415, out)
        self._assert_no_cover(bid)

    # ---- what is already on disk ---------------------------------------------

    def test_a_stored_cover_that_is_no_image_is_not_served(self):
        # a cover saved before this fix: html bytes on the row, named text/html
        bid = self._plain_book()
        ref = self.app.storage.put(HTML)
        self.app.conn.execute("UPDATE books SET cover_ref=?,cover_mime=? WHERE id=?",
                              (ref, "text/html", bid))
        self.app.conn.commit()
        s, h, body = self._get("/cover?book=%s" % bid)
        self.assertEqual(s, 404)
        self.assertNotIn(b"<script>", body)

    def test_a_stored_image_is_served_by_its_bytes_not_its_row(self):
        bid = self._plain_book()
        ref = self.app.storage.put(PNG)
        self.app.conn.execute("UPDATE books SET cover_ref=?,cover_mime=? WHERE id=?",
                              (ref, "text/html", bid))
        self.app.conn.commit()
        s, h, body = self._get("/cover?book=%s" % bid)
        self.assertEqual(s, 200)
        self.assertEqual(h.get("Content-Type"), "image/png")

    # ---- the browser is told not to guess ------------------------------------

    def test_every_kind_of_response_says_nosniff(self):
        bid = self._plain_book()
        self._upload(bid, PNG, "image/png")
        for path in ("/cover?book=%s" % bid,      # raw bytes
                     "/health",                   # json
                     "/",                         # html
                     "/cover?book=nope"):         # an error
            with self.subTest(path=path):
                s, h, _b = self._get(path)
                self.assertEqual(h.get("X-Content-Type-Options"), "nosniff",
                                 "%s answered %s without nosniff" % (path, s))


if __name__ == "__main__":
    unittest.main()
