"""Durable FIFO. Hold the worker lock, never a queue transaction, across model calls."""

from __future__ import annotations

from contextlib import closing, contextmanager
import json
from pathlib import Path
import re
import sqlite3
import time


def connect(root: Path):
    db = sqlite3.connect(root / "queue.sqlite")
    db.row_factory = sqlite3.Row
    return db


def configure(root, data, size, wait, model, effort, *, cleanup=False):
    if size <= 0 or wait < 0:
        raise ValueError("size must be positive and wait-seconds nonnegative")
    root.mkdir(parents=True, exist_ok=True)
    with closing(connect(root)) as db, db:
        db.executescript("""
            CREATE TABLE IF NOT EXISTS settings(
                id INTEGER PRIMARY KEY, enabled INTEGER, data TEXT, size INTEGER,
                wait INTEGER, model TEXT, effort TEXT);
            CREATE TABLE IF NOT EXISTS events(
                sid TEXT PRIMARY KEY, path TEXT, stamp TEXT, queued REAL, state TEXT, error TEXT);
            CREATE TABLE IF NOT EXISTS runs(
                started REAL, finished REAL, selected INTEGER, completed INTEGER,
                batch_id TEXT, usage TEXT, error TEXT);
        """)
        db.execute("BEGIN IMMEDIATE")
        if "cleanup" not in {column[1] for column in db.execute("PRAGMA table_info(settings)")}:
            db.execute("ALTER TABLE settings ADD COLUMN cleanup INTEGER NOT NULL DEFAULT 0")
        current = settings(db)
        if current and current["data"] != str(data):
            raise ValueError("use a separate CODEX_HOME for a different memory directory")
        db.execute("INSERT OR REPLACE INTO settings VALUES(1,1,?,?,?,?,?,?)",
                   (str(data), size, wait, model, effort, int(cleanup)))


def settings(db):
    row = db.execute("SELECT * FROM settings").fetchone()
    return dict(row) if row else {}


def status(db):
    last = db.execute("SELECT * FROM runs ORDER BY rowid DESC LIMIT 1").fetchone()
    last_run = {**dict(last), "usage": json.loads(last["usage"])} if last else None
    if last_run and "_review_summary" in last_run["usage"]:
        last_run["review_summary"] = last_run["usage"].pop("_review_summary")
    return dict(settings=settings(db), counts=dict(db.execute(
        "SELECT state, count(*) FROM events GROUP BY state")),
        failures=[dict(row) for row in db.execute(
            "SELECT sid,error FROM events WHERE state='failed'")],
        last_run=last_run)


def enqueue(db, home, event):
    sid = event.get("session_id")
    if event.get("hook_event_name") != "SessionEnd" or not isinstance(sid, str):
        return False
    if not re.fullmatch(r"[a-zA-Z0-9_-]+", sid) or not event.get("transcript_path"):
        return False
    path = Path(event["transcript_path"]).resolve()
    if not any(path.is_relative_to(home / sub) for sub in ("sessions", "archived_sessions")):
        return False
    if not path.name.endswith("-" + sid + ".jsonl") or not path.is_file():
        return False
    stamp = revision(path)
    with db:
        db.execute("""INSERT INTO events VALUES(?,?,?,?,'pending',NULL)
          ON CONFLICT(sid) DO UPDATE SET path=excluded.path, stamp=excluded.stamp, state='pending',
            queued=CASE WHEN state='pending' THEN queued ELSE excluded.queued END, error=NULL
          WHERE events.stamp != excluded.stamp""", (sid, str(path), stamp, time.time()))
    return True


def revision(path):
    meta = path.stat()
    return f"{meta.st_size}:{meta.st_mtime_ns}"


@contextmanager
def worker_lock(root):
    # SQLite releases this OS lock on crash. Other producers can still enqueue.
    with closing(sqlite3.connect(root / "worker.sqlite", timeout=0)) as lock:
        try:
            lock.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError as exc:
            if "locked" not in str(exc):
                raise
            yield False
        else:
            yield True


def pending(db):
    return db.execute("SELECT 1 FROM events WHERE state='pending' LIMIT 1").fetchone() is not None


def dispatch(db, cfg, rows, process):
    started = time.time()
    receipt = {}
    try:
        process(cfg, [row["sid"] for row in rows], receipt)
    except Exception as exc:
        # Never put source text, provider responses or model arguments in the queue.
        receipt["error"] = type(exc).__name__
    done = set(receipt.get("done", []))
    failed = receipt.get("failed", {})
    waiting = sum(reason == "awaiting_archive" for reason in failed.values())
    error = receipt.get("error") or (None if len(done) + waiting == len(rows) else "incomplete")
    if any(not receipt.get(key, {}).get("success", True) for key in ("cleanup", "recovery")):
        error = error or "cleanup_requires_review"
    with db:
        for row in rows:
            sid = row["sid"]
            ok = sid in done
            if failed.get(sid) == "awaiting_archive":
                db.execute("UPDATE events SET state='waiting_archive',error=NULL WHERE sid=? AND stamp=?",
                           (sid, row["stamp"]))
                continue
            # A newer SessionEnd during processing must remain pending.
            db.execute("UPDATE events SET state=?,error=? WHERE sid=? AND stamp=?",
                       ("done" if ok else "failed", None if ok else failed.get(sid, error),
                        sid, row["stamp"]))
        # Keep existing queue files readable. Only counts, never draft bodies or tool evidence.
        usage = dict(receipt.get("usage", {}))
        if receipt.get("review_summary"):
            usage["_review_summary"] = receipt["review_summary"]
        db.execute("INSERT INTO runs VALUES(?,?,?,?,?,?,?)",
                   (started, time.time(), len(rows), len(done), receipt.get("batch_id"),
                    json.dumps(usage), error))


def work(root, process, active):
    with closing(connect(root)) as db:
        while True:
            with worker_lock(root) as owner:
                if not owner:
                    return
                while True:
                    cfg = settings(db)
                    if not cfg.get("enabled"):
                        return
                    rows = db.execute("""SELECT * FROM events WHERE state='pending'
                                         ORDER BY queued,rowid""").fetchall()
                    if not rows:
                        break
                    ready = []
                    for row in rows:
                        if active(row["sid"]):
                            continue
                        path = Path(row["path"])
                        # An archive move can change the path. Distill re-resolves
                        # missing paths by native ID and verifies the selected revision.
                        if path.is_file() and revision(path) != row["stamp"]:
                            with db:
                                db.execute("""UPDATE events SET state='failed',error='changed_since_end'
                                              WHERE sid=? AND stamp=?""", (row["sid"], row["stamp"]))
                            continue
                        ready.append(row)
                        if len(ready) == cfg["size"]:
                            break
                    if ready and (len(ready) == cfg["size"] or
                                  time.time() - ready[0]["queued"] >= cfg["wait"]):
                        dispatch(db, cfg, ready, process)
                    else:
                        time.sleep(1)
            # Close the startup/exit race with a producer that saw the old owner.
            if not pending(db):
                return
