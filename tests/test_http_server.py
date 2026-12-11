"""The listening socket: backlog, per-connection timeout, worker threads.

The stdlib default backlog is 5, so a page load that opens a dozen requests at
once (shell, library, covers, progress) on a cold box gets refused connections
and SYN retransmits. And with no socket timeout a client that connects and
never sends a request holds a thread forever.
"""

import os
import socket
import threading
import time
import unittest
from unittest.mock import patch

from host import app as app_mod


def _env(**kw):
    clean = {k: v for k, v in os.environ.items()
             if k not in ("FIRESIDE_HTTP_BACKLOG", "FIRESIDE_HTTP_TIMEOUT",
                          "FIRESIDE_PAYMENT_PROVIDER")}
    clean.update(kw)
    return patch.dict(os.environ, clean, clear=True)


def _serve():
    # No request in these tests reaches a route, so the app is never consulted.
    _, httpd = app_mod.serve(app=object(), port=0)
    return httpd


class ServerConfig(unittest.TestCase):
    def test_defaults(self):
        with _env():
            httpd = _serve()
        try:
            self.assertEqual(httpd.request_queue_size, 128)
            self.assertTrue(httpd.daemon_threads)
            self.assertEqual(httpd.RequestHandlerClass.timeout, 60)
        finally:
            httpd.server_close()

    def test_environment_overrides(self):
        with _env(FIRESIDE_HTTP_BACKLOG="256", FIRESIDE_HTTP_TIMEOUT="15"):
            httpd = _serve()
        try:
            self.assertEqual(httpd.request_queue_size, 256)
            self.assertEqual(httpd.RequestHandlerClass.timeout, 15)
        finally:
            httpd.server_close()

    def test_bad_values_fall_back_to_the_defaults(self):
        with _env(FIRESIDE_HTTP_BACKLOG="lots", FIRESIDE_HTTP_TIMEOUT="-3"):
            httpd = _serve()
        try:
            self.assertEqual(httpd.request_queue_size, 128)
            self.assertEqual(httpd.RequestHandlerClass.timeout, 60)
        finally:
            httpd.server_close()


class IdleConnection(unittest.TestCase):
    def test_a_silent_client_is_disconnected(self):
        with _env(FIRESIDE_HTTP_TIMEOUT="0.5"):
            httpd = _serve()
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        try:
            s = socket.create_connection(httpd.server_address[:2])
            s.settimeout(10)
            try:
                # sends nothing: the server must hang up on its own
                self.assertEqual(s.recv(1024), b"")
            finally:
                s.close()
        finally:
            httpd.shutdown()
            httpd.server_close()


class Recorder:
    def __init__(self):
        self.writes = []

    def write(self, b):
        self.writes.append(bytes(b))


class ChunkedWrites(unittest.TestCase):
    def test_a_large_body_goes_out_in_bounded_writes(self):
        # sendall() treats the socket timeout as a deadline for the whole call,
        # so one write of a 30 MB chapter to a phone on a slow link would time
        # out mid-body. Bounded writes make the timeout apply per slice.
        Handler = app_mod.make_handler(object())
        h = object.__new__(Handler)
        h.wfile = Recorder()
        data = os.urandom(app_mod.WRITE_CHUNK * 3 + 17)
        h._write_body(data)
        self.assertEqual(b"".join(h.wfile.writes), data)
        self.assertEqual(len(h.wfile.writes), 4)
        self.assertTrue(all(len(w) <= app_mod.WRITE_CHUNK for w in h.wfile.writes))


if __name__ == "__main__":
    unittest.main()
