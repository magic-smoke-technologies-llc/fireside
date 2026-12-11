"""The DB shim's round trips and lock waits.

MySQL: a ping is a network round trip, and it used to precede every statement
while the global lock was held, so every query paid twice. It should only be
paid when the connection may have gone stale (idle a while), and a connection
that did drop is reconnected and the statement retried once.

SQLite: render workers open their own connection beside the request one, so
the file is shared by two writers. WAL lets readers carry on while a writer
commits, and a busy timeout makes a second writer wait instead of failing.
"""

import os
import shutil
import sqlite3
import tempfile
import threading
import time
import unittest

from host import db


class InterfaceError(Exception):
    """Named like pymysql's: the shim matches on the class name, not the module."""


class OperationalError(Exception):
    pass


class FakeCursor:
    def __init__(self, raw):
        self.raw = raw

    def execute(self, sql, params=()):
        self.raw.statements.append(sql)
        if self.raw.fail_next:
            exc = self.raw.fail_next.pop(0)
            raise exc


class FakeRaw:
    """Just enough of a pymysql connection to count what the shim asks of it."""

    def __init__(self):
        self.pings = 0
        self.statements = []
        self.fail_next = []

    def ping(self, reconnect=True):
        self.pings += 1

    def cursor(self):
        return FakeCursor(self)

    def commit(self):
        pass

    def rollback(self):
        pass


def fake_mysql(raw):
    c = object.__new__(db.MySQLConnection)
    c._raw = raw
    c._lock = threading.RLock()
    c._in_txn = False
    c._last_used = time.monotonic()
    return c


class MySQLPing(unittest.TestCase):
    def test_back_to_back_statements_do_not_ping(self):
        raw = FakeRaw()
        c = fake_mysql(raw)
        for _ in range(20):
            c.execute("SELECT 1")
        self.assertEqual(len(raw.statements), 20)
        self.assertEqual(raw.pings, 0)

    def test_an_idle_connection_is_pinged_before_use(self):
        raw = FakeRaw()
        c = fake_mysql(raw)
        c._last_used = time.monotonic() - db.MYSQL_PING_IDLE_SECONDS - 1
        c.execute("SELECT 1")
        c.execute("SELECT 2")
        self.assertEqual(raw.pings, 1)

    def test_a_dropped_connection_is_reconnected_and_retried_once(self):
        raw = FakeRaw()
        raw.fail_next = [InterfaceError(0, "")]
        c = fake_mysql(raw)
        c.execute("SELECT 1")
        self.assertEqual(raw.statements, ["SELECT 1", "SELECT 1"])
        self.assertEqual(raw.pings, 1)

    def test_server_gone_away_is_retried_once(self):
        raw = FakeRaw()
        raw.fail_next = [OperationalError(2006, "MySQL server has gone away")]
        c = fake_mysql(raw)
        c.execute("SELECT 1")
        self.assertEqual(raw.statements, ["SELECT 1", "SELECT 1"])

    def test_a_drop_inside_a_transaction_is_not_retried(self):
        # A reconnect is a new session: the transaction's earlier statements are
        # gone, so replaying the last one alone would commit half of it.
        raw = FakeRaw()
        c = fake_mysql(raw)
        c.execute("START TRANSACTION")
        raw.fail_next = [InterfaceError(0, "")]
        with self.assertRaises(InterfaceError):
            c.execute("UPDATE x SET a=1")
        self.assertEqual(raw.statements.count("UPDATE x SET a=1"), 1)

    def test_lost_during_query_is_not_retried(self):
        # 2013 means the statement may already have run: a retry could apply
        # a write twice.
        raw = FakeRaw()
        raw.fail_next = [OperationalError(2013, "Lost connection during query")]
        c = fake_mysql(raw)
        with self.assertRaises(OperationalError):
            c.execute("INSERT INTO x VALUES(1)")
        self.assertEqual(len(raw.statements), 1)

    def test_other_errors_are_not_retried(self):
        raw = FakeRaw()
        raw.fail_next = [OperationalError(1064, "syntax")]
        c = fake_mysql(raw)
        with self.assertRaises(OperationalError):
            c.execute("SELEC 1")
        self.assertEqual(len(raw.statements), 1)


class SQLiteConcurrency(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.path = os.path.join(self.tmp, "t.db")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_a_file_database_is_in_wal_mode(self):
        c = db.SQLiteConnection(self.path)
        try:
            mode = c.execute("PRAGMA journal_mode").fetchone()[0]
            self.assertEqual(mode.lower(), "wal")
        finally:
            c.close()

    def test_the_busy_timeout_is_set(self):
        c = db.SQLiteConnection(self.path)
        try:
            ms = c.execute("PRAGMA busy_timeout").fetchone()[0]
            self.assertEqual(ms, int(db.SQLITE_BUSY_TIMEOUT_SECONDS * 1000))
        finally:
            c.close()

    def test_a_memory_database_still_opens(self):
        c = db.SQLiteConnection(":memory:")
        try:
            self.assertEqual(c.execute("SELECT 1").fetchone()[0], 1)
        finally:
            c.close()

    def test_a_second_writer_waits_for_the_first(self):
        a = db.SQLiteConnection(self.path)
        b = db.SQLiteConnection(self.path)
        try:
            a.execute("CREATE TABLE t(x)")
            a.commit()
            a.execute("BEGIN IMMEDIATE")
            a.execute("INSERT INTO t VALUES(1)")
            out = {}

            def write():
                try:
                    b.execute("INSERT INTO t VALUES(2)")
                    b.commit()
                    out["ok"] = True
                except sqlite3.OperationalError as e:
                    out["err"] = e

            th = threading.Thread(target=write)
            th.start()
            time.sleep(0.3)                     # b is now waiting on a's lock
            a.commit()
            th.join(10)
            self.assertEqual(out, {"ok": True})
            self.assertEqual(sorted(r[0] for r in a.execute("SELECT x FROM t")), [1, 2])
        finally:
            a.close()
            b.close()

    def test_a_reader_is_not_blocked_by_an_open_write(self):
        # WAL's point for this app: the request connection keeps answering
        # reads while a render worker's write transaction is open.
        a = db.SQLiteConnection(self.path)
        b = db.SQLiteConnection(self.path)
        try:
            a.execute("CREATE TABLE t(x)")
            a.execute("INSERT INTO t VALUES(1)")
            a.commit()
            a.execute("BEGIN EXCLUSIVE")
            a.execute("INSERT INTO t VALUES(2)")
            rows = b.execute("SELECT x FROM t").fetchall()
            self.assertEqual([r[0] for r in rows], [1])
            a.commit()
        finally:
            a.close()
            b.close()


if __name__ == "__main__":
    unittest.main()
