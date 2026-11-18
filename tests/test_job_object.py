"""Job Object guard: fakes drive the logic everywhere; one real tree-kill runs on Windows."""
from __future__ import annotations

import asyncio
import subprocess
import sys
import time

import pytest

from forge_mcp import job_object as J
from forge_mcp import runner


class FakeApi:
    """Records calls; ``alive`` is what the job reports at the end."""

    def __init__(self, alive=None, fail_on=None, mb=None):
        self.calls = []
        self.alive = list(alive or [])
        self.fail_on = fail_on
        self.mb = mb or {}

    def _maybe_fail(self, name):
        if self.fail_on == name:
            raise OSError("%s boom" % name)

    def create_job(self):
        self.calls.append("create")
        self._maybe_fail("create_job")
        return 77

    def set_kill_on_close(self, job):
        self.calls.append("kill_on_close")
        self._maybe_fail("set_kill_on_close")

    def assign(self, job, pid):
        self.calls.append(("assign", pid))
        self._maybe_fail("assign")

    def pids(self, job):
        self.calls.append("pids")
        self._maybe_fail("pids")
        return list(self.alive)

    def rss_mb(self, pid):
        return self.mb.get(pid)

    def terminate(self, job):
        self.calls.append("terminate")
        self._maybe_fail("terminate")

    def close(self, job):
        self.calls.append("close")


def test_open_arms_kill_on_close_then_assigns():
    api = FakeApi()
    assert J.JobObject.open(1234, api=api) is not None
    assert api.calls == ["create", "kill_on_close", ("assign", 1234)]


def test_open_failure_is_a_noop_and_closes_the_handle(tmp_path):
    log = tmp_path / "job.log"
    api = FakeApi(fail_on="assign")
    assert J.JobObject.open(5, log_path=str(log), api=api) is None
    assert "close" in api.calls
    assert "not armed" in log.read_text()


def test_create_failure_does_not_try_to_close():
    api = FakeApi(fail_on="create_job")
    assert J.JobObject.open(5, api=api) is None
    assert "close" not in api.calls


def test_not_windows_is_a_noop(monkeypatch):
    monkeypatch.setattr(J, "IS_WINDOWS", False)
    assert J.JobObject.open(5) is None


def test_survivors_are_logged_by_pid_and_mb_then_job_terminated(tmp_path):
    log = tmp_path / "job.log"
    api = FakeApi(alive=[10, 11], mb={10: 120.4, 11: 80.0})
    job = J.JobObject.open(10, api=api)
    assert job.reap(str(log)) == [(10, 120.4), (11, 80.0)]
    text = log.read_text()
    assert "killing 2 leftover process(es), 200 MB" in text
    assert "pid 10 (120 MB)" in text and "pid 11 (80 MB)" in text
    assert api.calls[-2:] == ["terminate", "close"]


def test_unreadable_memory_is_logged_as_unknown(tmp_path):
    log = tmp_path / "job.log"
    job = J.JobObject.open(1, api=FakeApi(alive=[9]))
    assert job.reap(str(log)) == [(9, None)]
    assert "pid 9 (? MB)" in log.read_text()


def test_clean_end_still_terminates_and_says_so(tmp_path):
    log = tmp_path / "job.log"
    api = FakeApi(alive=[])
    job = J.JobObject.open(1, api=api)
    assert job.reap(str(log)) == []
    assert "ended clean" in log.read_text()
    assert "terminate" in api.calls


def test_reap_is_idempotent():
    api = FakeApi(alive=[3])
    job = J.JobObject.open(3, api=api)
    job.reap()
    assert job.reap() == []
    assert api.calls.count("terminate") == 1


def test_terminate_failure_never_raises_and_handle_is_closed():
    api = FakeApi(alive=[3], fail_on="terminate")
    J.JobObject.open(3, api=api).reap()
    assert api.calls[-1] == "close"


def test_list_failure_still_terminates():
    api = FakeApi(fail_on="pids")
    assert J.JobObject.open(3, api=api).reap() == []
    assert "terminate" in api.calls


_PARENT = (
    "import subprocess,sys\n"
    "c = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'])\n"
    "print(c.pid, flush=True)\n"
)


def _alive(pid: int) -> bool:
    out = subprocess.run(["tasklist", "/FI", "PID eq %d" % pid, "/NH"],
                         capture_output=True, text=True).stdout
    return str(pid) in out


@pytest.mark.skipif(sys.platform != "win32", reason="Windows Job Objects only")
def test_a_backgrounded_child_dies_when_the_job_ends_and_is_logged(tmp_path):
    src = tmp_path / "parent.py"
    log = tmp_path / "job.log"
    src.write_text(_PARENT)
    res = asyncio.run(runner.run_agent([sys.executable, str(src)], cwd=str(tmp_path), timeout=60,
                                       log_path=str(log), use_job_object=True))
    child = int(str(res["stdout"]).split()[0])
    deadline = time.time() + 5
    while _alive(child) and time.time() < deadline:
        time.sleep(0.2)
    alive = _alive(child)
    if alive:
        subprocess.run(["taskkill", "/F", "/PID", str(child)], capture_output=True)
    assert not alive, "orphan survived the job"
    assert child in [p for p, _ in res.get("job_killed", [])]
    assert "pid %d" % child in log.read_text()
