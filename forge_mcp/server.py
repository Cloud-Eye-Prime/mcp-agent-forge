"""The MCP server: tool definitions over the forge_mcp core.

Run with ``mcp-agent-forge`` (the installed script), ``python -m forge_mcp``,
or ``python server.py`` from a checkout. Transport: stdio.

Every tool returns a JSON string.
"""
from __future__ import annotations

import asyncio
import json
import os
import platform
import shutil
from contextlib import asynccontextmanager
from typing import Any, List, Optional

from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations

from . import __version__, hand_report, jobs, ledger, profiles, runner
from .jail import jail_work_dir, work_roots
from .models import EFFORT_LEVELS, aliases
from .plan import BoundedPlan

@asynccontextmanager
async def _lifespan(_server: FastMCP):
    try:
        yield
    finally:
        await jobs.abandon_waiting()


mcp = FastMCP(
    "agent-forge",
    lifespan=_lifespan,
    instructions=(
        "Dispatch AI coding agents (Claude Code, GitHub Copilot CLI, OpenCode) as background "
        "jobs. forge_dispatch returns a job_id at once; poll forge_status. Use multi_turn=True "
        "and forge_resume for a correctable thread. Agents may only work inside FORGE_WORK_ROOTS."),
)

_READ = ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True,
                        openWorldHint=False)
_ACT = ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False,
                       openWorldHint=True)


def _json(obj: Any) -> str:
    return json.dumps(obj, indent=1, default=str)


def _request(agent: str, task: str, cwd: str, mode: str, profile: str, model: str, effort: str,
             multi_turn: bool, timeout: int, label: str, append_system_prompt: str,
             max_budget_usd: Optional[float], allowed_tools: Optional[List[str]],
             admission_override: bool, plan: Optional[dict] = None, wait_s: int = 0) -> jobs.DispatchRequest:
    return jobs.DispatchRequest(
        prompt=task, cwd=cwd, agent=agent, mode=mode, profile=profile or None,
        model=model or None, effort=effort or None, multi_turn=multi_turn, timeout=timeout,
        label=label or None, append_system_prompt=append_system_prompt or None,
        max_budget_usd=max_budget_usd, allowed_tools=allowed_tools,
        admission_override=admission_override, plan=plan, wait_s=wait_s)


@mcp.tool(annotations=_READ)
async def forge_agents() -> str:
    """Which coding agents are installed here, and how this forge is configured.

    Call this first. Reports each agent CLI (found or not, with an install
    hint), the profiles, the work roots agents may use, the model aliases and
    effort levels, and where the ledger and job logs are kept.
    """
    claude = await runner.detect_cli(runner.claude_candidates(), "--version")
    opencode = await runner.detect_cli(runner.opencode_candidates(), "--version")
    copilot = await runner.detect_cli(runner.copilot_candidates(), "--help")
    return _json({
        "forge": "mcp-agent-forge %s" % __version__,
        "platform": platform.system(),
        "git": bool(shutil.which("git")),
        "gh": bool(shutil.which("gh")),
        "agents": {
            "claude_code": {"installed": bool(claude), "command": " ".join(claude or []),
                            "install_hint": "npm install -g @anthropic-ai/claude-code"},
            "copilot": {"installed": bool(copilot), "command": " ".join(copilot or []),
                        "install_hint": "npm install -g @github/copilot"},
            "opencode": {"cli_installed": bool(opencode),
                         "server_url": os.environ.get("OPENCODE_SERVER_URL", "http://127.0.0.1:4096"),
                         "install_hint": "see opencode.ai; dispatch needs `opencode serve`"},
        },
        "profiles": profiles.describe(),
        "work_roots": work_roots() or "NOT SET -- every dispatch is refused until FORGE_WORK_ROOTS is set",
        "model_aliases": aliases(),
        "effort_levels": list(EFFORT_LEVELS),
        "ledger": ledger.ledger_path(),
        "job_logs": jobs.log_dir(),
    })


@mcp.tool(annotations=_READ)
async def forge_profiles(verify: bool = False) -> str:
    """List the Claude Code profiles (one config home each) and optionally verify their logins.

    Args:
        verify: run `claude auth status` in each profile's home and report whether it is
            logged in on a SUBSCRIPTION (not an API key) as the pinned account.
    """
    roster = profiles.describe()
    if verify:
        cli = await runner.detect_cli(runner.claude_candidates(), "--version")
        for row in roster:
            ok, detail = await asyncio.to_thread(profiles.verify_profile, str(row["name"]), cli)
            row["verified"] = ok
            row["detail"] = detail
    return _json({"default": profiles.default_profile(), "profiles": roster})


@mcp.tool(annotations=_ACT)
async def forge_dispatch(
    agent: str,
    task: str,
    cwd: str,
    mode: str = "execute",
    profile: str = "",
    model: str = "",
    effort: str = "",
    multi_turn: bool = False,
    timeout: int = runner.DEFAULT_TIMEOUT,
    label: str = "",
    append_system_prompt: str = "",
    max_budget_usd: Optional[float] = None,
    allowed_tools: Optional[List[str]] = None,
    admission_override: bool = False,
    wait_s: int = 0,
) -> str:
    """Start a coding agent in the background and return a job_id immediately.

    Poll with forge_status(job_id). For a thread you may want to correct or
    continue, pass multi_turn=True and later call forge_resume(job_id, ...).

    Args:
        agent: "claude_code", "copilot" or "opencode".
        task: what the agent should do. Name the files, the outcome, the limits.
        cwd: project directory; must be inside FORGE_WORK_ROOTS.
        mode: "execute" (default), "plan" (think only), "review" (check recent
            changes, run tests), "validate" (run checks, report only).
        profile: claude_code only -- which configured profile (config home /
            subscription) pays. Unknown names are refused, never defaulted.
        model: an alias (opus, sonnet, haiku, fable, or FORGE_ALIAS_*) or a full model id.
        effort: claude_code only -- low, medium, high, xhigh or max. Empty = CLI default.
        multi_turn: claude_code only -- keep a named session so the job can be resumed.
        timeout: seconds, 30-1800 (up to 3600 with multi_turn). Budget generously.
        label: a short name for the job (defaults to the start of the task).
        append_system_prompt: claude_code only -- appended to the CLI's system prompt.
        max_budget_usd: claude_code only -- cost cap for this job (0.01-50).
        allowed_tools: tool allowlist, e.g. ["Read", "Grep"] for a read-only review.
            Default: all tools.
        admission_override: start even if the resource guard (RAM/CPU/battery) refuses.
        wait_s: if the guard refuses, wait up to this many seconds (max 900) IN THE
            BACKGROUND and start when it passes. The call still returns at once, with
            status waiting_admission; poll forge_status. Default 0 = refuse at once.
    """
    req = _request(agent, task, cwd, mode, profile, model, effort, multi_turn, timeout, label,
                   append_system_prompt, max_budget_usd, allowed_tools, admission_override,
                   wait_s=wait_s)
    return _json(await jobs.dispatch(req))


@mcp.tool(annotations=_ACT)
async def forge_run(
    agent: str,
    task: str,
    cwd: str,
    mode: str = "execute",
    profile: str = "",
    model: str = "",
    effort: str = "",
    timeout: int = 300,
    label: str = "",
    allowed_tools: Optional[List[str]] = None,
    admission_override: bool = False,
) -> str:
    """Run a coding agent and wait for its result (blocking). Same checks as forge_dispatch.

    Prefer forge_dispatch + forge_status for anything long: a blocking call
    holds your turn for the whole run.

    Args:
        agent: "claude_code", "copilot" or "opencode".
        task: what the agent should do.
        cwd: project directory; must be inside FORGE_WORK_ROOTS.
        mode: execute, plan, review or validate.
        profile / model / effort: as in forge_dispatch.
        timeout: seconds (30-1800, default 300).
        label: a short name for the job.
        allowed_tools: tool allowlist (default: all tools).
        admission_override: start even if the resource guard refuses.
    """
    req = _request(agent, task, cwd, mode, profile, model, effort, False, timeout, label,
                   "", None, allowed_tools, admission_override)
    started = await jobs.dispatch(req)
    if not started.get("success"):
        return _json(started)
    await jobs.wait_for(started["job_id"], timeout + 60)
    return _json(jobs.job_status(started["job_id"], tail_chars=8000))


@mcp.tool(annotations=_READ)
async def forge_plan(
    task: str,
    max_files: int = 5,
    allowed_paths: Optional[List[str]] = None,
    no_touch: Optional[List[str]] = None,
    verification: Optional[List[str]] = None,
    ground_rules: Optional[List[str]] = None,
) -> str:
    """Preview a Bounded Plan: the constrained prompt an agent would receive. Starts nothing.

    Review the preview, then call forge_dispatch_plan with the same arguments.

    Args:
        task: what the agent should do.
        max_files: most files the agent may modify (default 5).
        allowed_paths: files or patterns it may touch (empty = not restricted by path).
        no_touch: files or patterns it must never modify.
        verification: checks it must run when done (commands or criteria).
        ground_rules: extra rules, added after the defaults.
    """
    try:
        plan = BoundedPlan.build(task, max_files, allowed_paths, no_touch, verification, ground_rules)
    except ValueError as exc:
        return _json({"success": False, "error": str(exc)})
    return _json({"plan": plan.to_dict(), "constrained_prompt": plan.to_constrained_prompt(),
                  "next": "call forge_dispatch_plan with the same arguments to execute"})


@mcp.tool(annotations=_ACT)
async def forge_dispatch_plan(
    agent: str,
    task: str,
    cwd: str,
    max_files: int = 5,
    allowed_paths: Optional[List[str]] = None,
    no_touch: Optional[List[str]] = None,
    verification: Optional[List[str]] = None,
    ground_rules: Optional[List[str]] = None,
    profile: str = "",
    model: str = "",
    effort: str = "",
    timeout: int = runner.DEFAULT_TIMEOUT,
    label: str = "",
    allowed_tools: Optional[List[str]] = None,
    admission_override: bool = False,
) -> str:
    """Dispatch an agent with a Bounded Plan: the task rewritten with explicit limits.

    The plan is a contract stated to the agent, not a sandbox. Combine it with
    allowed_tools and a review of the diff (forge_hand_report) when the limits must hold.

    Args:
        agent, task, cwd: as in forge_dispatch.
        max_files, allowed_paths, no_touch, verification, ground_rules: as in forge_plan.
        profile, model, effort, timeout, label, allowed_tools, admission_override: as in forge_dispatch.
    """
    try:
        plan = BoundedPlan.build(task, max_files, allowed_paths, no_touch, verification, ground_rules)
    except ValueError as exc:
        return _json({"success": False, "error": str(exc)})
    req = _request(agent, task, cwd, "execute", profile, model, effort, False, timeout, label,
                   "", None, allowed_tools, admission_override, plan=plan.to_dict())
    result = await jobs.dispatch(req)
    if result.get("success"):
        result["max_files"] = plan.max_files
        result["no_touch_count"] = len(plan.no_touch)
        result["verification_count"] = len(plan.verification)
    return _json(result)


@mcp.tool(annotations=_READ)
async def forge_status(job_id: str, tail_chars: int = 2000, raw: bool = False) -> str:
    """The state of a job. Running: elapsed time and the live log tail. Finished: the final answer.

    Args:
        job_id: from forge_dispatch / forge_run / forge_resume.
        tail_chars: how much text to return (running: log tail; finished: answer tail).
        raw: return the full captured output instead of the final answer (large).
    """
    return _json(jobs.job_status(job_id, tail_chars=tail_chars, raw=raw))


@mcp.tool(annotations=_READ)
async def forge_list() -> str:
    """Every job this server has run since it started, with status counts."""
    return _json(jobs.list_jobs())


@mcp.tool(annotations=_ACT)
async def forge_resume(
    job_id: str,
    prompt: str,
    timeout: int = runner.DEFAULT_TIMEOUT,
    model: str = "",
    effort: str = "",
    profile: str = "",
    admission_override: bool = False,
    wait_s: int = 0,
) -> str:
    """Continue a multi_turn claude_code job with its context intact. Returns a new job_id.

    Send a CORRECTION or the NEXT PHASE, not the context again: the agent
    still has it, and it can read files and git history itself. Works after a
    server restart (the session is found in the ledger).

    Args:
        job_id: any earlier job of the thread (from a multi_turn dispatch or a resume).
        prompt: the correction or next instruction.
        timeout: seconds (up to 3600 for a resumed turn).
        model / effort: overrides for this turn only (model is inherited by default).
        profile: optional assertion; refused if it differs from the profile the job ran on.
        admission_override: start even if the resource guard refuses.
        wait_s: wait in the background up to this many seconds for the guard (see forge_dispatch).
    """
    return _json(await jobs.resume(job_id, prompt, timeout=timeout, model=model, effort=effort,
                                   profile=profile, admission_override=admission_override,
                                   wait_s=wait_s))


@mcp.tool(annotations=_READ)
async def forge_sessions(profile: str = "", limit: int = 25, label: str = "") -> str:
    """The threads that can be continued with forge_resume, newest first, each with its profile.

    Args:
        profile: only threads on this profile.
        limit: most recent N (default 25).
        label: only threads whose label contains this text (case-insensitive).
    """
    return _json(jobs.sessions(profile=profile, limit=limit, label=label))


@mcp.tool(annotations=_READ)
async def forge_cost_report(group_by: str = "model", limit: int = 0, model: str = "",
                            profile: str = "") -> str:
    """What the forge has spent, from the append-only ledger (survives restarts).

    Per group: runs, cost_usd, avg_cost_usd, input/output/cache tokens,
    refusals and refusal rate, errors, timeouts, total duration.

    Args:
        group_by: model, profile, effort, mode, stop_reason, label, agent or status.
        limit: only the most recent N rows (0 = all).
        model: only rows whose model contains this text.
        profile: only rows on this profile.
    """
    return _json(jobs.cost_report(group_by=group_by, limit=limit, model=model, profile=profile))


@mcp.tool(annotations=_READ)
async def forge_hand_report(branch: str, repo: str = "", base: str = "", cwd: str = "") -> str:
    """Read a delegated agent's work from its git BRANCH, not from its own summary.

    Returns evidence: does the branch exist, commits ahead, diffstat, and
    whether a test summary ("N passed") appears in the commit messages.
    "Could not look" (no gh, not authenticated) is reported as an error,
    never as "no work". Needs the GitHub CLI (gh).

    Args:
        branch: the branch the agent pushed to.
        repo: owner/name; default: the origin remote of cwd.
        base: compare against this branch; default: the repo's default branch.
        cwd: a checkout of the repo (used only to read its origin remote).
    """
    try:
        checkout = jail_work_dir(cwd) if cwd else None
    except ValueError as exc:
        return _json({"success": False, "error": str(exc)})
    try:
        report = await asyncio.to_thread(hand_report.branch_report, branch, repo or None,
                                         base or None, checkout)
    except hand_report.CannotLook as exc:
        return _json({"success": False, "could_not_look": True, "error": str(exc),
                      "note": "this is not a report that the agent did nothing"})
    report["success"] = True
    report["summary"] = hand_report.render(report)
    return _json(report)


def main() -> None:
    """Console entry point: serve over stdio."""
    mcp.run()


if __name__ == "__main__":
    main()
