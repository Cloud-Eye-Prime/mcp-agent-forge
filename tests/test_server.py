"""The MCP tool layer: names, JSON results, and one blocking run end to end."""
from __future__ import annotations

import asyncio
import json

import pytest

pytest.importorskip("mcp")

from forge_mcp import hand_report, server  # noqa: E402

EXPECTED = {"forge_agents", "forge_profiles", "forge_dispatch", "forge_run", "forge_plan",
            "forge_dispatch_plan", "forge_status", "forge_list", "forge_resume", "forge_sessions",
            "forge_cost_report", "forge_hand_report"}


def _call(coro):
    return json.loads(asyncio.run(coro))


def test_the_tool_set_is_exactly_the_documented_one():
    tools = asyncio.run(server.mcp.list_tools())
    assert {t.name for t in tools} == EXPECTED


def test_the_v2_tool_names_are_kept():
    names = {t.name for t in asyncio.run(server.mcp.list_tools())}
    assert {"forge_dispatch", "forge_status", "forge_list", "forge_run", "forge_plan",
            "forge_dispatch_plan"} <= names


def test_forge_plan_previews_without_starting_anything():
    out = _call(server.forge_plan("refactor x", max_files=2, no_touch=["secrets.txt"],
                                  verification=["python -m pytest"]))
    assert "Maximum files to modify: 2" in out["constrained_prompt"]
    assert "secrets.txt" in out["constrained_prompt"]
    assert out["plan"]["ground_rules"][0].startswith("Do not modify")
    assert _call(server.forge_plan("x", max_files=0))["success"] is False


def test_a_dispatch_without_work_roots_is_refused_with_the_fix(monkeypatch, forge_env, healthy):
    monkeypatch.delenv("FORGE_WORK_ROOTS")
    out = _call(server.forge_dispatch("claude_code", "do it", str(forge_env["proj"])))
    assert out["success"] is False and "FORGE_WORK_ROOTS" in out["error"]


def test_forge_run_blocks_and_returns_the_answer(forge_env, healthy, fake_claude):
    out = _call(server.forge_run("claude_code", "do it", str(forge_env["proj"]), timeout=60))
    assert out["status"] == "completed" and out["output"] == "DONE: final answer"
    report = _call(server.forge_cost_report())
    assert report["rows_considered"] == 1


def test_forge_dispatch_plan_reports_its_bounds(forge_env, healthy, fake_claude):
    async def go():
        out = json.loads(await server.forge_dispatch_plan(
            "claude_code", "tidy", str(forge_env["proj"]), max_files=3, no_touch=["a", "b"]))
        from forge_mcp import jobs
        await jobs.wait_for(out["job_id"], 60)
        return out
    out = asyncio.run(go())
    assert out["bounded"] is True and out["max_files"] == 3 and out["no_touch_count"] == 2


def test_status_list_sessions_and_profiles_answer_in_json(forge_env):
    assert "not found" in _call(server.forge_status("forge-none"))["error"]
    assert _call(server.forge_list())["total"] == 0
    assert _call(server.forge_sessions())["open_sessions"] == 0
    profiles = _call(server.forge_profiles())
    assert profiles["default"] == "default"


def test_forge_agents_reports_configuration(monkeypatch, forge_env):
    from forge_mcp import runner

    async def none(candidates, probe_flag="--version"):
        return None
    monkeypatch.setattr(runner, "detect_cli", none)
    out = _call(server.forge_agents())
    assert out["agents"]["claude_code"]["installed"] is False
    assert out["work_roots"] and "opus" in out["model_aliases"]


def test_hand_report_says_could_not_look_instead_of_no_work(monkeypatch):
    def boom(*a, **k):
        raise hand_report.CannotLook("gh is not authenticated")
    monkeypatch.setattr(hand_report, "branch_report", boom)
    out = _call(server.forge_hand_report("some-branch", repo="o/r"))
    assert out["could_not_look"] is True and "not a report" in out["note"]


def test_hand_report_cwd_is_jailed(forge_env):
    out = _call(server.forge_hand_report("b", cwd=str(forge_env["tmp"])))
    assert out["success"] is False and "outside the work jail" in out["error"]
