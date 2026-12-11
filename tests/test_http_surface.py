"""The HTTP surface itself: dispatch, cookies, redirects, and the public doors.

The route handlers are covered by their own tests; this file covers the layer
above them - the 404 for an unknown path, the 400 for a body that is not JSON,
the 500 when a handler throws, the HTML and raw-byte response shapes, and the
cookie/redirect behaviour of sign-in and sign-out. It boots the real server.
"""

import http.cookiejar
import json
import os
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
import zipfile
from http.server import ThreadingHTTPServer

from host import auth, payments, totp
from host.app import App, make_handler
from tests.test_app import READER_BODY, SPEECH_BODY, STORAGE_BODY
from tests.test_pluginhost import write_plugin
from tests import twofa_support

PROVIDERS = {
    "fake": {
        "label": "Fake Door",
        "authorize": "https://example.com/authorize",
        "token": "https://example.com/token",
        "identity": "https://example.com/me",
        "scope": "email",
        "id_env": ("FIRESIDE_OAUTH_FAKE_ID", "FIRESIDE_OAUTH_FAKE_SECRET"),
    }
}


class Base(unittest.TestCase):
    require_auth = False

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        root = os.path.join(self.tmp, "plugins")
        write_plugin(root, "reader", "fake", order=10, body=READER_BODY)
        write_plugin(root, "speech", "fake", body=SPEECH_BODY)
        write_plugin(root, "storage", "mem", body=STORAGE_BODY)
        self.app = App(root, db_path=os.path.join(self.tmp, "db.sqlite"),
                       storage_id="mem", require_auth=self.require_auth)
        self.app.auth = auth.Auth(self.app.conn, providers=PROVIDERS, local=True)
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.app))
        self.port = self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.jar = http.cookiejar.CookieJar()
        nop = urllib.request.ProxyHandler({})

        class NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, *a, **kw):
                return None

        self.browser = urllib.request.build_opener(
            nop, urllib.request.HTTPCookieProcessor(self.jar))
        self.plain = urllib.request.build_opener(nop, NoRedirect())
        os.environ["FIRESIDE_OAUTH_FAKE_ID"] = "cid"
        os.environ["FIRESIDE_OAUTH_FAKE_SECRET"] = "sec"

    def tearDown(self):
        self.httpd.shutdown()
        for k in ("FIRESIDE_OAUTH_FAKE_ID", "FIRESIDE_OAUTH_FAKE_SECRET",
                  "FIRESIDE_BASE_URL", "FIRESIDE_COMPANY"):
            os.environ.pop(k, None)
        payments.REGISTRY.clear()

    def url(self, path):
        return "http://127.0.0.1:%d%s" % (self.port, path)

    def get(self, path, follow=True):
        op = self.browser if follow else self.plain
        return op.open(self.url(path))

    def post(self, path, obj=None, raw=None, headers=None):
        body = raw if raw is not None else (json.dumps(obj or {}).encode() if obj is not None else b"")
        h = {"Content-Type": "application/json"}
        h.update(headers or {})
        req = urllib.request.Request(self.url(path), data=body, headers=h)
        return self.browser.open(req)

    def post_no_follow(self, path, obj=None):
        req = urllib.request.Request(self.url(path), data=json.dumps(obj or {}).encode(),
                                     headers={"Content-Type": "application/json"})
        return self.plain.open(req)

    def _signup(self, name):
        """Register the first account and clear its factor.

        The first account is the administrator, and an administrator always owes
        a second factor, so every door that needs a live session needs this.
        """
        r = self.post("/auth/local/register",
                      {"username": name, "password": "longenough"})
        out = json.loads(r.read())
        if out.get("admin"):
            twofa_support.enrol(
                lambda path, obj: json.loads(self.post(path, obj).read()), name)
        return out

    def status(self, fn, *a, **kw):
        try:
            with fn(*a, **kw) as r:
                return r.status, r
        except urllib.error.HTTPError as e:
            return e.code, e


class TestDispatch(Base):
    def test_unknown_path_is_404(self):
        code, _ = self.status(self.get, "/nope")
        self.assertEqual(code, 404)
        code, _ = self.status(self.post, "/nope", {})
        self.assertEqual(code, 404)

    def test_bad_json_body_is_400(self):
        code, _ = self.status(self.post, "/import", raw=b"{not json")
        self.assertEqual(code, 400)

    def test_a_body_that_is_not_an_object_is_400_on_a_route_and_a_door(self):
        for path in ("/import", "/auth/local/login", "/auth/forgot",
                     "/auth/reset", "/auth/claim/confirm"):
            code, _ = self.status(self.post, path, raw=b"[1, 2]")
            self.assertEqual(code, 400, path)

    def test_a_bad_content_length_is_400_not_a_dropped_connection(self):
        for path in ("/import", "/auth/local/login", "/webhook/stripe"):
            for value in ("abc", "-1"):
                code, _ = self.status(self.post, path, raw=b"{}",
                                      headers={"Content-Length": value})
                self.assertEqual(code, 400, (path, value))

    def test_an_oversize_body_is_413_before_it_is_read(self):
        from host import app as appmod
        small = (appmod.DOOR_MAX_BYTES, appmod.BODY_MAX_BYTES)
        appmod.DOOR_MAX_BYTES, appmod.BODY_MAX_BYTES = 64, 256
        self.addCleanup(lambda: setattr(appmod, "DOOR_MAX_BYTES", small[0]))
        self.addCleanup(lambda: setattr(appmod, "BODY_MAX_BYTES", small[1]))
        big = json.dumps({"pad": "x" * 1000}).encode()
        for path in ("/import", "/auth/local/login", "/webhook/stripe"):
            code, _ = self.status(self.post, path, raw=big)
            self.assertEqual(code, 413, path)

    def test_a_link_that_cannot_be_fetched_is_a_plain_error_not_a_500(self):
        import urllib.error
        from unittest import mock
        from host import netguard

        cases = [
            (netguard.BlockedAddress("that link points at a private network address"),
             400, "private network"),
            (urllib.error.HTTPError("http://x", 404, "nf", {}, None), 502, "HTTP 404"),
            (urllib.error.URLError("dns"), 502, "could not reach"),
            (TimeoutError("slow"), 502, "could not reach"),
            (zipfile.BadZipFile("bomb"), 422, "too large once unpacked"),
        ]
        for exc, want, text in cases:
            with mock.patch.object(self.app, "_pick_reader") as pick:
                pick.return_value.id = "fake"
                pick.return_value.obj.read.side_effect = exc
                for path in ("/import", "/import/preview"):
                    code, r = self.status(self.post, path,
                                          {"kind": "url", "url": "http://127.0.0.1:1/x"})
                    self.assertEqual(code, want, (path, exc))
                    self.assertIn(text, json.loads(r.read())["error"])

    def test_the_caller_address_honours_trusted_proxy_hops_from_the_right(self):
        from unittest import mock
        from host.app import make_handler
        h = make_handler(self.app)
        h.headers = {}
        h.client_address = ("10.0.0.9", 1234)

        def ip(hops, xff):
            h.headers = {"X-Forwarded-For": xff} if xff else {}
            env = {"FIRESIDE_TRUSTED_PROXY_HOPS": hops} if hops is not None else {}
            with mock.patch.dict(os.environ, env):
                return h._ip(h)

        # no setting: the socket peer, and a forged header buys nothing
        self.assertEqual(ip(None, "6.6.6.6"), "10.0.0.9")
        # one proxy appended the real caller last; the client's own claim is left of it
        self.assertEqual(ip("1", "6.6.6.6, 203.0.113.7"), "203.0.113.7")
        self.assertEqual(ip("2", "6.6.6.6, 203.0.113.7, 10.1.1.1"), "203.0.113.7")
        # fewer entries than hops: do not guess, use the peer
        self.assertEqual(ip("3", "203.0.113.7"), "10.0.0.9")
        self.assertEqual(ip("x", "203.0.113.7"), "10.0.0.9")

    def test_the_access_log_names_the_request_but_never_a_query_string(self):
        import contextlib
        import io
        noise = io.StringIO()
        with contextlib.redirect_stderr(noise):
            self.status(self.get, "/auth/claim?token=SECRETCAPABILITY")
            self.status(self.get, "/health")
        log = noise.getvalue()
        self.assertIn("GET /auth/claim", log)
        self.assertIn("GET /health 200", log)
        self.assertNotIn("SECRETCAPABILITY", log)
        self.assertNotIn("token=", log)

    def test_a_request_line_that_never_parses_still_gets_its_status(self):
        import contextlib
        import io
        import socket

        def raw(data):
            s = socket.create_connection(("127.0.0.1", self.port), timeout=5)
            self.addCleanup(s.close)
            s.sendall(data)
            chunks = []
            while True:
                part = s.recv(4096)
                if not part:
                    break
                chunks.append(part)
            return b"".join(chunks)

        end = b"\r\n\r\n"
        noise = io.StringIO()
        with contextlib.redirect_stderr(noise):
            bad_version = raw(b"GET / HTTP/9.9" + end)
            too_long = raw(b"GET /" + b"a" * 70000 + b" HTTP/1.1" + end)
        self.assertIn(b"505", bad_version)   # HTTP/0.9-style reply: no status line, an error body
        self.assertIn(b" 414 ", too_long)

    def test_a_handler_that_throws_is_500_and_leaks_nothing_but_a_reference(self):
        import contextlib
        import io

        def boom(q, body):
            raise RuntimeError("kaboom SELECT secret FROM t")

        self.app.health = boom
        noise = io.StringIO()
        with contextlib.redirect_stderr(noise):
            code, r = self.status(self.get, "/health")
        self.assertEqual(code, 500)
        body = json.loads(r.read())
        self.assertNotIn("kaboom", json.dumps(body))
        self.assertEqual(body["error"], "internal error")
        self.assertIn(body["ref"], noise.getvalue())         # the log has the key
        self.assertIn("kaboom", noise.getvalue())            # and the reason

    def test_a_session_lookup_that_throws_is_503_and_logged(self):
        """The lookup runs before routing, outside any handler's try, so a raise
        there used to close the connection with no status and no traceback: a
        client sees "logged out", an operator sees nothing. It is a server fault
        and has to say so, out loud."""
        import contextlib
        import io
        from unittest import mock

        noise = io.StringIO()
        with mock.patch.object(auth, "session_user", side_effect=RuntimeError("db gone")):
            with contextlib.redirect_stderr(noise):
                code, r = self.status(self.get, "/library")
        self.assertEqual(code, 503)
        body = json.loads(r.read())
        self.assertNotIn("db gone", json.dumps(body))   # the client gets no detail
        self.assertIn("db gone", noise.getvalue())      # the log does
        self.assertIn(body["ref"], noise.getvalue())

    def test_html_response_shape(self):
        r = self.get("/privacy")
        self.assertEqual(r.headers.get("Content-Type"), "text/html; charset=utf-8")
        self.assertIn("<!doctype", r.read().decode().lower())
        self.assertEqual(r.headers.get("Cache-Control"), "no-store")

    def test_raw_audio_response_shape(self):
        r = self.post("/speak", {"text": "hi", "provider": "fake", "user": "u1"})
        self.assertEqual(r.status, 200)
        self.assertEqual(r.headers.get("Content-Type"), "audio/mpeg")
        self.assertTrue(r.read())

    def test_bearer_token_counts_as_a_session(self):
        s = auth.local_register(self.app.conn, "bearer", "longenough", "")
        # first account = administrator = always owes a factor; clear it in the
        # database so this test stays about the Authorization header.
        info = auth.begin_enroll(self.app.conn, s)
        auth.confirm_enroll(self.app.conn, s,
                            totp.totp(info["secret"], at=time.time()))

        class H:
            SESSION_COOKIE = auth.SESSION_COOKIE

        tok = auth.create_session(self.app.conn, s, "local")
        # a bearer token is a session like any other, so it goes through the
        # same factor: finish it rather than pretend the gate is not there.
        auth.satisfy_factor(self.app.conn, tok)
        self.app.require_auth = True
        req = urllib.request.Request(self.url("/me"),
                                     headers={"Authorization": "Bearer " + tok})
        with urllib.request.urlopen(req) as r:
            self.assertEqual(r.status, 200)
            self.assertTrue(json.loads(r.read())["authenticated"])


class TestAuthDoors(Base):
    def test_an_unexpected_error_at_a_door_is_a_500_with_a_ref(self):
        """The doors run before routing, outside any handler's try. A raise that
        is not an AuthError (a database that went away, a bug) used to close the
        connection with no status, which a client reads as a network fault and an
        operator never sees. It has to answer 500 with a ref and log the trace."""
        import contextlib
        import io
        from unittest import mock

        cases = [
            ("POST", "/auth/local/register", {"username": "a", "password": "longenough"},
             auth, "local_register"),
            ("POST", "/auth/local/login", {"username": "a", "password": "longenough"},
             auth, "local_login"),
            ("POST", "/auth/reset", {"token": "t", "password": "longenough"},
             auth, "reset_password"),
            ("POST", "/auth/claim/confirm", {"claim": "c", "password": "x"},
             auth, "complete_claim"),
            ("POST", "/auth/forgot", {"email": "a@example.com"},
             auth, "request_password_reset"),
            ("GET", "/auth/claim?token=t", None, auth, "take_claim"),
            ("POST", "/auth/logout", {}, auth, "delete_session"),
            ("POST", "/webhook/stripe", {}, self.app, "payment_webhook"),
        ]
        for method, path, obj, target, attr in cases:
            with self.subTest(path=path):
                noise = io.StringIO()
                with mock.patch.object(target, attr, side_effect=RuntimeError("kaboom")):
                    with contextlib.redirect_stderr(noise):
                        if method == "GET":
                            code, r = self.status(self.get, path, False)
                        else:
                            code, r = self.status(self.post_no_follow, path, obj)
                self.assertEqual(code, 500)
                body = json.loads(r.read())
                self.assertNotIn("kaboom", json.dumps(body))
                self.assertIn(body["ref"], noise.getvalue())
                self.assertIn("kaboom", noise.getvalue())

    def test_start_redirects_and_sets_a_state_cookie(self):
        code, r = self.status(self.get, "/auth/fake/start", False)
        self.assertEqual(code, 302)
        self.assertIn("state=", r.headers.get("Location"))
        cookies = ",".join(r.headers.get_all("Set-Cookie") or [])
        self.assertIn(auth.STATE_COOKIE, cookies)

    def test_secure_cookie_when_base_url_is_https(self):
        os.environ["FIRESIDE_BASE_URL"] = "https://readfireside.example"
        code, r = self.status(self.get, "/auth/fake/start", False)
        cookies = ",".join(r.headers.get_all("Set-Cookie") or [])
        self.assertIn("Secure", cookies)

    def test_unknown_provider_is_404(self):
        code, _ = self.status(self.get, "/auth/nope/start", False)
        self.assertEqual(code, 404)

    def test_linking_without_a_session_is_401(self):
        code, _ = self.status(self.get, "/auth/fake/start?link=1", False)
        self.assertEqual(code, 401)

    def test_callback_without_state_is_400(self):
        code, _ = self.status(self.get, "/auth/fake/callback?code=x", False)
        self.assertEqual(code, 400)

    def test_callback_with_an_error_is_400(self):
        code, _ = self.status(self.get, "/auth/fake/callback?error=denied", False)
        self.assertEqual(code, 400)

    def test_logout_clears_the_cookie_and_redirects(self):
        code, r = self.status(self.post_no_follow, "/auth/logout", {})
        self.assertEqual(code, 302)
        self.assertIn("Max-Age=0", ",".join(r.headers.get_all("Set-Cookie") or []))

    def test_register_signs_in_and_survives_bad_input(self):
        code, r = self.status(self.post, "/auth/local/register", raw=b"{bad")
        self.assertEqual(code, 400)
        r = self.post("/auth/local/register", {"username": "surf", "password": "longenough"})
        self.assertEqual(r.status, 200)
        self.assertIn(auth.SESSION_COOKIE, ",".join(r.headers.get_all("Set-Cookie") or []))
        code, _ = self.status(self.post, "/auth/local/register",
                              {"username": "surf", "password": "longenough"})
        self.assertEqual(code, 401)

    def test_password_change_needs_a_session(self):
        code, _ = self.status(self.post, "/account/password",
                              {"current": "longenough", "password": "anotherpass"})
        self.assertEqual(code, 401)

    def test_password_change_swaps_the_password(self):
        self._signup("surf")
        r = self.post("/account/password",
                      {"current": "longenough", "password": "anotherpass"})
        self.assertEqual(r.status, 200)
        body = json.loads(r.read())
        self.assertTrue(body["ok"])
        self.assertEqual(body["username"], "surf")
        # the account still works with the new password
        self.assertEqual(auth.local_login(self.app.conn, "surf", "anotherpass"),
                         "local:surf")

    def test_password_change_refuses_a_wrong_current_one(self):
        self._signup("surf")
        code, r = self.status(self.post, "/account/password",
                              {"current": "not-it-at-all", "password": "anotherpass"})
        self.assertEqual(code, 400)
        self.assertIn("current password", json.loads(r.read())["error"])

    def test_password_change_shows_has_password_on_me(self):
        self._signup("surf")
        me = json.loads(self.get("/me").read())
        self.assertTrue(me["has_password"])

    def test_claim_check_and_confirm_reject_a_bad_token(self):
        code, r = self.status(self.get, "/auth/claim?token=nope")
        self.assertEqual(code, 410)
        code, r = self.status(self.post, "/auth/claim/confirm",
                              {"claim": "nope", "password": "longenough"})
        self.assertEqual(code, 401)

    def test_forgot_says_nothing_about_who_has_an_account(self):
        r = self.post("/auth/forgot", {"email": "nobody@example.com"})
        self.assertEqual(r.status, 200)
        self.assertIn("mail", json.loads(r.read()))

    def test_forgot_rejects_bad_json(self):
        code, _ = self.status(self.post, "/auth/forgot", raw=b"{bad")
        self.assertEqual(code, 400)

    def test_reset_rejects_a_bad_token(self):
        code, _ = self.status(self.post, "/auth/reset", {"token": "nope",
                                                         "password": "longenough"})
        self.assertEqual(code, 401)

    def test_webhook_route_reaches_the_provider(self):
        code, _ = self.status(self.post, "/webhook/nope", raw=b"{}")
        self.assertEqual(code, 404)

    def test_reset_rejects_bad_json(self):
        code, _ = self.status(self.post, "/auth/reset", raw=b"{bad")
        self.assertEqual(code, 400)

    def test_claim_confirm_rejects_bad_json(self):
        code, _ = self.status(self.post, "/auth/claim/confirm", raw=b"{bad")
        self.assertEqual(code, 400)


class TestAuthGate(Base):
    require_auth = True

    def test_private_route_needs_a_session_public_one_does_not(self):
        code, _ = self.status(self.get, "/library")
        self.assertEqual(code, 401)
        code, r = self.status(self.get, "/privacy")
        self.assertEqual(code, 200)


class TestHandlerHelpers(unittest.TestCase):
    def test_truthy(self):
        from host.app import _truthy
        for v in ("1", "true", "YES", " on "):
            self.assertTrue(_truthy(v))
        for v in ("", "0", "no", None):
            self.assertFalse(_truthy(v))


if __name__ == "__main__":
    unittest.main()


class TestPricingIsTheApp(Base):
    """/pricing is the app opened on its price view, not a second design.

    It used to be a standalone static page with its own header and its own
    checkout script, which is why the live site looked like two products and why
    the app could say "Not for sale yet" while that page charged a card. One
    route, one page, one checkout. The page must still be readable before an
    account exists, because a payment processor's reviewer reads it first.
    """

    def test_serves_the_app_shell(self):
        r = self.get("/pricing")
        body = r.read().decode()
        self.assertIn('id="v-plans"', body)
        self.assertIn("Paddle.Initialize", body)

    def test_prices_are_in_the_html_not_only_in_script(self):
        # Crawlable: a page whose prices only exist after a fetch is a page a
        # reviewer can see empty.
        body = self.get("/pricing").read().decode()
        self.assertIn("$18.75 per million characters", body)
        # The monthly rungs are static so a crawler reads a price without a
        # fetch. The yearly figure is painted from the catalog, because a
        # typed "or $36 a year" is a fact about the day it was typed.
        for cents in ("$5", "$10", "$22"):
            self.assertIn('<div class="amount">%s</div>' % cents, body)
