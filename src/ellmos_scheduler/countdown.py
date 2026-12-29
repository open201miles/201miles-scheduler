"""Countdowns shared with other tools as one small JSON file each.

The file format and its test cases are described in docs/countdown.md. No service runs:
remaining time is always the stored end time minus now.
"""
from __future__ import annotations

import contextlib
import json
import os
import random
import re
import secrets
import time
from collections.abc import Callable, Iterator, Mapping
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import TypeVar

T = TypeVar("T")
SCHEMA = "countdown.v1"
DIR_VARIABLE = "COUNTDOWN_DIR"
ID_VARIABLE = "COUNTDOWN_ID"
MAX_FILE_BYTES = 4096
MAX_MS = 366 * 24 * 60 * 60 * 1000
KEEP_EXPIRED = timedelta(days=1)
READ_PATIENCE = 0.3  # seconds; a file that stays locked must not hold up whoever only looks
WRITE_PATIENCE = 3.0

UTC = timezone.utc
_ID = re.compile(r"[a-z0-9][a-z0-9-]{0,63}")
_INSTANT = re.compile(r"2[0-9]{3}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\.[0-9]{3}Z")
_DURATION = re.compile(r"(?:([0-9]{1,9})h)?(?:([0-9]{1,9})m)?(?:([0-9]{1,9})s?)?")
_CLOCK = re.compile(r"[0-9]{1,9}(?::[0-5][0-9]){1,2}")
_UNPRINTABLE = re.compile("[\\x00-\\x1f\\x7f-\\x9f\\u2028\\u2029\\ud800-\\udfff]")


class CountdownError(ValueError):
    """The countdown does not exist, is malformed, or does not allow the change."""


@dataclass(frozen=True)
class Countdown:
    id: str
    name: str
    owner: str
    fixed: bool
    ends_at: str | None
    remaining_ms: int | None

    def left_ms(self, now: datetime) -> int:
        if self.ends_at is None:
            return self.remaining_ms or 0
        return max(0, _milliseconds(_parse_instant(self.ends_at) - now))

    def state(self, now: datetime) -> str:
        if self.ends_at is None:
            return "paused"
        return "running" if self.left_ms(now) > 0 else "expired"


def directory(environ: Mapping[str, str] | None = None) -> Path:
    configured = (os.environ if environ is None else environ).get(DIR_VARIABLE)
    if not configured:
        return Path.home() / ".countdowns"
    if not Path(configured).is_absolute():  # It would mean another folder in every program.
        raise CountdownError(f"{DIR_VARIABLE} must be an absolute path")
    return Path(configured)


def clock(milliseconds: int) -> str:
    """Remaining time as m:ss or h:mm:ss, rounded down so it never promises too much."""
    minutes, seconds = divmod(milliseconds // 1000, 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours}:{minutes:02d}:{seconds:02d}" if hours else f"{minutes}:{seconds:02d}"


def parse_duration(text: str) -> int:
    """Milliseconds from 90, 90s, 5m, 1h30m, 5:00 or 1:30:00."""
    value = text.strip(" \t\r\n").lower()
    if _CLOCK.fullmatch(value):
        seconds = 0
        for part in value.split(":"):
            seconds = seconds * 60 + int(part)
    elif value and (match := _DURATION.fullmatch(value)):
        hours, minutes, rest = (int(part or 0) for part in match.groups())
        seconds = hours * 3600 + minutes * 60 + rest
    else:
        raise CountdownError(f"unknown duration: {text!r}; use for example 90s, 5m, 1h30m or 5:00")
    return _checked_ms(seconds * 1000)


def decode(raw: bytes) -> Countdown:
    """Read one file strictly; unknown extra fields are ignored."""
    if len(raw) > MAX_FILE_BYTES:
        raise CountdownError("countdown file is too large")
    try:
        data = json.loads(raw.decode("utf-8"), parse_constant=_no_constant)
    except (UnicodeDecodeError, ValueError, RecursionError) as error:
        raise CountdownError("countdown file is not valid JSON") from error
    if not isinstance(data, dict) or data.get("schema") != SCHEMA:
        raise CountdownError(f"countdown file is not {SCHEMA}")
    ident, name, owner = data.get("id"), data.get("name"), data.get("owner")
    if not isinstance(ident, str) or not _ID.fullmatch(ident):
        raise CountdownError("countdown id is invalid")
    if not _is_label(name) or not name or not _is_label(owner) or type(data.get("fixed")) is not bool:
        raise CountdownError("countdown name, owner or fixed is invalid")
    if "ends_at" not in data or "remaining_ms" not in data:
        raise CountdownError("ends_at and remaining_ms must both be present")
    ends_at, remaining = data["ends_at"], data["remaining_ms"]
    if (ends_at is None) == (remaining is None):
        raise CountdownError("countdown needs either ends_at or remaining_ms")
    if ends_at is not None:
        _parse_instant(ends_at)
    else:
        if type(remaining) is float and remaining.is_integer():  # JSON has one number type: 5000.0 is 5000
            remaining = int(remaining)
        if type(remaining) is not int or not 0 <= remaining <= MAX_MS:
            raise CountdownError("remaining_ms is invalid")
    return Countdown(ident, name, owner, data["fixed"], ends_at, remaining)


def start(name: str, duration_ms: int, *, owner: str = "", fixed: bool = False,
          folder: Path | None = None, now: datetime | None = None) -> Countdown:
    folder, now = folder or directory(), now or datetime.now(UTC)
    if not _is_label(name) or not name or not _is_label(owner):
        raise CountdownError("name and owner must be one line of at most 200 characters; name must not be empty")
    _remove_old(folder, now)
    created = Countdown(secrets.token_hex(8), name, owner, fixed,
                        _instant(now + timedelta(milliseconds=_checked_ms(duration_ms))), None)
    _write(folder, created)
    return created


def load(ident: str, *, folder: Path | None = None) -> Countdown:
    path = _path(folder or directory(), ident)
    try:
        with _retry(READ_PATIENCE, lambda: path.open("rb")) as stream:
            found = decode(stream.read(MAX_FILE_BYTES + 1))
    except FileNotFoundError:
        raise CountdownError(f"no countdown {ident!r}") from None
    if found.id != ident:
        raise CountdownError("countdown id does not match its file name")
    return found


def list_countdowns(*, folder: Path | None = None) -> list[Countdown]:
    """All readable countdowns, soonest end first and paused ones last."""
    folder = folder or directory()
    found = []
    for path in _files(folder):
        with contextlib.suppress(CountdownError, OSError):
            found.append(load(path.stem, folder=folder))
    return sorted(found, key=lambda item: (item.ends_at is None, item.ends_at or "", item.id))


def pause(ident: str, *, folder: Path | None = None, now: datetime | None = None) -> Countdown:
    folder, now = folder or directory(), now or datetime.now(UTC)
    current = _changeable(ident, folder)
    if current.state(now) != "running":
        raise CountdownError(f"countdown {ident!r} is {current.state(now)}")
    if current.left_ms(now) > MAX_MS:  # Only another program can have written it.
        raise CountdownError(f"countdown {ident!r} ends in more than 366 days and cannot be paused")
    changed = replace(current, ends_at=None, remaining_ms=current.left_ms(now))
    _write(folder, changed)
    return changed


def resume(ident: str, *, folder: Path | None = None, now: datetime | None = None) -> Countdown:
    folder, now = folder or directory(), now or datetime.now(UTC)
    current = _changeable(ident, folder)
    if current.remaining_ms is None:
        raise CountdownError(f"countdown {ident!r} is {current.state(now)}")
    changed = replace(current, ends_at=_instant(now + timedelta(milliseconds=current.remaining_ms)),
                      remaining_ms=None)
    _write(folder, changed)
    return changed


def stop(ident: str, *, folder: Path | None = None, force: bool = False) -> None:
    """Remove a countdown; `force` is for whoever started a fixed one."""
    folder = folder or directory()
    if force:
        load(ident, folder=folder)
    else:
        _changeable(ident, folder)
    _retry(WRITE_PATIENCE, lambda: _path(folder, ident).unlink(missing_ok=True))


@contextlib.contextmanager
def for_run(name: str, seconds: float, env: dict[str, str]) -> Iterator[None]:
    """Show a started program its hard deadline through `env` while it runs.

    A countdown is only information: if its file cannot be written, the run goes on without one.
    """
    env.pop(ID_VARIABLE, None)  # An inherited id belongs to the scheduler's own caller.
    folder = created = None
    try:
        folder = directory(env)
        created = start(name, int(seconds * 1000), owner="scheduler", fixed=True, folder=folder)
        env[ID_VARIABLE] = created.id
    except (OSError, ValueError, OverflowError, RuntimeError):
        pass
    try:
        yield
    finally:
        if created is not None:
            with contextlib.suppress(OSError, CountdownError):
                stop(created.id, folder=folder, force=True)


def describe(item: Countdown, now: datetime | None = None) -> dict[str, object]:
    now = now or datetime.now(UTC)
    return {**asdict(item), "state": item.state(now), "left_ms": item.left_ms(now),
            "clock": clock(item.left_ms(now))}


def _is_label(value: object) -> bool:
    return isinstance(value, str) and len(value) <= 200 and not _UNPRINTABLE.search(value)


def _no_constant(value: str) -> None:
    raise ValueError(f"{value} is not JSON")


def _checked_ms(value: int) -> int:
    if not 0 < value <= MAX_MS:
        raise CountdownError("duration must be longer than zero and at most 366 days")
    return value


def _milliseconds(value: timedelta) -> int:
    return value // timedelta(milliseconds=1)


def _instant(value: datetime) -> str:
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.") + f"{value.microsecond // 1000:03d}Z"


def _parse_instant(value: object) -> datetime:
    if not isinstance(value, str) or not _INSTANT.fullmatch(value):
        raise CountdownError("ends_at must look like 2026-12-29T15:04:05.678Z")
    try:
        return datetime.strptime(value, "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=UTC)
    except ValueError as error:
        raise CountdownError("ends_at is not a real point in time") from error


def _path(folder: Path, ident: str) -> Path:
    if not _ID.fullmatch(ident):
        raise CountdownError(f"invalid countdown id: {ident!r}")
    return folder / f"{ident}.json"


def _files(folder: Path) -> list[Path]:
    try:
        return [path for path in folder.iterdir() if path.suffix == ".json" and _ID.fullmatch(path.stem)]
    except (FileNotFoundError, NotADirectoryError):
        return []


def _changeable(ident: str, folder: Path) -> Countdown:
    current = load(ident, folder=folder)
    if current.fixed:
        raise CountdownError(f"countdown {ident!r} is fixed: it shows a limit that ends anyway")
    return current


def _retry(patience: float, change: Callable[[], T]) -> T:
    """Windows refuses for a moment to open, replace or delete a file another program is using."""
    give_up = time.monotonic() + patience
    while True:
        try:
            return change()
        except PermissionError:
            if time.monotonic() > give_up:
                raise
            # Short random pauses find a gap between readers; fixed ones can keep meeting the same reader.
            time.sleep(random.uniform(0.002, 0.022))


def _write(folder: Path, item: Countdown) -> None:
    """Replace the file in one step, so a reader never sees half of it."""
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    # Not tempfile.mkstemp: on Windows before Python 3.13 it retries practically forever in a read-only folder.
    temporary = folder / f".{secrets.token_hex(8)}.tmp"
    handle = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(handle, "w", encoding="utf-8", newline="\n") as stream:
            json.dump({"schema": SCHEMA, **asdict(item)}, stream, ensure_ascii=False)
        _retry(WRITE_PATIENCE, lambda: os.replace(temporary, _path(folder, item.id)))
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(temporary)
        raise


def _remove_old(folder: Path, now: datetime) -> None:
    """Drop countdowns whose starter died before it could remove them."""
    for path in _files(folder):
        with contextlib.suppress(CountdownError, OSError):
            item = load(path.stem, folder=folder)
            if item.ends_at is not None and _parse_instant(item.ends_at) + KEEP_EXPIRED < now:
                path.unlink(missing_ok=True)
