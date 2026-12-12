"""The ingest door: a key, not a session, and one thing it can do.

What is being pinned here: a key names exactly one account and cannot be
talked into another one, a file that is already on the shelf answers as a
duplicate instead of becoming a second copy, and a revoked key is dead on the
next request.
"""

import base64
import json
import os
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

from host import auth, ingest, library
from host.app import App, make_handler
from host.db import connect
from tests.test_app import SPEECH_BODY, STORAGE_BODY
from tests.test_pluginhost import write_plugin

READER = '''
import types

class Plugin:
    def matches(self, req):
        return req.get("kind") == "upload"
    def read(self, req, fetch, cred):
        name = req.get("filename") or "book.epub"
        return types.SimpleNamespace(
            title="Book " + name, id=None,
            meta={"source": "ing", "identity": "ing:" + name, "url": "https://x/" + name},
            cover=None, cover_mime="",
            chapters=[types.SimpleNamespace(title="one", text="alpha"),
                      types.SimpleNamespace(title="two", text="beta")])
    def settings(self): return []
    def credential_hosts(self): return []
'''


class TestIngestKeys(unittest.TestCase):
    def setUp(self):
        self.conn = connect(":memory:")
        library.create_user(self.conn, "u1")
        library.create_user(self.conn, "u2")

    def test_key_names_one_account_and_revokes_clean(self):
        k1 = ingest.mint(self.conn, "u1", "lazy librarian")
        k2 = ingest.mint(self.conn, "u2", "other")
        self.assertEqual(ingest.user_for(self.conn, k1), "u1")
        self.assertEqual(ingest.user_for(self.conn, k2), "u2")
        listed = ingest.keys(self.conn, "u1")
        self.assertEqual(len(listed), 1)
        self.assertEqual(listed[0]["label"], "lazy librarian")
        self.assertEqual(ingest.revoke(self.conn, "u2", listed[0]["id"]), 0)
        self.assertEqual(ingest.revoke(self.conn, "u1", listed[0]["id"]), 1)
        self.assertEqual(ingest.user_for(self.conn, k1), "")
        self.assertEqual(ingest.user_for(self.conn, k2), "u2")

    def test_junk_is_not_a_key(self):
        for junk in ("", "fsk_", "nonsense", "fsk_" + "x" * 500):
            self.assertEqual(ingest.user_for(self.conn, junk), "")


class TestIngestHttp(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        root = os.path.join(self.tmp, "plugins")
        write_plugin(root, "reader", "ing", order=10, body=READER)
        write_plugin(root, "speech", "fake", body=SPEECH_BODY)
        write_plugin(root, "storage", "mem", body=STORAGE_BODY)
        self.app = App(root, db_path=os.path.join(self.tmp, "db.sqlite"), storage_id="mem")
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.app))
        self.port = self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        library.create_user(self.app.conn, "u1")

    def tearDown(self):
        self.httpd.shutdown()

    def _post(self, path, obj, cookie=""):
        headers = {"Content-Type": "application/json"}
        if cookie:
            headers["Cookie"] = "%s=%s" % (auth.SESSION_COOKIE, cookie)
        req = urllib.request.Request("http://127.0.0.1:%d%s" % (self.port, path),
                                     data=json.dumps(obj).encode(), headers=headers)
        try:
            with urllib.request.urlopen(req) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def _get(self, path, cookie=""):
        headers = {}
        if cookie:
            headers["Cookie"] = "%s=%s" % (auth.SESSION_COOKIE, cookie)
        req = urllib.request.Request("http://127.0.0.1:%d%s" % (self.port, path),
                                     headers=headers)
        try:
            with urllib.request.urlopen(req) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def _body(self, name="book.epub", **kw):
        b = {"filename": name, "data_b64": base64.b64encode(b"epub-ish").decode()}
        b.update(kw)
        return b

    def _shelf(self, uid="u1"):
        return library.list_books(self.app.conn, uid)

    def test_a_key_imports_into_its_own_account_only(self):
        key = ingest.mint(self.app.conn, "u1", "test")
        s, out = self._post("/ingest", dict(self._body(), key=key, user="u2"))
        self.assertEqual(s, 200, out)
        self.assertFalse(out["duplicate"])
        self.assertEqual(len(self._shelf("u1")), 1)
        self.assertEqual(len(self._shelf("u2")), 0)
        # the body's "user" is ignored: it is the same book for u1 either way
        s, again = self._post("/ingest", dict(self._body(), key=key, user="u2"))
        self.assertEqual(s, 200)
        self.assertTrue(again["duplicate"])
        self.assertEqual(again["book_id"], out["book_id"])
        self.assertEqual(len(self._shelf("u1")), 1)

    def test_no_key_and_wrong_key_are_both_refused(self):
        s, out = self._post("/ingest", self._body())
        self.assertEqual(s, 401)
        s, out = self._post("/ingest", dict(self._body(), key="fsk_not-a-real-key"))
        self.assertEqual(s, 401)
        self.assertEqual(len(self._shelf("u1")), 0)

    def test_a_key_is_minted_behind_a_session(self):
        s, out = self._post("/ingest-key", {"label": "watcher"})
        self.assertEqual(s, 401)
        token = auth.create_session(self.app.conn, "u1", "local")
        s, out = self._post("/ingest-key", {"label": "watcher"}, cookie=token)
        self.assertEqual(s, 200, out)
        self.assertTrue(out["key"].startswith("fsk_"))
        s, listed = self._get("/ingest-keys", cookie=token)
        self.assertEqual(s, 200)
        self.assertEqual(listed["keys"][0]["label"], "watcher")
        s, imported = self._post("/ingest", dict(self._body(), key=out["key"]))
        self.assertEqual(s, 200, imported)
        s, out2 = self._post("/ingest-keys/delete", {"id": listed["keys"][0]["id"]},
                             cookie=token)
        self.assertEqual(out2["revoked"], 1)
        s, refused = self._post("/ingest", dict(self._body(), key=out["key"]))
        self.assertEqual(s, 401)


if __name__ == "__main__":
    unittest.main()
