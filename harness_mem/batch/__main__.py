"""Install or remove only the two harness-mem queue hooks for this Codex home."""

from __future__ import annotations

import argparse
from contextlib import closing
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile

from . import queue


def update_hooks(home, enable):
    path = home / "hooks.json"
    original = path.read_bytes() if path.exists() else None
    document = json.loads(original) if original is not None else {}
    hooks = document.setdefault("hooks", {})
    args = [sys.executable, "-I", "-m", "harness_mem.batch", "hook"]
    command = (subprocess.list2cmdline if os.name == "nt" else shlex.join)(args)
    for name in ("SessionStart", "SessionEnd"):
        groups = hooks.get(name, [])
        groups = [g for g in groups if not managed(g)]
        if enable:
            groups.append({"hooks": [{"type": "command", "command": command, "timeout": 3}]})
        if groups:
            hooks[name] = groups
        else:
            hooks.pop(name, None)
    with tempfile.NamedTemporaryFile(dir=home, delete=False) as out:
        tmp = Path(out.name)
        out.write((json.dumps(document, ensure_ascii=False, indent=2) + "\n").encode())
    try:
        if (path.read_bytes() if path.exists() else None) != original:
            raise RuntimeError("hooks.json changed during setup")
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def managed(group):
    items = group.get("hooks", [])
    return (set(group) == {"hooks"} and len(items) == 1 and
            items[0].get("type") == "command" and
            items[0].get("command", "").endswith(" -I -m harness_mem.batch hook"))


def spawn(home):
    kwargs = {"start_new_session": True} if os.name != "nt" else {
        "creationflags": subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP}
    subprocess.Popen([sys.executable, "-I", "-m", "harness_mem.batch", "work"],
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     cwd=home, env={**os.environ, "CODEX_HOME": str(home)}, **kwargs)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    enable = commands.add_parser("enable")
    enable.add_argument("--size", type=int, required=True)
    enable.add_argument("--wait-seconds", type=int, required=True)
    enable.add_argument("--cleanup", action="store_true",
                        help="Clean verified local archives after a completed review")
    enable.add_argument("--model")
    enable.add_argument("--effort")
    for name in ("disable", "status", "retry", "hook", "work"):
        commands.add_parser(name)
    args = parser.parse_args(argv)
    home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").resolve()
    root = home / "harness-mem-batch"
    if args.action == "enable":
        from harness_mem.storage.local_memory_backend import resolve_default_data_dir
        data = resolve_default_data_dir().resolve()
        queue.configure(root, data, args.size, args.wait_seconds, args.model, args.effort, cleanup=args.cleanup)
        update_hooks(home, True)
    if not (root / "queue.sqlite").is_file():
        if args.action == "status":
            print('{"enabled": false}')
        return
    if args.action == "work":
        from harness_mem.native_source_cleanup import _probe_activity_lock

        from .agent import process

        def active(sid):
            return _probe_activity_lock(home / "thread-writer-locks" / f"{sid}.lock") != "inactive"

        queue.work(root, process, active)
        return
    with closing(queue.connect(root)) as db:
        if args.action == "hook":
            if os.environ.get("HARNESS_MEM_BATCH_WORKER") or not queue.settings(db)["enabled"]:
                return
            event = json.load(sys.stdin)
            if event.get("hook_event_name") != "SessionStart" and not queue.enqueue(db, home, event):
                return
        if args.action in ("hook", "retry"):
            with db:
                db.execute("UPDATE events SET state='pending' WHERE state='waiting_archive'")
        if args.action == "disable":
            with db:
                db.execute("UPDATE settings SET enabled=0")
            update_hooks(home, False)
        if args.action == "retry":
            with db:
                db.execute("UPDATE events SET state='pending',error=NULL WHERE state='failed'")
        if args.action != "status" and queue.settings(db)["enabled"] and queue.pending(db):
            spawn(home)
        if args.action != "hook":
            print(json.dumps(queue.status(db), ensure_ascii=False))


if __name__ == "__main__":
    main()
