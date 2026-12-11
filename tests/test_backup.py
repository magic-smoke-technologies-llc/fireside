"""tools/backup.py: a consistent online backup and a refusing restore.

The point of the tool is that copying a live SQLite file can give a torn copy,
so the main test backs up while a second connection is writing and then proves
the copy is whole: it passes integrity_check and holds only complete
transactions. Restore must never merge into, or overwrite, a data dir that has
something in it unless told to.
"""

import contextlib
import io
import os
import sqlite3
import tempfile
import threading
import unittest

from storage.local import LocalBackend
from tools import backup as bk


def _make_data(root, rows=10, blobs=(b"one", b"two")):
    """A data dir shaped like the app's: fireside.db plus blobs/objects."""
    os.makedirs(root, exist_ok=True)
    db = sqlite3.connect(os.path.join(root, "fireside.db"))
    db.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, pair INTEGER, v TEXT)")
    for i in range(rows):
        db.execute("INSERT INTO t (pair, v) VALUES (?, ?)", (i, "row%d" % i))
    db.commit()
    db.close()
    store = LocalBackend(os.path.join(root, "blobs"))
    refs = [store.put(b) for b in blobs]
    return refs


def _read(path):
    with open(path, "rb") as f:
        return f.read()


def _run(argv, env=None):
    out, err = io.StringIO(), io.StringIO()
    old = {k: os.environ.get(k) for k in (env or {})}
    os.environ.update(env or {})
    try:
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = bk.main(argv)
    finally:
        for k, v in old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
    return code, out.getvalue() + err.getvalue()


class BackupTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = self._tmp.name
        self.data = os.path.join(self.tmp, "data")
        self.out = os.path.join(self.tmp, "backups")
        self.refs = _make_data(self.data)

    def test_backup_while_a_second_connection_writes_is_whole(self):
        stop = threading.Event()
        errors = []

        def writer():
            try:
                c = sqlite3.connect(os.path.join(self.data, "fireside.db"), timeout=30)
                n = 1000
                while not stop.is_set():
                    # always two rows per transaction: a torn copy shows an odd count
                    c.execute("INSERT INTO t (pair, v) VALUES (?, 'w')", (n,))
                    c.execute("INSERT INTO t (pair, v) VALUES (?, 'w')", (n,))
                    c.commit()
                    n += 1
                c.close()
            except Exception as e:  # pragma: no cover - reported below
                errors.append(e)

        th = threading.Thread(target=writer)
        th.start()
        try:
            dests = [bk.backup(self.data, self.out)[0] for _ in range(3)]
        finally:
            stop.set()
            th.join()
        self.assertEqual(errors, [])
        for dest in dests:
            c = sqlite3.connect(os.path.join(dest, "fireside.db"))
            self.assertEqual(c.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            n = c.execute("SELECT COUNT(*) FROM t").fetchone()[0]
            self.assertEqual(n % 2, 0, "a half-applied transaction leaked into the backup")
            self.assertGreaterEqual(n, 10)
            c.close()

    def test_backup_lands_in_a_timestamped_directory_with_the_blobs(self):
        dest, notes = bk.backup(self.data, self.out)
        self.assertEqual(os.path.dirname(dest), os.path.abspath(self.out))
        self.assertRegex(os.path.basename(dest), r"^fireside-backup-\d{8}T\d{6}Z")
        self.assertEqual(notes, [])
        store = LocalBackend(os.path.join(dest, "blobs"))
        self.assertEqual([store.get(r) for r in self.refs], [b"one", b"two"])

    def test_two_backups_in_the_same_second_do_not_collide(self):
        a, _ = bk.backup(self.data, self.out)
        b, _ = bk.backup(self.data, self.out)
        self.assertNotEqual(a, b)

    def test_an_in_flight_blob_temp_file_is_not_copied(self):
        tmp = os.path.join(self.data, "blobs", "objects", "ab")
        os.makedirs(tmp, exist_ok=True)
        with open(os.path.join(tmp, "ab" + "0" * 62 + ".tmp"), "wb") as f:
            f.write(b"half")
        dest, _ = bk.backup(self.data, self.out)
        for root, _d, files in os.walk(os.path.join(dest, "blobs")):
            self.assertFalse([f for f in files if f.endswith(".tmp")])

    def test_restore_into_a_fresh_dir_finds_rows_and_blobs(self):
        dest, _ = bk.backup(self.data, self.out)
        fresh = os.path.join(self.tmp, "restored")
        bk.restore(dest, fresh)
        c = sqlite3.connect(os.path.join(fresh, "fireside.db"))
        self.assertEqual(c.execute("SELECT COUNT(*) FROM t").fetchone()[0], 10)
        self.assertEqual(c.execute("SELECT v FROM t WHERE pair = 3").fetchone()[0], "row3")
        c.close()
        store = LocalBackend(os.path.join(fresh, "blobs"))
        self.assertEqual([store.get(r) for r in self.refs], [b"one", b"two"])

    def test_restore_into_an_existing_empty_dir_is_fine(self):
        dest, _ = bk.backup(self.data, self.out)
        empty = os.path.join(self.tmp, "empty")
        os.makedirs(empty)
        bk.restore(dest, empty)
        self.assertTrue(os.path.isfile(os.path.join(empty, "fireside.db")))

    def test_restore_refuses_a_non_empty_target_and_leaves_it_alone(self):
        dest, _ = bk.backup(self.data, self.out)
        before = _read(os.path.join(self.data, "fireside.db"))
        with self.assertRaises(bk.RestoreRefused):
            bk.restore(dest, self.data)
        self.assertEqual(_read(os.path.join(self.data, "fireside.db")), before)

    def test_restore_force_replaces_the_target(self):
        dest, _ = bk.backup(self.data, self.out)
        c = sqlite3.connect(os.path.join(self.data, "fireside.db"))
        c.execute("DELETE FROM t")
        c.commit()
        c.close()
        bk.restore(dest, self.data, force=True)
        c = sqlite3.connect(os.path.join(self.data, "fireside.db"))
        self.assertEqual(c.execute("SELECT COUNT(*) FROM t").fetchone()[0], 10)
        c.close()

    def _corrupt(self, dest):
        path = os.path.join(dest, "fireside.db")
        size = os.path.getsize(path)
        with open(path, "r+b") as f:
            f.truncate(size // 2)          # a copy cut short, as a full disk would leave it

    def _tree_state(self, root):
        state = {}
        for r, _d, files in os.walk(root):
            for f in files:
                p = os.path.join(r, f)
                state[os.path.relpath(p, root)] = _read(p)
        return state

    def test_restore_force_with_a_corrupt_backup_leaves_the_target_untouched(self):
        dest, _ = bk.backup(self.data, self.out)
        self._corrupt(dest)
        before = self._tree_state(self.data)
        with self.assertRaises(bk.BackupError):
            bk.restore(dest, self.data, force=True)
        self.assertEqual(self._tree_state(self.data), before)

    def test_restore_with_an_unreadable_manifest_is_refused(self):
        dest, _ = bk.backup(self.data, self.out)
        with open(os.path.join(dest, "MANIFEST.json"), "w") as f:
            f.write("{not json")
        with self.assertRaises(bk.BackupError):
            bk.restore(dest, os.path.join(self.tmp, "fresh"))

    def test_restore_rejects_a_directory_that_is_not_a_backup(self):
        with self.assertRaises(bk.BackupError):
            bk.restore(self.tmp, os.path.join(self.tmp, "x"))

    def test_backup_of_a_missing_data_dir_says_so(self):
        with self.assertRaises(bk.BackupError):
            bk.backup(os.path.join(self.tmp, "nope"), self.out)

    def test_mysql_is_not_pretended(self):
        code, text = _run(["backup", "--data", self.data, "--out", self.out],
                          env={"FIRESIDE_DB_TYPE": "mysql",
                               "FIRESIDE_DB_CONN": "u:p@h:3306/fireside"})
        self.assertNotEqual(code, 0)
        self.assertIn("mysqldump", text)
        self.assertNotIn("u:p", text, "the connection string carries a password")

    def test_mysql_plus_azure_has_nothing_to_take_and_exits_2(self):
        code, text = _run(["backup", "--data", self.data, "--out", self.out],
                          env={"FIRESIDE_DB_TYPE": "mysql", "FIRESIDE_DB_CONN": "u:p@h:3306/f",
                               "FIRESIDE_STORAGE": "azure"})
        self.assertEqual(code, 2)
        self.assertIn("mysqldump", text)
        self.assertIn("snapshot", text.lower())
        self.assertFalse(os.path.exists(self.out) and os.listdir(self.out))

    def test_azure_storage_is_not_pretended(self):
        code, text = _run(["backup", "--data", self.data, "--out", self.out],
                          env={"FIRESIDE_STORAGE": "azure", "FIRESIDE_DB_TYPE": "sqlite",
                               "FIRESIDE_DB_CONN": ""})
        self.assertNotEqual(code, 0)
        self.assertIn("snapshot", text.lower())
        # the SQLite half is still worth taking, and says what it skipped
        made = os.listdir(self.out)
        self.assertEqual(len(made), 1)
        self.assertTrue(os.path.isfile(os.path.join(self.out, made[0], "fireside.db")))
        self.assertFalse(os.path.exists(os.path.join(self.out, made[0], "blobs")))

    def test_cli_round_trip_and_force_flag(self):
        env = {"FIRESIDE_DB_TYPE": "sqlite", "FIRESIDE_DB_CONN": "", "FIRESIDE_STORAGE": "local"}
        code, text = _run(["backup", "--data", self.data, "--out", self.out], env)
        self.assertEqual(code, 0, text)
        dest = os.path.join(self.out, os.listdir(self.out)[0])
        target = os.path.join(self.tmp, "cli-restored")
        code, text = _run(["restore", dest, "--data", target], env)
        self.assertEqual(code, 0, text)
        code, text = _run(["restore", dest, "--data", target], env)
        self.assertNotEqual(code, 0)
        self.assertIn("--force", text)
        code, text = _run(["restore", dest, "--data", target, "--force"], env)
        self.assertEqual(code, 0, text)


if __name__ == "__main__":
    unittest.main()
