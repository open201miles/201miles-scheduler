# Countdowns: remaining time as a small file

A model that does the work should know how much time it has left. A countdown is one small JSON
file with an end time. Any program can read it, in any language, and no service has to run:
remaining time is always the end time minus now.

## Where

- Folder: `COUNTDOWN_DIR`, which must be an absolute path. A relative path is an error. If the
  variable is empty or not set, the folder is `.countdowns` in the home folder.
- File: `<id>.json`. An id has 1 to 64 characters from `a-z`, `0-9` and `-` and does not start
  with `-`. Check the id before building a path from it.

One file per countdown, not one shared list: programs that write at the same time cannot
overwrite each other's entries, and no lock is needed.

## Format `countdown.v1`

One JSON object in UTF-8 without a byte order mark. Invalid UTF-8 makes the file unreadable.

```json
{"schema": "countdown.v1", "id": "5f0c9a1be2d34476", "name": "review", "owner": "session 7",
 "fixed": false, "ends_at": "2026-12-29T15:00:00.000Z", "remaining_ms": null}
```

| Field | Meaning |
|---|---|
| `name` | What it is for, 1 to 200 characters (Unicode code points), one line |
| `owner` | Session it belongs to, may be empty, same limits |
| `fixed` | `true`: the end cannot be moved. Others must not pause, resume or stop it |
| `ends_at` | End in UTC with milliseconds and `Z`, years 2000 to 2999; `null` while paused |
| `remaining_ms` | Time left while paused, a whole number from 0 to 31622400000 (366 days); otherwise `null` |

All fields must be present. Exactly one of `ends_at` and `remaining_ms` is not `null`. Write
`remaining_ms` without a point or exponent; `5000.0` and `5e3` still count as 5000 when read,
because many JSON parsers cannot tell them apart. The text fields contain no control characters,
line separators or lone surrogates. Ignore unknown fields. Treat a file with any other deviation,
or with more than 4096 bytes, as unreadable and never guess. A file name that does not match `id`
counts as unreadable too.

Write to a temporary file in the same folder and then replace the target, so that nobody reads
half a file. On Windows, opening, replacing or deleting can fail for a moment while another program
uses the file. Try again at short random intervals, for a few seconds when writing and only briefly
when reading.

## States

| State | When | Time left |
|---|---|---|
| `running` | `ends_at` is later than now | `ends_at` minus now |
| `expired` | `ends_at` is now or earlier | 0 |
| `paused` | `ends_at` is `null`, also with 0 left | `remaining_ms` |

Time left is shown rounded down as `m:ss` or `h:mm:ss`.

- Pause only a running countdown: set `remaining_ms` to the time left and `ends_at` to `null`. If
  more than 366 days are left, refuse and leave the file alone.
- Resume only a paused one: set `ends_at` to now plus `remaining_ms` and `remaining_ms` to `null`.
- Unknown fields may be lost when a file is rewritten.
- Whoever starts a countdown removes it. `start` also deletes readable countdowns whose `ends_at`
  is more than one day ago. Paused and unreadable files stay.

Shared test cases are in [`tests/fixtures/countdown-cases.json`](../tests/fixtures/countdown-cases.json).
Every implementation should pass them. `file` is the file content, `now` the time of reading.

## Which countdown is mine?

`COUNTDOWN_ID` holds the id for the program that was started with the countdown and for its
children. Show only this one, not everything in the folder.

## In the scheduler

- `command`, `subprocess` and `marblerun` jobs get a fixed countdown over their `timeout_seconds`,
  and `COUNTDOWN_ID` in their environment. It disappears when the run ends. If the file cannot
  be written, the run goes on without one. `coma` jobs and custom executors do not get one.
- On the command line:

```text
ellmos-scheduler countdown start review 20m --owner "session 7"
ellmos-scheduler countdown show            # the one in COUNTDOWN_ID
ellmos-scheduler countdown list --json
ellmos-scheduler countdown pause|resume|stop <id>
ellmos-scheduler countdown start build 5m --after '["python", "report.py"]'
```

`--after` adds a one-shot job that runs the command at the end. It needs a running scheduler on
the same database, and such a countdown is fixed. `countdown stop` with that database cancels both
before the end. A command that has already started keeps running; `stop` then says so.
