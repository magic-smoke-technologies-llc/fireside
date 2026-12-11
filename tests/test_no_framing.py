"""No page of this server is shown inside another site's frame.

Nothing in the app frames its own pages (the UI and the Android shell load them
top-level), so every response refuses framing outright. Without that, another
site could lay the signed-in app under a transparent frame and have the user's
clicks land on its buttons (buy credit, delete a book, change a password).

Both headers are sent: CSP frame-ancestors is the standard, X-Frame-Options is
what older WebViews still honour.
"""

import os
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

from host.app import App, make_handler
from tests.test_app import SPEECH_BODY, STORAGE_BODY
from tests.test_pluginhost import write_plugin


class TestNoFraming(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        root = os.path.join(self.tmp, "plugins")
        write_plugin(root, "speech", "fake", body=SPEECH_BODY)
        write_plugin(root, "storage", "mem", body=STORAGE_BODY)
        self.app = App(root, db_path=os.path.join(self.tmp, "db.sqlite"),
                       storage_id="mem")
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.app))
        self.port = self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def tearDown(self):
        self.httpd.shutdown()

    def _get(self, path):
        """(status, headers) for a GET, whether it succeeded or not."""
        url = "http://127.0.0.1:%d%s" % (self.port, path)
        try:
            with urllib.request.urlopen(url) as r:
                r.read()
                return r.status, r.headers
        except urllib.error.HTTPError as e:
            e.read()
            return e.code, e.headers

    def test_every_kind_of_response_refuses_framing(self):
        for path in ("/",                         # the app page
                     "/health",                   # json
                     "/cover?book=nope",          # an error
                     "/no-such-route"):           # a 404
            with self.subTest(path=path):
                s, h = self._get(path)
                self.assertEqual(h.get("X-Frame-Options"), "DENY",
                                 "%s answered %s without X-Frame-Options" % (path, s))
                self.assertEqual(h.get("Content-Security-Policy"),
                                 "frame-ancestors 'none'",
                                 "%s answered %s without frame-ancestors" % (path, s))


if __name__ == "__main__":
    unittest.main()
