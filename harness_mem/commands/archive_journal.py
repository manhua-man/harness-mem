"""Short-lived cleanup authorizations bound to verified knowledge jobs.

Only opaque fingerprints survive an ordinary review. Native locators are held
while a requested deletion is outstanding. The host writer records its commit
on its own connection, including on a retry after a process crash.
"""
from __future__ import annotations

from contextlib import closing, contextmanager
from hashlib import sha256
import json
import os
from pathlib import Path
import sqlite3

from harness_mem.commands.knowledge_progress import FILE


class Retain(ValueError):
    """The exact operation cannot be proved safe."""


def require(condition, reason):
    if not condition:
        raise Retain(reason)


def file_stamp(path: Path) -> list:
    require(path.is_absolute() and path.resolve() == path and not path.is_symlink()
            and path.is_file(), "unsafe_file")
    before = path.stat()
    require(before.st_nlink == 1, "shared_file")
    with path.open("rb") as stream:
        hasher = sha256()
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            hasher.update(chunk)
        value = hasher.hexdigest()
    after = path.stat()
    require((before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns)
            == (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns), "file_changed")
    return [before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns, value]


def regular_database(path):
    require(path.is_absolute() and path.resolve() == path and path.is_file()
            and path.stat().st_nlink == 1, "unsupported_database")
    for suffix in ("-wal", "-shm", "-journal"):
        sibling = Path(str(path) + suffix)
        if os.path.lexists(sibling):
            require(sibling.resolve() == sibling and sibling.is_file()
                    and sibling.stat().st_nlink == 1, "unsafe_database_companion")


@contextmanager
def connection(path, *, write=False):
    regular_database(path)
    mode = "rw" if write else "ro"
    with closing(sqlite3.connect(path.as_uri() + "?mode=" + mode, uri=True, timeout=.5)) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        with db:
            yield db


def schema_digest(db, name="main"):
    parts = [dict(row) for row in db.execute(
        f"SELECT type,name,tbl_name,sql FROM {name}.sqlite_schema WHERE sql IS NOT NULL ORDER BY type,name")]
    return sha256(json.dumps(parts, sort_keys=True).encode()).hexdigest()


class Authorization:
    def __init__(self, root, job, token):
        self.file = (root / FILE).absolute()
        self.job = job
        self.token = token

    def attach(self, db):
        regular_database(self.file)
        db.execute("ATTACH DATABASE ? AS review", (str(self.file),))

    def mark(self, db):
        require(db.in_transaction, "transaction_required")
        changed = db.execute("""UPDATE review.cleanup SET committed=1
                                WHERE job=? AND token=? AND committed=0""",
                             (self.job, self.token)).rowcount
        require(changed == 1, "authorization_changed")
