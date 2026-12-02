"""One real run of a chain, with one set of values, at a time.

The rules pinned here, each with its mirror:

- The lock is taken before the first pipeline starts and records the process, computer, user and
  start time in UTC; it is gone when the run ends, whether the run finished, a pipeline failed or
  the run was interrupted.
- A lock held by a live process on this computer refuses the run by name, saying who and since when,
  and nothing runs; the same chain with other values runs alongside.
- A lock whose process has gone, on this computer, is cleared, the run goes on and says so; one
  from another computer is refused even when a process of that number is gone here, saying how to
  remove it.
- A lock that cannot be read is refused, not cleared.
- The lock's name follows the chain and its values, not the order they were given in.
- On Windows, whether a process is alive is never asked with os.kill; when it cannot be told, the
  lock is kept and the run refused.
- The viewer's run goes through the same lock and shows the refusal.
"""

import json
import os
import socket
import subprocess
import sys
import threading
from collections.abc import Callable
from concurrent.futures import Executor, Future, ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest

from dantron_etl.chains import ChainAlreadyRunning, chain_runs, load_chain, run_chain
from dantron_etl.chains import run_lock
from dantron_etl.chains.run_lock import lock_path, process_alive
from dantron_etl.viewer import chain_web


def threads(size: int) -> Executor:
    return ThreadPoolExecutor(size)


def the_lock(chain_project: Any, **values: str) -> Path:
    plan = load_chain(chain_project.root, "month_end", values or None)
    return lock_path(plan.project.runs_folder / "month_end.chain", "month_end", plan.values)


def plant(path: Path, **fields: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    record = {"chain": "month_end", "pid": os.getpid(), "host": socket.gethostname(), "user": "someone",
              "started": "2026-11-30T23:00:00Z", "token": "planted", **fields}
    path.write_text(json.dumps(record), encoding="utf8")


def run(chain_project: Any, executor: Callable[[int], Executor] = threads, **values: str) -> Any:
    lines: list[str] = []
    plan = load_chain(chain_project.root, "month_end", values or None)
    result = run_chain(chain_project.root, "month_end", confirm_digest=plan.digest, parameters=values or None,
                       executor=executor, echo_steps=False, report=lines.append)
    return result, lines


def gone_pid() -> int:
    finished = subprocess.Popen([sys.executable, "-c", "pass"])
    finished.wait()
    return finished.pid


def nothing_ran(chain_project: Any) -> None:
    assert chain_runs(chain_project.project(), "month_end") == ()
    assert not list((chain_project.root / "reports").glob("*.csv"))


class TestTakenAndLetGo:
    def test_it_is_held_while_the_pipelines_run_and_records_who_and_when(self, chain_project: Any) -> None:
        chain_project.month_end()
        path, seen = the_lock(chain_project), []

        class Watching(ThreadPoolExecutor):
            def submit(self, fn: Callable[..., Any], /, *args: Any, **kwargs: Any) -> Future[Any]:
                seen.append(json.loads(path.read_text(encoding="utf8")))
                return super().submit(fn, *args, **kwargs)

        result, _ = run(chain_project, executor=lambda size: Watching(size))
        assert result.outcome == "finished" and len(seen) == 5
        first = seen[0]
        assert (first["pid"], first["host"], first["chain"]) == (os.getpid(), socket.gethostname(), "month_end")
        assert first["user"] and first["started"].endswith("Z") and len(first["started"]) == 20

    def test_it_is_gone_after_a_finished_run_and_the_next_run_goes(self, chain_project: Any) -> None:
        chain_project.month_end()
        assert run(chain_project)[0].outcome == "finished"
        assert not the_lock(chain_project).exists()
        assert run(chain_project)[0].outcome == "finished"

    def test_it_is_gone_after_a_failed_run(self, chain_project: Any) -> None:
        chain_project.month_end()
        (chain_project.root / "stage").mkdir(exist_ok=True)
        chain_project.copy("revenue", ["no/such.csv"], "reports/r.csv")
        assert run(chain_project)[0].outcome == "failed"
        assert not the_lock(chain_project).exists()

    def test_it_is_gone_after_an_interrupted_run(self, chain_project: Any) -> None:
        chain_project.month_end()

        class Breaking(ThreadPoolExecutor):
            def submit(self, fn: Callable[..., Any], /, *args: Any, **kwargs: Any) -> Future[Any]:
                raise KeyboardInterrupt

        with pytest.raises(KeyboardInterrupt):
            run(chain_project, executor=lambda size: Breaking(size))
        assert not the_lock(chain_project).exists()

    def test_a_run_does_not_remove_a_lock_it_did_not_take(self, chain_project: Any) -> None:
        chain_project.month_end()
        path = the_lock(chain_project)
        path.parent.mkdir(parents=True)
        holder = run_lock.take_lock(path, "month_end", lambda line: None)
        plant(path, token="someone else's")
        holder.release()
        assert path.exists()


class TestRefused:
    def test_a_live_lock_on_this_computer_refuses_by_name_and_nothing_runs(self, chain_project: Any) -> None:
        chain_project.month_end()
        plant(the_lock(chain_project))
        with pytest.raises(ChainAlreadyRunning) as caught:
            run(chain_project)
        message = str(caught.value)
        assert "already running" in message and "someone" in message and socket.gethostname() in message
        assert "2026-11-30T23:00:00Z UTC" in message and f"process {os.getpid()}" in message
        nothing_ran(chain_project)

    def test_other_values_run_alongside(self, chain_project: Any) -> None:
        chain_project.month_end()
        plant(the_lock(chain_project))
        assert the_lock(chain_project, period="2026-12") != the_lock(chain_project)
        assert run(chain_project, period="2026-12")[0].outcome == "finished"
        assert the_lock(chain_project).exists()

    def test_a_lock_from_another_computer_is_refused_with_how_to_remove_it(self, chain_project: Any) -> None:
        chain_project.month_end()
        path = the_lock(chain_project)
        plant(path, host="another-computer", pid=gone_pid())
        with pytest.raises(ChainAlreadyRunning) as caught:
            run(chain_project)
        assert "another computer" in str(caught.value) and f"delete {path}" in str(caught.value)
        assert path.exists()
        nothing_ran(chain_project)

    @pytest.mark.parametrize("text", ["", "{half", "[1, 2]"])
    def test_a_lock_that_cannot_be_read_is_refused_not_cleared(self, chain_project: Any, text: str) -> None:
        chain_project.month_end()
        path = the_lock(chain_project)
        path.parent.mkdir(parents=True)
        path.write_text(text, encoding="utf8")
        with pytest.raises(ChainAlreadyRunning, match="cannot be read"):
            run(chain_project)
        assert path.read_text(encoding="utf8") == text


class TestALockLeftBehind:
    def test_one_whose_process_has_gone_here_is_cleared_and_the_run_says_so(self, chain_project: Any) -> None:
        chain_project.month_end()
        path = the_lock(chain_project)
        dead = gone_pid()
        plant(path, pid=dead)
        result, lines = run(chain_project)
        assert result.outcome == "finished"
        assert any(line.startswith("Cleared the lock") and f"process {dead}" in line for line in lines)
        assert not path.exists()


class TestTheName:
    def test_it_follows_the_values_not_their_order(self, tmp_path: Path) -> None:
        one = lock_path(tmp_path, "c", {"a": "1", "b": "2"})
        assert one == lock_path(tmp_path, "c", {"b": "2", "a": "1"})
        assert one != lock_path(tmp_path, "c", {"a": "1", "b": "3"})
        assert one.name.startswith("c-") and one.suffix == ".lock"


class TestWhetherAProcessIsAlive:
    def test_on_this_system_a_live_process_is_alive_and_a_gone_one_is_not(self) -> None:
        assert process_alive(os.getpid()) is True
        assert process_alive(gone_pid()) is False

    def test_on_windows_os_kill_is_never_called(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def kill(*_: Any) -> None:
            raise AssertionError("os.kill was called; on Windows signal 0 stops the process")

        monkeypatch.setattr(run_lock, "ON_WINDOWS", True)
        monkeypatch.setattr(run_lock.os, "kill", kill)
        monkeypatch.setattr(run_lock, "_windows_process_alive", lambda pid: None)
        assert process_alive(12345) is None

    def test_when_it_cannot_be_told_the_lock_is_kept_and_the_run_refused(
        self, chain_project: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        chain_project.month_end()
        path = the_lock(chain_project)
        plant(path, pid=gone_pid())
        monkeypatch.setattr(run_lock, "ON_WINDOWS", True)
        monkeypatch.setattr(run_lock, "_windows_process_alive", lambda pid: None)
        with pytest.raises(ChainAlreadyRunning):
            run(chain_project)
        assert path.exists()


def test_the_viewers_run_goes_through_the_same_lock(chain_project: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    chain_project.month_end()
    plant(the_lock(chain_project))
    plan = load_chain(chain_project.root, "month_end")
    released: list[str] = []

    class State:
        lock = threading.Lock()

        def release(self, by: str) -> None:
            released.append(by)

    record: dict[str, Any] = {"state": "running", "lines": [], "message": None}
    chain_web._work(State(), chain_project.project(), "month_end", {}, plan.digest, record, "chain 'month_end'")
    assert record["state"] == "refused" and "already running" in record["message"]
    assert released == ["chain 'month_end'"]
    nothing_ran(chain_project)
