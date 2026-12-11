"""A link that carries a secret is never built from the request's Host header.

The password-reset mail and the OAuth redirect_uri were both minted from
`Host` when FIRESIDE_BASE_URL was unset. Host is whatever the client typed, so
a forgot-password request for someone else's address with a forged Host mailed
that person a real reset token pointing at the forger's site; one click handed
the token over.

The policy now:
  * FIRESIDE_BASE_URL set: it is the only origin these links use.
  * unset on a hosted deployment: there is no origin to trust, so no reset mail
    goes out and OAuth will not start; both say why in the log.
  * unset on a local box: Host is used only when it names the address the
    request actually arrived on; anything else gets that address instead.
"""

import functools
import io
import json
import os
import tempfile
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request
from contextlib import redirect_stdout
from http.server import ThreadingHTTPServer
from unittest import mock

from host import auth, mailer
from host.app import App, make_handler

FORGED = "evil.example"


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None


class _Links(unittest.TestCase):
    hosted = False
    base_url = ""

    def setUp(self):
        env = {"FIRESIDE_RESEND_API_KEY": "re_test", "FIRESIDE_MAIL_FROM": "f@x.test",
               "FIRESIDE_OAUTH_FAKE_CLIENT_ID": "cid",
               "FIRESIDE_OAUTH_FAKE_SECRET": "sec"}
        patcher = mock.patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)
        os.environ.pop("FIRESIDE_BASE_URL", None)
        if self.base_url:
            os.environ["FIRESIDE_BASE_URL"] = self.base_url
        self.tmp = tempfile.mkdtemp()
        self.app = App(os.path.join(self.tmp, "plugins"), storage_id="local",
                       db_path=os.path.join(self.tmp, "db.sqlite"), hosted=self.hosted)
        auth.local_register(self.app.conn, "chris", "hunter2hunter2",
                            email="chris@example.com")
        self.app.auth.table["fake"] = {
            "label": "Fake", "authorize": "http://id.test/authorize",
            "token": "http://id.test/token", "identity": "http://id.test/me",
            "scope": "profile",
            "id_env": ("FIRESIDE_OAUTH_FAKE_CLIENT_ID", "FIRESIDE_OAUTH_FAKE_SECRET")}
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.app))
        self.port = self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.addCleanup(self.httpd.shutdown)
        # The real mailer, with its injectable fetch catching what would be
        # POSTed to the provider.
        self.sent = []

        def capture(req):
            self.sent.append(json.loads(req.data)["text"])
            return b"{}"

        real = mailer.send
        mailer.send = functools.partial(real, fetch=capture)
        self.addCleanup(setattr, mailer, "send", real)

    def forgot(self, host):
        req = urllib.request.Request(
            "http://127.0.0.1:%d/auth/forgot" % self.port,
            data=json.dumps({"email": "chris@example.com"}).encode(),
            headers={"Content-Type": "application/json", "Host": host})
        out = io.StringIO()
        with redirect_stdout(out):
            with urllib.request.urlopen(req) as r:
                body = json.loads(r.read())
        self.log = out.getvalue()
        return r.status, body

    def oauth_start(self, host):
        """(status, redirect_uri the provider was told) for /auth/fake/start."""
        req = urllib.request.Request(
            "http://127.0.0.1:%d/auth/fake/start" % self.port, headers={"Host": host})
        out = io.StringIO()
        try:
            with redirect_stdout(out):
                r = urllib.request.build_opener(_NoRedirect).open(req)
        except urllib.error.HTTPError as e:
            r = e
        self.log = out.getvalue()
        loc = r.headers.get("Location") or ""
        q = urllib.parse.parse_qs(urllib.parse.urlparse(loc).query)
        return r.code, (q.get("redirect_uri") or [""])[0]

    def own(self, path):
        return "http://127.0.0.1:%d%s" % (self.port, path)


class TestLocalBoxWithoutBaseUrl(_Links):
    def test_a_forged_host_never_reaches_the_reset_mail(self):
        s, body = self.forgot(FORGED)
        self.assertEqual(s, 200)
        self.assertEqual(len(self.sent), 1)
        self.assertNotIn(FORGED, self.sent[0])
        self.assertIn(self.own("/?reset="), self.sent[0])

    def test_a_forged_host_with_our_port_is_still_forged(self):
        self.forgot("%s:%d" % (FORGED, self.port))
        self.assertNotIn(FORGED, self.sent[0])

    def test_the_address_the_request_arrived_on_is_used(self):
        self.forgot("127.0.0.1:%d" % self.port)
        self.assertIn(self.own("/?reset="), self.sent[0])

    def test_localhost_on_a_loopback_box_is_kept(self):
        self.forgot("localhost:%d" % self.port)
        self.assertIn("http://localhost:%d/?reset=" % self.port, self.sent[0])

    def test_a_forged_host_never_becomes_the_oauth_redirect_uri(self):
        s, uri = self.oauth_start(FORGED)
        self.assertEqual(s, 302)
        self.assertEqual(uri, self.own("/auth/fake/callback"))


class TestBaseUrlWins(_Links):
    base_url = "https://read.example/"

    def test_the_reset_mail_uses_the_configured_origin(self):
        self.forgot(FORGED)
        self.assertIn("https://read.example/?reset=", self.sent[0])
        self.assertNotIn(FORGED, self.sent[0])

    def test_the_oauth_redirect_uri_uses_the_configured_origin(self):
        s, uri = self.oauth_start(FORGED)
        self.assertEqual(s, 302)
        self.assertEqual(uri, "https://read.example/auth/fake/callback")


class TestHostedWithoutBaseUrl(_Links):
    hosted = True

    def test_no_reset_mail_goes_out_and_the_log_says_why(self):
        s, body = self.forgot(FORGED)
        # The same answer as ever: whether the address has an account stays
        # unsaid. mail is false because no link can be sent from this box.
        self.assertEqual(s, 200)
        self.assertTrue(body["ok"])
        self.assertFalse(body["mail"])
        self.assertEqual(self.sent, [])
        self.assertIn("FIRESIDE_BASE_URL", self.log)

    def test_oauth_does_not_start(self):
        s, uri = self.oauth_start(FORGED)
        self.assertEqual(s, 503)
        self.assertEqual(uri, "")
        self.assertIn("FIRESIDE_BASE_URL", self.log)


class TestHostedWithBaseUrl(_Links):
    hosted = True
    base_url = "https://read.example"

    def test_the_reset_mail_uses_the_configured_origin(self):
        s, body = self.forgot(FORGED)
        self.assertTrue(body["mail"])
        self.assertIn("https://read.example/?reset=", self.sent[0])


if __name__ == "__main__":
    unittest.main()
