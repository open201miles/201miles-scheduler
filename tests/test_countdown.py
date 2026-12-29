import json
import os
import sys
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from ellmos_scheduler import countdown
from ellmos_scheduler.cli import main
from ellmos_scheduler.countdown import CountdownError
from ellmos_scheduler.executors import command_executor
from ellmos_scheduler.service import SchedulerService
from ellmos_scheduler.store import SchedulerStore

CASES = json.loads((Path(__file__).parent / "fixtures" / "countdown-cases.json").read_text(encoding="utf-8"))
NOW = datetime(2026, 12, 29, 14, tzinfo=timezone.utc)
SHOW = ("import json,os,pathlib;d=pathlib.Path(os.environ['COUNTDOWN_DIR']);i=os.environ.get('COUNTDOWN_ID');"
        "print(json.dumps([i,json.loads((d/(i+'.json')).read_text('utf-8')) if i else None]))")


@pytest.fixture(autouse=True)
def folder(tmp_path, monkeypatch):
    path = tmp_path / "countdowns"
    monkeypatch.setenv("COUNTDOWN_DIR", str(path))
    monkeypatch.delenv("COUNTDOWN_ID", raising=False)
    return path


@pytest.mark.parametrize("case", CASES["valid"], ids=lambda case: case["title"])
def test_shared_valid_cases(case):
    now = datetime.fromisoformat(case["now"].replace("Z", "+00:00"))
    shown = countdown.describe(countdown.decode(json.dumps(case["file"]).encode()), now)
    assert {key: shown[key] for key in ("state", "left_ms", "clock")} == {
        key: case[key] for key in ("state", "left_ms", "clock")}


@pytest.mark.parametrize("case", CASES["invalid"], ids=lambda case: case["title"])
def test_shared_invalid_cases(case):
    with pytest.raises(CountdownError):
        countdown.decode(json.dumps(case["file"]).encode())


@pytest.mark.parametrize("raw", [b"", b"{", b"\xff", b" " * 5000, b"[" * 4000, b'{"schema":NaN}'])
def test_damaged_files_are_rejected(raw):
    with pytest.raises(CountdownError):
        countdown.decode(raw)


@pytest.mark.parametrize("text, seconds", [
    ("90", 90), ("90s", 90), ("5m", 300), ("1h30m", 5400), ("1h5", 3605), ("5:00", 300), ("1:30:00", 5400), (" 2H ", 7200)])
def test_duration(text, seconds):
    assert countdown.parse_duration(text) == seconds * 1000


@pytest.mark.parametrize("text", ["", "0", "-5", "5x", "1:75", "5 m", "\u0665m", "h", "999999999h", "1.5h"])
def test_wrong_duration(text):
    with pytest.raises(CountdownError):
        countdown.parse_duration(text)


def test_pause_and_resume_keep_the_remaining_time(folder):
    item = countdown.start("focus", 60_000, now=NOW)
    assert json.loads((folder / f"{item.id}.json").read_text("utf-8"))["ends_at"] == "2026-12-29T14:01:00.000Z"
    paused = countdown.pause(item.id, now=NOW + timedelta(seconds=20))
    assert (paused.remaining_ms, paused.ends_at) == (40_000, None)
    with pytest.raises(CountdownError, match="paused"):
        countdown.pause(item.id, now=NOW)
    # The computer may sleep in between; only the moment of resuming counts.
    resumed = countdown.resume(item.id, now=NOW + timedelta(days=3))
    assert resumed.left_ms(NOW + timedelta(days=3, seconds=10)) == 30_000
    with pytest.raises(CountdownError, match="running"):
        countdown.resume(item.id, now=NOW + timedelta(days=3))
    with pytest.raises(CountdownError, match="expired"):
        countdown.pause(item.id, now=NOW + timedelta(days=4))
    countdown.stop(item.id)
    assert list(folder.iterdir()) == []
    with pytest.raises(CountdownError, match="no countdown"):
        countdown.stop(item.id)


def test_a_fixed_countdown_cannot_be_moved():
    item = countdown.start("limit", 60_000, fixed=True)
    for change in (countdown.pause, countdown.resume, countdown.stop):
        with pytest.raises(CountdownError, match="fixed"):
            change(item.id)
    assert countdown.load(item.id) == item


@pytest.mark.parametrize("ident", ["../secret", "a/b", "C:x", "", "A", "a.json", "a\n"])
def test_an_id_never_leaves_the_folder(ident):
    for change in (countdown.load, countdown.pause, countdown.stop):
        with pytest.raises(CountdownError, match="invalid countdown id"):
            change(ident)


def test_list_skips_foreign_files_and_start_removes_old_ones(folder):
    old = countdown.start("old", 1000, now=NOW - timedelta(days=2))
    paused = countdown.pause(countdown.start("waiting", 9000, now=NOW - timedelta(days=9)).id,
                             now=NOW - timedelta(days=9))
    late = countdown.start("late", 9000, now=NOW)
    soon = countdown.start("soon", 1000, now=NOW)
    (folder / "broken.json").write_text("{", encoding="utf-8")
    (folder / "copy.json").write_bytes((folder / f"{soon.id}.json").read_bytes())
    (folder / "README.txt").write_text("x", encoding="utf-8")
    assert [item.id for item in countdown.list_countdowns()] == [soon.id, late.id, paused.id]
    assert old.id not in {path.stem for path in folder.iterdir()}
    assert (folder / "broken.json").exists()


def test_readers_never_see_half_a_file():
    item = countdown.start("busy", 60_000)
    done, failures = threading.Event(), []

    def read():
        while not done.wait(0.002):
            try:
                countdown.load(item.id)
            except PermissionError:
                pass  # Windows, exactly while the file is replaced
            except CountdownError as error:
                failures.append(error)

    reader = threading.Thread(target=read)
    reader.start()
    try:
        for _ in range(30):
            countdown.pause(item.id)
            countdown.resume(item.id)
    finally:
        done.set()
        reader.join()
    assert failures == []


def test_a_started_program_sees_its_own_deadline(folder, monkeypatch):
    monkeypatch.setenv("COUNTDOWN_ID", "outer")
    before = datetime.now(timezone.utc)
    result = command_executor({"argv": [sys.executable, "-c", SHOW]}, 120)
    assert result.status == "succeeded", result.error
    ident, data = json.loads(result.output)
    item = countdown.decode(json.dumps(data).encode())
    assert ident == item.id != "outer" and item.fixed and item.owner == "scheduler"
    assert 100_000 < item.left_ms(before) <= 121_000
    assert list(folder.iterdir()) == [] and os.environ["COUNTDOWN_ID"] == "outer"


@pytest.mark.parametrize("payload, timeout, status", [
    ({"argv": [sys.executable, "-c", "import time; time.sleep(30)"]}, 1, "timed_out"),
    ({"argv": [sys.executable, "-c", "raise SystemExit(3)"]}, 30, "failed"),
    ({"argv": ["does-not-exist-anywhere"]}, 30, "failed"),
])
def test_the_countdown_ends_with_the_run(folder, payload, timeout, status):
    assert command_executor(payload, timeout).status == status
    assert list(folder.iterdir()) == []


@pytest.mark.parametrize("blocked", ["file", "relative", "too long"])
def test_a_run_does_not_need_its_countdown(tmp_path, monkeypatch, blocked):
    (tmp_path / "file").write_text("x", encoding="utf-8")
    monkeypatch.setenv("COUNTDOWN_DIR", "relative" if blocked == "relative" else str(tmp_path / "file"))
    monkeypatch.setenv("COUNTDOWN_ID", "outer")
    result = command_executor({"argv": [sys.executable, "-c", "import os; print(os.environ.get('COUNTDOWN_ID'))"]},
                              countdown.MAX_MS if blocked == "too long" else 30)
    assert (result.status, result.output.strip()) == ("succeeded", "None")


def test_two_sessions_each_see_only_their_own(folder):
    seen = {}

    def session(name, seconds):
        seen[name] = json.loads(command_executor({"argv": [sys.executable, "-c", SHOW]}, seconds).output)

    threads = [threading.Thread(target=session, args=item) for item in (("a", 60), ("b", 3000))]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    now = datetime.now(timezone.utc)
    left = {name: countdown.decode(json.dumps(data).encode()).left_ms(now) for name, (_, data) in seen.items()}
    assert seen["a"][0] != seen["b"][0] and left["a"] < 61_000 < 2_000_000 < left["b"]


def cli(capsys, tmp_path, *argv):
    code = main(["--db", str(tmp_path / "s.db"), "countdown", *argv])
    captured = capsys.readouterr()
    return code, captured.out.strip(), captured.err.strip()


def test_command_line(capsys, tmp_path, monkeypatch):
    code, ident, _ = cli(capsys, tmp_path, "start", "tea", "5m", "--owner", "kitchen")
    assert code == 0 and not (tmp_path / "s.db").exists()
    (row,) = json.loads(cli(capsys, tmp_path, "list", "--json")[1])
    assert (row["id"], row["name"], row["owner"], row["state"]) == (ident, "tea", "kitchen", "running")
    assert "paused" in cli(capsys, tmp_path, "pause", ident)[1]
    assert "running" in cli(capsys, tmp_path, "resume", ident)[1]
    assert cli(capsys, tmp_path, "show")[0] == 2
    monkeypatch.setenv("COUNTDOWN_ID", ident)
    assert "tea" in cli(capsys, tmp_path, "show")[1]
    assert cli(capsys, tmp_path, "stop", ident) == (0, ident, "")
    assert cli(capsys, tmp_path, "stop", ident)[0] == 2
    assert cli(capsys, tmp_path, "start", "tea", "soon")[0] == 2
    assert not (tmp_path / "s.db").exists()


def test_command_at_the_end(capsys, tmp_path, folder):
    marker = tmp_path / "done.txt"
    argv = json.dumps([sys.executable, "-c", f"open({str(marker)!r}, 'w').write('x')"])
    for wrong in ("[]", '"x"', "[1]", "{"):
        assert cli(capsys, tmp_path, "start", "x", "5m", "--after", wrong)[0] == 2
    assert not folder.exists()

    _, ident, _ = cli(capsys, tmp_path, "start", "build", "5m", "--after", argv)
    assert "fixed" in cli(capsys, tmp_path, "pause", ident)[2]
    _, stopped, _ = cli(capsys, tmp_path, "start", "other", "5m", "--after", argv)
    assert cli(capsys, tmp_path, "stop", stopped)[0] == 0

    service = SchedulerService(SchedulerStore(tmp_path / "s.db"))
    end = countdown._parse_instant(countdown.load(ident).ends_at)
    assert service.tick(now=end - timedelta(milliseconds=1)) == [] and not marker.exists()
    (result,) = service.tick(now=end + timedelta(minutes=1))
    assert (result["job_id"], result["status"]) == (f"countdown.{ident}", "succeeded") and marker.exists()


def test_a_failed_follow_up_leaves_no_countdown(capsys, tmp_path, folder):
    (tmp_path / "s.db").write_text("not a database " * 100, encoding="utf-8")
    with pytest.raises(Exception, match="database"):
        cli(capsys, tmp_path, "start", "x", "5m", "--after", '["x"]')
    assert list(folder.iterdir()) == []
