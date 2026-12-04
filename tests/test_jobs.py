"""Dispatch validation, the worker against a fake Claude CLI, resume, the roster, the report."""
from __future__ import annotations

import asyncio
import json
import os

import pytest

from forge_mcp import jobs, ledger, runner


def _req(env, **kw):
    kw.setdefault("prompt", "add a test")
    kw.setdefault("cwd", str(env["proj"]))
    return jobs.DispatchRequest(**kw)


def _run(coro):
    return asyncio.run(coro)


async def _dispatch_and_wait(req, **kw):
    started = await jobs.dispatch(req, **kw)
    if started.get("success"):
        await jobs.wait_for(started["job_id"], 60)
    return started


async def _resume_and_wait(job_id, prompt, **kw):
    """Resume and wait in ONE event loop: asyncio.run cancels tasks left behind when it returns."""
    result = await jobs.resume(job_id, prompt, **kw)
    if result.get("success"):
        await jobs.wait_for(result["job_id"], 60)
    return result


def _argv(path):
    return [json.loads(line) for line in path.read_text().splitlines()]


# --------------------------------------------------------------------------- validation


@pytest.mark.parametrize("kw, words", [
    ({"agent": "gpt"}, "unknown agent"),
    ({"mode": "yolo"}, "unknown mode"),
    ({"prompt": "   "}, "cannot be empty"),
    ({"timeout": 5}, "outside"),
    ({"timeout": 2400}, "multi_turn=True"),
    ({"effort": "turbo"}, "unknown effort"),
    ({"profile": "nobody"}, "unknown profile"),
    ({"agent": "copilot", "multi_turn": True}, "claude_code only"),
    ({"agent": "opencode", "profile": "default"}, "claude_code only"),
    ({"max_budget_usd": 99.0}, "max_budget_usd"),
])
def test_bad_requests_are_refused_before_anything_starts(forge_env, healthy, kw, words):
    result = _run(jobs.dispatch(_req(forge_env, **kw)))
    assert result["success"] is False and result["status"] == "refused"
    assert words in result["error"]
    assert jobs.JOBS == {}


def test_a_path_outside_the_jail_is_refused(forge_env, healthy):
    result = _run(jobs.dispatch(_req(forge_env, cwd=str(forge_env["tmp"]))))
    assert "outside the work jail" in result["error"]


def test_a_long_timeout_is_allowed_for_a_multi_turn_job(forge_env):
    req = _req(forge_env, timeout=3600, multi_turn=True).validated()
    assert req.timeout == 3600 and req.profile == "default"


def test_a_bounded_plan_and_a_mode_shape_the_prompt(forge_env):
    from forge_mcp.plan import BoundedPlan
    plan = BoundedPlan.build("fix it", max_files=2, no_touch=[".env"]).to_dict()
    req = _req(forge_env, prompt="fix it", plan=plan, mode="review").validated()
    text = req.full_prompt()
    assert text.startswith("REVIEW MODE") and "Maximum files to modify: 2" in text and ".env" in text


# --------------------------------------------------------------------------- the worker


def test_a_claude_job_runs_records_one_terminal_row_and_returns_the_answer(forge_env, healthy,
                                                                           fake_claude):
    started = _run(_dispatch_and_wait(_req(forge_env, model="opus", effort="low", label="unit")))
    assert started["success"] and started["session_id"] is None
    status = jobs.job_status(started["job_id"])
    assert status["status"] == "completed"
    assert status["output"] == "DONE: final answer" and status["output_source"] == "result"
    assert status["model_reported"].startswith("claude-opus-")
    rows, _ = ledger.read_ledger()
    assert len(rows) == 1
    row = rows[0]
    assert (row["status"], row["cost_usd"], row["output_tokens"]) == ("completed", 0.0123, 7)
    assert row["model"].startswith("claude-opus-") and row["profile"] == "default"
    assert row["effort"] == "low" and row["label"] == "unit"
    argv = _argv(fake_claude)[0]["argv"]
    assert "--no-session-persistence" in argv and argv[argv.index("--effort") + 1] == "low"
    assert os.path.isfile(status["log_path"])


def test_a_profile_home_reaches_the_agent(forge_env, healthy, fake_claude, monkeypatch, tmp_path):
    home = tmp_path / "team-home"
    home.mkdir()
    monkeypatch.setenv("FORGE_PROFILE_TEAM", str(home))
    started = _run(_dispatch_and_wait(_req(forge_env, profile="team")))
    assert jobs.job_status(started["job_id"])["status"] == "completed"
    assert _argv(fake_claude)[0]["config_dir"] == os.path.abspath(str(home))


def test_an_api_key_profile_is_refused_and_still_leaves_a_row(forge_env, healthy, fake_claude,
                                                               monkeypatch):
    monkeypatch.setenv("FAKE_AUTH_JSON", json.dumps({"loggedIn": True, "authMethod": "api_key"}))
    started = _run(_dispatch_and_wait(_req(forge_env)))
    status = jobs.job_status(started["job_id"])
    assert status["status"] == "failed" and "NOT a subscription login" in status["stderr"]
    assert not fake_claude.exists()  # the agent never started
    rows, _ = ledger.read_ledger()
    assert rows[0]["status"] == "failed" and rows[0]["stop_reason"] == "failed"


def test_a_timeout_is_a_timeout_with_partial_usage(forge_env, healthy, fake_claude, monkeypatch):
    monkeypatch.setenv("FAKE_SLEEP", "20")
    monkeypatch.setattr(runner, "MIN_TIMEOUT", 1)
    started = _run(_dispatch_and_wait(_req(forge_env, timeout=3)))
    status = jobs.job_status(started["job_id"])
    assert status["status"] == "timeout"
    assert status["output"] == "working on it" and status["output_source"] == "last_assistant"
    row = ledger.read_ledger()[0][0]
    assert row["stop_reason"] == "timeout" and row["usage_source"] == "assistant_partial"
    assert row["input_tokens"] == 10


def test_a_missing_cli_fails_cleanly(forge_env, healthy, monkeypatch):
    async def none(candidates, probe_flag="--version"):
        return None
    monkeypatch.setattr(runner, "detect_cli", none)
    started = _run(_dispatch_and_wait(_req(forge_env, agent="copilot")))
    status = jobs.job_status(started["job_id"])
    assert status["status"] == "failed" and "Copilot CLI not found" in status["stderr"]
    assert ledger.read_ledger()[0][0]["agent"] == "copilot"


def test_an_unreachable_opencode_server_fails_with_a_hint(forge_env, healthy, monkeypatch):
    monkeypatch.setenv("OPENCODE_SERVER_URL", "http://127.0.0.1:9")
    started = _run(_dispatch_and_wait(_req(forge_env, agent="opencode", timeout=30)))
    status = jobs.job_status(started["job_id"])
    assert status["status"] == "failed" and "opencode serve" in status["stderr"]


def test_status_of_an_unknown_job_and_of_a_job_from_before_a_restart(forge_env, healthy, fake_claude):
    assert "not found" in jobs.job_status("forge-nope")["error"]
    started = _run(_dispatch_and_wait(_req(forge_env)))
    jobs.JOBS.clear()  # the server restarted
    status = jobs.job_status(started["job_id"])
    assert status["source"] == "ledger" and status["status"] == "completed"


def test_list_jobs_counts(forge_env, healthy, fake_claude):
    _run(_dispatch_and_wait(_req(forge_env)))
    listing = jobs.list_jobs()
    assert listing["total"] == 1 and listing["completed"] == 1


# --------------------------------------------------------------------------- resume and roster


def test_multi_turn_names_a_session_and_resume_continues_it(forge_env, healthy, fake_claude):
    first = _run(_dispatch_and_wait(_req(forge_env, multi_turn=True, label="feature x", model="haiku")))
    assert first["session_id"]
    second = _run(_resume_and_wait(first["job_id"], "now add docs to the new module"))
    assert second["success"] and second["turn"] == 2 and second["label"] == "feature x #2"
    assert second["resumed_session_id"] == first["session_id"]
    calls = _argv(fake_claude)
    assert calls[0]["argv"][calls[0]["argv"].index("--session-id") + 1] == first["session_id"]
    resumed = calls[1]["argv"]
    assert resumed[resumed.index("--resume") + 1] == first["session_id"]
    assert resumed[resumed.index("--model") + 1].startswith("claude-haiku-")  # inherited


def test_resume_survives_a_restart_and_counts_turns(forge_env, healthy, fake_claude):
    first = _run(_dispatch_and_wait(_req(forge_env, multi_turn=True, label="thread")))
    second = _run(_resume_and_wait(first["job_id"], "phase 2: add the tests we discussed"))
    jobs.JOBS.clear()
    third = _run(_resume_and_wait(second["job_id"], "phase 3: update the changelog now"))
    assert third["session_found_in"] == "ledger" and third["label"] == "thread #3"


def test_resume_refuses_a_one_shot_job_and_a_contradicting_profile(forge_env, healthy, fake_claude):
    one_shot = _run(_dispatch_and_wait(_req(forge_env)))
    assert "multi_turn=True" in _run(_resume_and_wait(one_shot["job_id"], "more: also cover the error paths"))["error"]
    threaded = _run(_dispatch_and_wait(_req(forge_env, multi_turn=True)))
    refused = _run(_resume_and_wait(threaded["job_id"], "more: also cover the error paths", profile="other"))
    assert refused["success"] is False and "refusing to resume" in refused["error"]
    accepted = _run(_resume_and_wait(threaded["job_id"], "more: also cover the error paths", profile="DEFAULT"))
    assert accepted["success"]


def test_the_roster_lists_only_threads_and_filters(forge_env, healthy, fake_claude):
    _run(_dispatch_and_wait(_req(forge_env)))
    _run(_dispatch_and_wait(_req(forge_env, multi_turn=True, label="alpha work")))
    _run(_dispatch_and_wait(_req(forge_env, multi_turn=True, label="beta work")))
    roster = jobs.sessions()
    assert roster["open_sessions"] == 2
    assert all(r["profile"] == "default" for r in roster["sessions"])
    assert [r["base_label"] for r in jobs.sessions(label="ALPHA")["sessions"]] == ["alpha work"]
    assert jobs.sessions(profile="other")["open_sessions"] == 0
    jobs.JOBS.clear()
    assert jobs.sessions()["open_sessions"] == 2  # still listed after a restart


def test_label_lineage_and_thread_label():
    assert jobs.label_lineage({"base_label": "b", "turn": 3}) == ("b", 3)
    assert jobs.label_lineage({"label": "plain"}) == ("plain", 1)
    assert jobs.label_lineage({}, fallback="j1") == ("j1", 1)
    assert jobs.thread_label("b", 1) == "b" and jobs.thread_label("b", 4) == "b #4"


def test_the_cost_report_groups_and_filters(forge_env, healthy, fake_claude):
    _run(_dispatch_and_wait(_req(forge_env, model="opus")))
    _run(_dispatch_and_wait(_req(forge_env, model="haiku")))
    report = jobs.cost_report()
    assert report["rows_considered"] == 2 and report["total_cost_usd"] == pytest.approx(0.0246)
    assert jobs.cost_report(model="haiku")["rows_considered"] == 1
    assert jobs.cost_report(group_by="profile")["groups"]["default"]["runs"] == 2
    assert jobs.cost_report(group_by="colour")["success"] is False


# --------------------------------------------------------------------------- review fixes


def test_the_task_travels_on_stdin_so_a_leading_dash_is_not_a_flag(forge_env, healthy, fake_claude):
    task = "- fix the bug\n- add a test"
    _run(_dispatch_and_wait(_req(forge_env, prompt=task)))
    call = _argv(fake_claude)[0]
    assert call["prompt"] == task
    assert all("fix the bug" not in a for a in call["argv"])


def test_a_restricted_thread_stays_restricted_when_resumed(forge_env, healthy, fake_claude):
    first = _run(_dispatch_and_wait(_req(forge_env, multi_turn=True, mode="review",
                                         allowed_tools=["Read", "Grep"], max_budget_usd=1.5,
                                         append_system_prompt="be terse")))
    jobs.JOBS.clear()  # the restriction must survive a restart, i.e. come from the ledger
    second = _run(_resume_and_wait(first["job_id"], "look again at the last change"))
    assert second["success"]
    argv = _argv(fake_claude)[1]["argv"]
    assert "--dangerously-skip-permissions" not in argv
    assert argv.count("--allowedTools") == 2
    assert argv[argv.index("--max-budget-usd") + 1] == "1.5"
    assert argv[argv.index("--append-system-prompt") + 1] == "be terse"
    assert _argv(fake_claude)[1]["prompt"].startswith("REVIEW MODE")


def test_a_thread_cannot_be_resumed_while_a_turn_is_running(forge_env, healthy, fake_claude,
                                                            monkeypatch):
    monkeypatch.setenv("FAKE_SLEEP", "3")

    async def go():
        first = await jobs.dispatch(_req(forge_env, multi_turn=True))
        refused = await jobs.resume(first["job_id"], "too soon: this turn is running")
        await jobs.wait_for(first["job_id"], 60)
        return refused
    refused = _run(go())
    assert refused["success"] is False and "still running" in refused["error"]


def test_a_cancelled_run_kills_the_agent(tmp_path):
    import sys
    import time
    marker = tmp_path / "alive.txt"
    code = ("import time, pathlib\n"
            "p = pathlib.Path(%r)\n"
            "for _ in range(100):\n"
            "    p.write_text(str(time.time())); time.sleep(0.1)\n" % str(marker))

    async def go():
        task = asyncio.ensure_future(runner.run_agent([sys.executable, "-c", code], timeout=60))
        await asyncio.sleep(1.5)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
    _run(go())
    before = marker.read_text()
    time.sleep(0.6)
    assert marker.read_text() == before  # nothing is writing any more


@pytest.mark.parametrize("prompt", ["", "ok", "continue", "  Test  ", "too short"])
def test_a_placeholder_resume_prompt_is_refused(forge_env, healthy, fake_claude, prompt):
    first = _run(_dispatch_and_wait(_req(forge_env, multi_turn=True)))
    refused = _run(jobs.resume(first["job_id"], prompt))
    assert refused["success"] is False and refused["status"] == "refused_resume_prompt"
    assert len(_argv(fake_claude)) == 1  # nothing was started for it
