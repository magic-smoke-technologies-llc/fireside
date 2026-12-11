"""A saved site cookie goes only to the hosts it is scoped to, on every hop.

egress.fetch checked the scope once, against the first URL, and put the cookie
in the request headers. Both backends then followed redirects with those same
headers, so a link on a scoped site that redirects elsewhere (or a scoped site
that was told to redirect) handed the user's login cookie to the other host.
The scope is now checked again for each hop.
"""

import os
import sys
import threading
import types
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

from host import egress, netguard

COOKIE = "sessionid=secret"


class _Hops(BaseHTTPRequestHandler):
    """/go?to=<url> redirects there; anything else is a page. Records every
    request as (Host header, path, Cookie header)."""

    def do_GET(self):
        self.server.seen.append((self.headers.get("Host", "").split(":")[0],
                                 self.path.split("?")[0],
                                 self.headers.get("Cookie")))
        if self.path.startswith("/go?to="):
            self.send_response(302)
            self.send_header("Location", self.path[len("/go?to="):])
            self.end_headers()
            return
        body = b"<p>landed</p>"
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


class TestPlainBackendRedirects(unittest.TestCase):
    """One server, two names: 127.0.0.1 is the scoped site, localhost is not."""

    def setUp(self):
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), _Hops)
        self.srv.seen = []
        self.port = self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.addCleanup(self.srv.shutdown)
        env = mock.patch.dict(os.environ, {"FIRESIDE_ALLOW_PRIVATE_FETCH": "1"})
        env.start()
        self.addCleanup(env.stop)

    def _fetch(self, landing_host):
        start = "http://127.0.0.1:%d/go?to=http://%s:%d/land" % (
            self.port, landing_host, self.port)
        text = egress.fetch(start, cred={"cookie": COOKIE},
                            credential_hosts=["127.0.0.1"])
        self.assertIn("landed", text)
        return dict(((h, p), c) for h, p, c in self.srv.seen)

    def test_the_cookie_is_not_carried_to_another_host(self):
        seen = self._fetch("localhost")
        self.assertEqual(seen[("127.0.0.1", "/go")], COOKIE)
        self.assertIsNone(seen[("localhost", "/land")],
                          "the scoped cookie followed a redirect off its site")

    def test_the_cookie_still_follows_a_redirect_within_scope(self):
        seen = self._fetch("127.0.0.1")
        self.assertEqual(seen[("127.0.0.1", "/go")], COOKIE)
        self.assertEqual(seen[("127.0.0.1", "/land")], COOKIE)


class _FakeResponse:
    def __init__(self, status, location=None):
        self.status_code = status
        self.headers = {"Location": location} if location else {}
        self.text = "<p>landed</p>"


def _fake_curl(seen, redirects):
    """A stand-in curl_cffi whose Session answers from `redirects` (url ->
    Location) and records the Cookie each request carried."""

    class Session:
        def __init__(self, impersonate=None):
            pass

        def get(self, url, headers=None, timeout=None, allow_redirects=True):
            seen.append((url, (headers or {}).get("Cookie")))
            if url in redirects:
                return _FakeResponse(302, redirects[url])
            return _FakeResponse(200)

    mod = types.ModuleType("curl_cffi")
    mod.requests = types.SimpleNamespace(Session=Session)
    return mod


class TestBrowserBackendRedirects(unittest.TestCase):
    def _fetch(self, redirects, start):
        seen = []
        fake = _fake_curl(seen, redirects)
        with mock.patch.dict(sys.modules, {"curl_cffi": fake,
                                           "curl_cffi.requests": fake.requests}), \
                mock.patch.object(netguard, "check_public", lambda u: None):
            text = egress.fetch(start, cred={"cookie": COOKIE},
                                credential_hosts=["archiveofourown.org"],
                                transport={"backend": "browser"})
        self.assertIn("landed", text)
        return dict(seen)

    def test_the_cookie_is_not_carried_to_another_host(self):
        seen = self._fetch({"https://archiveofourown.org/w/1": "https://elsewhere.example/x"},
                           "https://archiveofourown.org/w/1")
        self.assertEqual(seen["https://archiveofourown.org/w/1"], COOKIE)
        self.assertIsNone(seen["https://elsewhere.example/x"],
                          "the scoped cookie followed a redirect off its site")

    def test_the_cookie_still_follows_a_redirect_within_scope(self):
        seen = self._fetch({"https://archiveofourown.org/w/1":
                            "https://www.archiveofourown.org/w/1"},
                           "https://archiveofourown.org/w/1")
        self.assertEqual(seen["https://www.archiveofourown.org/w/1"], COOKIE)


if __name__ == "__main__":
    unittest.main()
