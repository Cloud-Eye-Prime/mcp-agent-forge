"""wait_s: a refused start can wait in the background instead of bouncing."""
from __future__ import annotations

import asyncio

import pytest

from forge_mcp import admission, jobs

from test_jobs import _argv, _req, _run


def _gate(ok, reason="free RAM 100 MB is under 3000 MB"):
    return {"ok": ok, "overridden": False, "measured": True, "unmeasured": [], "cpu_note": "",
            "reason": "" if ok else reason, "readings": {"ram_free_mb": 100},
            "thresholds": {"min_ram_free_mb": 3000}}


@pytest.fixture()
def clock(monkeypatch):
    """A fake monotonic clock; sleeping advances it and yields to the loop."""
    now = [0.0]

    async def sleep(seconds):
        now[0] += seconds
        await asyncio.sleep(0)

    monkeypatch.setattr(jobs, "_clock", lambda: now[0])
    monkeypatch.setattr(jobs, "_sleep", sleep)
    return now


def _passes_after(monkeypatch, checks):
    """Refuse the first ``checks`` probes, then admit."""
    calls = [0]

    def admit(override=False):
        calls[0] += 1
        return _gate(calls[0] > checks)
    monkeypatch.setattr(admission, "admit", admit)
    return calls


def test_a_zero_wait_is_still_an_immediate_refusal(forge_env, monkeypatch):
    monkeypatch.setattr(admission, "admit", lambda override=False: _gate(False))
    result = _run(jobs.dispatch(_req(forge_env)))
    assert result["success"] is False and result["status"] == "refused_admission"
    assert not jobs.JOBS


def test_wait_s_out_of_range_is_refused(forge_env, healthy):
    for bad in (-1, jobs.MAX_ADMISSION_WAIT + 1):
        result = _run(jobs.dispatch(_req(forge_env, wait_s=bad)))
        assert result["status"] == "refused" and "wait_s" in result["error"]


def test_a_waiting_job_returns_at_once_then_starts_when_the_guard_passes(
        forge_env, fake_claude, clock, monkeypatch):
    _passes_after(monkeypatch, 3)

    async def go():
        started = await jobs.dispatch(_req(forge_env, wait_s=300))
        seen = jobs.job_status(started["job_id"])
        await jobs.wait_for(started["job_id"], 60)
        return started, seen
    started, seen = _run(go())
    assert started["status"] == "waiting_admission" and started["wait_s"] == 300
    assert seen["status"] == "waiting_admission" and seen["readings"] == {"ram_free_mb": 100}
    assert jobs.JOBS[started["job_id"]]["status"] == "completed"
    assert len(_argv(fake_claude)) == 1


def test_the_deadline_wins_and_nothing_is_started(forge_env, fake_claude, clock, monkeypatch):
    monkeypatch.setattr(admission, "admit", lambda override=False: _gate(False))

    async def go():
        started = await jobs.dispatch(_req(forge_env, wait_s=100))
        await jobs.wait_for(started["job_id"], 60)
        return started
    started = _run(go())
    job = jobs.JOBS[started["job_id"]]
    assert job["status"] == "refused_admission" and "100 s" in job["stderr"]
    assert job["waited_s"] == 100 and not fake_claude.exists()


def test_a_cancelled_wait_is_finalized(forge_env, fake_claude, monkeypatch):
    monkeypatch.setattr(admission, "admit", lambda override=False: _gate(False))

    async def go():
        started = await jobs.dispatch(_req(forge_env, wait_s=600))
        await asyncio.sleep(0)
        jobs.JOBS[started["job_id"]]["task"].cancel()
        await asyncio.gather(jobs.JOBS[started["job_id"]]["task"], return_exceptions=True)
        return started
    started = _run(go())
    job = jobs.JOBS[started["job_id"]]
    assert job["status"] == "cancelled" and job["end_time"] is not None


def test_shutdown_abandons_waiting_jobs(forge_env, fake_claude, monkeypatch):
    monkeypatch.setattr(admission, "admit", lambda override=False: _gate(False))

    async def go():
        started = await jobs.dispatch(_req(forge_env, wait_s=600))
        await asyncio.sleep(0)
        await jobs.abandon_waiting()
        return started
    started = _run(go())
    assert jobs.JOBS[started["job_id"]]["status"] == "abandoned_waiting"
    assert jobs.list_jobs()["waiting"] == 0


def test_a_thread_with_a_waiting_turn_cannot_be_resumed(forge_env, fake_claude, monkeypatch):
    monkeypatch.setattr(admission, "admit", lambda override=False: _gate(False))

    async def go():
        started = await jobs.dispatch(_req(forge_env, multi_turn=True, wait_s=600))
        refused = await jobs.resume(started["job_id"], "go on with the next phase of the work")
        await jobs.abandon_waiting()
        return started, refused
    started, refused = _run(go())
    assert refused["success"] is False and refused["status"] == "refused_resume_busy"
    assert "waiting for admission" in refused["error"]


def test_a_job_that_never_started_cannot_be_resumed(forge_env, fake_claude, clock, monkeypatch):
    monkeypatch.setattr(admission, "admit", lambda override=False: _gate(False))

    async def go():
        started = await jobs.dispatch(_req(forge_env, multi_turn=True, wait_s=60))
        await jobs.wait_for(started["job_id"], 60)
        return started, await jobs.resume(started["job_id"], "go on with the next phase of the work")
    started, refused = _run(go())
    assert refused["status"] == "refused_resume_not_started"
    assert not fake_claude.exists()

