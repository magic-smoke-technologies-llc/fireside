"""Back up and restore a Fireside data directory.

    python3 tools/backup.py backup  --out /backups [--data /data]
    python3 tools/backup.py restore /backups/fireside-backup-20260101T030405Z --data /data [--force]

Why a tool and not `cp`: the SQLite file is live. Copying it while the server
writes can capture a torn page set that will not open. `backup` uses SQLite's
own online backup API, which takes a consistent snapshot while the server keeps
running, then copies the local blob store next to it.

A backup is a directory, `fireside-backup-<UTC timestamp>`, holding:

    fireside.db      the SQLite snapshot
    blobs/           the content-addressed audio store (objects/ab/<sha256>)
    MANIFEST.json    what was taken, and what was not

The database is snapshotted first and the blobs after it. Blobs are immutable
and a row only ever points at a blob that already existed, so every blob the
snapshot refers to is normally there by the time the copy runs (a few newer,
unreferenced blobs may ride along, which is harmless). A blob deleted while the
copy runs (an account erase) is skipped, so a row in the snapshot can then point
at a blob the backup lacks, exactly as the live data would a moment later.

Not covered, and said so rather than faked: with FIRESIDE_DB_TYPE=mysql the
database is not in a file, use `mysqldump --single-transaction`; with a
non-local FIRESIDE_STORAGE (Azure blob) the audio is not on this disk, use
Azure blob soft delete / versioning or container snapshots. The parts that can
be taken still are, and the exit status is 3 when something was left out.

`restore` refuses to touch a data directory that already has anything in it,
unless --force, which replaces the database and the blob store (other files in
the directory are left alone). Stop the server before restoring.

Exit status: 0 ok, 1 refused or failed, 2 nothing this tool can back up,
3 partial backup.
"""

import argparse
import json
import os
import shutil
import sqlite3
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from host import db as fdb  # noqa: E402

DB_NAME = "fireside.db"
BLOBS_NAME = "blobs"
MANIFEST = "MANIFEST.json"

MYSQL_NOTE = (
    "The database is MySQL/MariaDB, which this tool does not back up. Use e.g.\n"
    "    mysqldump --single-transaction --routines <dbname> > fireside.sql\n"
    "and restore it with the mysql client."
)
STORAGE_NOTE = (
    "Blob storage is '%s', not the local disk, so no audio was copied. For Azure\n"
    "blob use container soft delete and blob versioning, or take blob snapshots\n"
    "(az storage blob snapshot / Azure Backup for blobs) on the container."
)


class BackupError(Exception):
    pass


class RestoreRefused(BackupError):
    pass


class NothingToBackUp(BackupError):
    """Neither the database nor the blob store is something this tool can copy."""


def _sqlite_file(data, db_path=None):
    """The SQLite file for `data`, from an explicit path, FIRESIDE_DB_CONN or the default."""
    conn = db_path if db_path is not None else fdb.db_conn()
    if not conn:
        return os.path.join(data, DB_NAME)
    for prefix in ("sqlite:///", "sqlite://"):
        if conn.startswith(prefix):
            conn = conn[len(prefix):]
            break
    return conn


def _copy_tree(src, dst):
    """Copy a blob tree, skipping in-flight .tmp files and anything deleted mid-copy."""
    n = 0
    for root, _dirs, files in os.walk(src):
        rel = os.path.relpath(root, src)
        out = dst if rel == "." else os.path.join(dst, rel)
        os.makedirs(out, exist_ok=True)
        for f in files:
            if f.endswith(".tmp"):
                continue
            try:
                shutil.copy2(os.path.join(root, f), os.path.join(out, f))
                n += 1
            except FileNotFoundError:
                pass
    return n


def _new_dest(out):
    out = os.path.abspath(out)
    os.makedirs(out, exist_ok=True)
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    for i in range(1, 1000):
        dest = os.path.join(out, "fireside-backup-" + stamp + ("" if i == 1 else "-%d" % i))
        try:
            os.mkdir(dest)
            return dest
        except FileExistsError:
            continue
    raise BackupError("could not create a backup directory under %s" % out)


def backup(data, out, db_engine="sqlite", storage="local", db_path=None):
    """Take a backup of `data` into a new directory under `out`.

    Returns (dest_dir, notes); notes lists what was left out and why. Raises
    BackupError when there is nothing this tool can take.
    """
    data = os.path.abspath(data)
    notes = []
    do_db = db_engine == "sqlite"
    do_blobs = storage == "local"
    if not do_db:
        notes.append(MYSQL_NOTE)
    if not do_blobs:
        notes.append(STORAGE_NOTE % storage)
    if not do_db and not do_blobs:
        raise NothingToBackUp("\n".join(notes))
    src_db = _sqlite_file(data, db_path)
    if do_db and not os.path.isfile(src_db):
        raise BackupError("no SQLite database at %s (is --data right?)" % src_db)
    blobs = os.path.join(data, BLOBS_NAME)
    if do_blobs and not os.path.isdir(blobs) and not do_db:
        raise BackupError("no blob store at %s (is --data right?)" % blobs)
    dest = _new_dest(out)
    manifest = {"created_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "database": None, "blobs": None, "left_out": notes}
    try:
        if do_db:
            src = sqlite3.connect(src_db, timeout=60)
            dst = sqlite3.connect(os.path.join(dest, DB_NAME))
            try:
                src.backup(dst)
            finally:
                dst.close()
                src.close()
            manifest["database"] = DB_NAME
        if do_blobs:
            manifest["blobs"] = _copy_tree(blobs, os.path.join(dest, BLOBS_NAME)) \
                if os.path.isdir(blobs) else 0
            os.makedirs(os.path.join(dest, BLOBS_NAME), exist_ok=True)
        with open(os.path.join(dest, MANIFEST), "w", encoding="utf-8") as f:
            json.dump(manifest, f, indent=2)
    except BaseException:
        shutil.rmtree(dest, ignore_errors=True)
        raise
    return dest, notes


def _check_db(path):
    """Raise BackupError unless the SQLite file at `path` passes integrity_check."""
    c = sqlite3.connect(path)
    try:
        ok = c.execute("PRAGMA integrity_check").fetchone()[0]
    except sqlite3.DatabaseError as e:
        raise BackupError("%s is not a usable database: %s" % (path, e))
    finally:
        c.close()
    if ok != "ok":
        raise BackupError("%s failed integrity_check: %s" % (path, ok))


def restore(src, data, force=False):
    """Restore the backup directory `src` into the data dir `data`."""
    src = os.path.abspath(src)
    data = os.path.abspath(data)
    if not os.path.isfile(os.path.join(src, MANIFEST)):
        raise BackupError("%s is not a Fireside backup (no %s)" % (src, MANIFEST))
    try:
        with open(os.path.join(src, MANIFEST), encoding="utf-8") as f:
            json.load(f)
    except (OSError, ValueError) as e:
        raise BackupError("the backup's %s is unreadable: %s" % (MANIFEST, e))
    has_db = os.path.isfile(os.path.join(src, DB_NAME))
    has_blobs = os.path.isdir(os.path.join(src, BLOBS_NAME))
    # check the backup is sound BEFORE anything in the target is removed, so a
    # truncated copy can never cost the live data
    if has_db:
        _check_db(os.path.join(src, DB_NAME))
    if os.path.isdir(data) and os.listdir(data) and not force:
        raise RestoreRefused(
            "%s is not empty; refusing to restore over it. Use --force to replace its "
            "database and blob store." % data)
    os.makedirs(data, exist_ok=True)
    if force:
        for name in (DB_NAME, DB_NAME + "-wal", DB_NAME + "-shm", DB_NAME + "-journal"):
            if has_db and os.path.exists(os.path.join(data, name)):
                os.remove(os.path.join(data, name))
        if has_blobs:
            shutil.rmtree(os.path.join(data, BLOBS_NAME), ignore_errors=True)
    if has_db:
        shutil.copy2(os.path.join(src, DB_NAME), os.path.join(data, DB_NAME))
        _check_db(os.path.join(data, DB_NAME))
    if has_blobs:
        _copy_tree(os.path.join(src, BLOBS_NAME), os.path.join(data, BLOBS_NAME))
        os.makedirs(os.path.join(data, BLOBS_NAME), exist_ok=True)
    return data


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("backup", help="take a consistent backup into --out")
    b.add_argument("--data", default=None, help="data dir (default: $FIRESIDE_DATA)")
    b.add_argument("--out", required=True, help="directory to put the timestamped backup under")
    b.add_argument("--db", default=None, help="SQLite file, if not <data>/fireside.db")
    r = sub.add_parser("restore", help="restore a backup directory into --data")
    r.add_argument("backup_dir")
    r.add_argument("--data", default=None, help="data dir (default: $FIRESIDE_DATA)")
    r.add_argument("--force", action="store_true",
                   help="replace the database and blob store in a non-empty data dir")
    a = ap.parse_args(argv)
    data = a.data or fdb.default_data_dir()
    try:
        if a.cmd == "backup":
            engine = fdb.db_type()
            storage = (os.environ.get("FIRESIDE_STORAGE") or "local").strip() or "local"
            try:
                dest, notes = backup(data, a.out, engine, storage, a.db)
            except BackupError as e:
                print("backup: " + str(e), file=sys.stderr)
                return 2 if isinstance(e, NothingToBackUp) else 1
            print("backup written to " + dest)
            for n in notes:
                print("NOT backed up: " + n, file=sys.stderr)
            return 3 if notes else 0
        restore(a.backup_dir, data, a.force)
        print("restored into " + os.path.abspath(data))
        print("start the server against it; the database was integrity-checked.")
        return 0
    except RestoreRefused as e:
        print("restore: " + str(e), file=sys.stderr)
        return 1
    except BackupError as e:
        print("%s: %s" % (a.cmd, e), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
