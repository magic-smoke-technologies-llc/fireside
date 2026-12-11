"""The PWA surface: manifest, service worker, and install icons.

They must be reachable without a session (Chrome fetches them before one
exists) and served with the right content types, or the app will not install.
"""

import json
import os
import tempfile
import threading
import unittest
import urllib.request
from http.server import ThreadingHTTPServer

from host.app import App, make_handler
from tests.test_pluginhost import write_plugin

READER_BODY = """
import types
class Plugin:
    def matches(self, req):
        return req.get("kind") == "upload"
    def read(self, req, fetch, cred):
        return types.SimpleNamespace(title="T", meta={}, id=None, chapters=[])
    def settings(self):
        return []
    def credential_hosts(self):
        return []
"""

STORAGE_BODY = """
class Plugin:
    def __init__(self):
        self._d = {}
    def put(self, data):
        import hashlib
        r = hashlib.sha256(data).hexdigest(); self._d[r] = data; return r
    def has(self, ref):
        return ref in self._d
    def get(self, ref):
        return self._d[ref]
    def delete(self, ref):
        self._d.pop(ref, None)
    def info(self):
        return {"kind": "memory", "durable": False, "url_ttl": None}
"""


class TestPwa(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        root = os.path.join(self.tmp, "plugins")
        write_plugin(root, "reader", "fake", order=10, body=READER_BODY)
        write_plugin(root, "storage", "mem", body=STORAGE_BODY)
        self.app = App(root, db_path=os.path.join(self.tmp, "db.sqlite"),
                       storage_id="mem", require_auth=True)
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.app))
        self.port = self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def tearDown(self):
        self.httpd.shutdown()

    def _get(self, path):
        with urllib.request.urlopen("http://127.0.0.1:%d%s" % (self.port, path)) as r:
            return r.status, r.headers.get("Content-Type"), r.read()

    def test_manifest_is_public_and_valid(self):
        # require_auth is on, yet the manifest still loads: no session needed.
        s, ct, body = self._get("/manifest.webmanifest")
        self.assertEqual(s, 200)
        self.assertIn("manifest+json", ct)
        m = json.loads(body)
        self.assertEqual(m["short_name"], "fireside")
        self.assertEqual(m["display"], "standalone")
        sizes = {i["sizes"] for i in m["icons"]}
        self.assertIn("192x192", sizes)
        self.assertIn("512x512", sizes)
        self.assertTrue(any(i.get("purpose") == "maskable" for i in m["icons"]))

    def test_service_worker_is_public_root_scope(self):
        s, ct, body = self._get("/sw.js")
        self.assertEqual(s, 200)
        self.assertIn("javascript", ct)
        self.assertIn(b"addEventListener('fetch'", body)
        self.assertIn(b"/manifest.webmanifest", body)

    def _shell(self):
        import re
        _, _, body = self._get("/sw.js")
        src = body.decode("utf-8")
        m = re.search(r"const SHELL = \[(.*?)\];", src, re.S)
        self.assertTrue(m, "sw.js has no SHELL list")
        return src, re.findall(r"'([^']+)'", m.group(1))

    def test_shell_precaches_every_script_the_page_loads(self):
        # The page loads /i18n.js as a classic script and T() lives there. A
        # shell that precaches the page but not its scripts opens offline to a
        # dead app.
        import re
        _, _, page = self._get("/")
        srcs = re.findall(r'<script[^>]+src="([^"]+)"', page.decode("utf-8"))
        self.assertIn("/i18n.js", srcs)
        _, shell = self._shell()
        for s in srcs:
            if s.startswith("/"):
                self.assertIn(s, shell, "%s is loaded by the page but not precached" % s)

    def test_every_shell_entry_is_served_without_a_session(self):
        # cache.addAll is all-or-nothing: one 404 in SHELL and nothing is cached,
        # and the worker's install swallows the error. So prove each one loads.
        _, shell = self._shell()
        for path in shell:
            s, _ct, body = self._get(path)
            self.assertEqual(s, 200, path)
            self.assertTrue(body, path)

    def test_cache_name_changes_when_shell_assets_change(self):
        import re
        from host import routes_static
        src, _ = self._shell()
        name = re.search(r"const CACHE = '([^']+)'", src).group(1)
        self.assertNotEqual(name, "fireside-shell-v1")
        self.assertNotIn("__", name)
        real = routes_static.StaticRoutes._shell_version
        try:
            routes_static.StaticRoutes._shell_version = lambda self: "different"
            src2, _ = self._shell()
        finally:
            routes_static.StaticRoutes._shell_version = real
        self.assertNotEqual(name, re.search(r"const CACHE = '([^']+)'", src2).group(1))

    def test_shell_version_tracks_asset_bytes(self):
        from host import routes_static
        v = routes_static.StaticRoutes._shell_version(self.app)
        self.assertRegex(v, r"^[0-9a-f]{12}$")
        self.assertEqual(v, routes_static.StaticRoutes._shell_version(self.app))

    def test_passthru_has_no_duplicates(self):
        import re
        src, _ = self._shell()
        m = re.search(r"const PASSTHRU = \[(.*?)\];", src, re.S)
        items = re.findall(r"'([^']+)'", m.group(1))
        self.assertEqual(len(items), len(set(items)))

    def test_shell_comment_matches_behaviour(self):
        # The header promised a background refresh; shell assets are served
        # cache-first and must then be revalidated, or icons never update.
        src, _ = self._shell()
        self.assertIn("waitUntil", src.split("Shell assets")[1])

    def test_icons_render(self):
        for path in ("/icon-192.png", "/icon-512.png", "/icon-maskable-512.png"):
            s, ct, body = self._get(path)
            self.assertEqual(s, 200, path)
            self.assertEqual(ct, "image/png", path)
            self.assertTrue(body.startswith(b"\x89PNG"), path)

    def test_master_icon_is_a_real_png(self):
        # assets/icon.png is the master every exported icon traces back to. It
        # must not be a JPEG wearing a .png name, or the flame's edges arrive at
        # 16px already chroma-damaged. On disk, not served.
        from host.app import ASSETS_DIR
        with open(os.path.join(ASSETS_DIR, "icon.png"), "rb") as f:
            head = f.read(8)
        self.assertEqual(head, b"\x89PNG\r\n\x1a\n")


if __name__ == "__main__":
    unittest.main()
