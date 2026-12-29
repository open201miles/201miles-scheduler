"""The `countdown` command: start, show, list, pause, resume and stop."""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from datetime import datetime, timezone
from typing import Any

from . import countdown
from .store import SchedulerStore


def add_parser(commands: Any) -> None:
    root = commands.add_parser("countdown", help="shared countdowns, see docs/countdown.md")
    actions = root.add_subparsers(dest="action", required=True)
    start = actions.add_parser("start")
    start.add_argument("name")
    start.add_argument("duration", help="for example 90s, 5m, 1h30m or 5:00")
    start.add_argument("--owner", default="", help="session the countdown belongs to")
    start.add_argument("--after", metavar="JSON",
                       help="argv array to run at the end; needs a running scheduler, cannot be paused")
    for name in ("pause", "resume", "stop"):
        actions.add_parser(name).add_argument("id")
    show = actions.add_parser("show", help=f"one countdown, by default the one in {countdown.ID_VARIABLE}")
    show.add_argument("id", nargs="?")
    show.add_argument("--json", action="store_true")
    actions.add_parser("list").add_argument("--json", action="store_true")


def run(args: argparse.Namespace) -> int:
    if hasattr(sys.stdout, "reconfigure"):  # A name another program wrote must not break a cp1252 pipe.
        sys.stdout.reconfigure(errors="replace")
    try:
        return _run(args)
    except (OSError, ValueError, sqlite3.Error) as error:
        print(f"countdown: {error}", file=sys.stderr)
        return 2


def _run(args: argparse.Namespace) -> int:
    if args.action == "start":
        argv = _after(args.after)
        item = countdown.start(args.name, countdown.parse_duration(args.duration),
                               owner=args.owner, fixed=argv is not None)
        if argv is not None:
            try:
                store = SchedulerStore(args.db)
                store.init()
                store.add_job(_job(item.id), {"kind": "once", "at": item.ends_at}, "command", {"argv": argv})
            except BaseException:
                countdown.stop(item.id, force=True)
                raise
        print(item.id)
    elif args.action == "stop":
        # Only the scheduler that holds the follow-up command may end such a countdown.
        follow_up = _follow_up(args)
        if follow_up is not None:
            follow_up.set_enabled(_job(args.id), False)
            if countdown.load(args.id).state(datetime.now(timezone.utc)) == "expired":
                print("countdown: the end was reached; a command that has already started keeps running",
                      file=sys.stderr)
        countdown.stop(args.id, force=follow_up is not None)
        print(args.id)
    elif args.action in {"pause", "resume"}:
        _show([(countdown.pause if args.action == "pause" else countdown.resume)(args.id)], False)
    elif args.action == "show":
        ident = args.id or os.environ.get(countdown.ID_VARIABLE)
        if not ident:
            raise countdown.CountdownError(f"no id given and {countdown.ID_VARIABLE} is not set")
        _show([countdown.load(ident)], args.json)
    else:
        _show(countdown.list_countdowns(), args.json)
    return 0


def _job(ident: str) -> str:
    return f"countdown.{ident}"


def _after(value: str | None) -> list[str] | None:
    if value is None:
        return None
    argv = json.loads(value)
    if not isinstance(argv, list) or not argv or not all(isinstance(part, str) for part in argv):
        raise countdown.CountdownError("--after needs a JSON array of strings, for example '[\"python\", \"x.py\"]'")
    return argv


def _follow_up(args: argparse.Namespace) -> SchedulerStore | None:
    if not args.db.is_file():
        return None
    store = SchedulerStore(args.db)
    return store if any(job["id"] == _job(args.id) for job in store.list_jobs()) else None


def _show(items: list[countdown.Countdown], as_json: bool) -> None:
    rows = [countdown.describe(item) for item in items]
    if as_json:
        print(json.dumps(rows, ensure_ascii=True, indent=2))
        return
    for row in rows:
        owner = f"  ({row['owner']})" if row["owner"] else ""
        print(f"{row['id']}  {row['clock']}  {row['state']}  {row['name']}{owner}")
