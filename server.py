#!/usr/bin/env python3
"""
MCP Agent Forge -- Dispatch AI coding agents as MCP tools.

Exposes Claude Code, GitHub Copilot, and OpenCode (Gemini Flash)
as tools that any MCP client can invoke. Fan out work to multiple
agents in parallel, poll for results, and collect structured output.

MIT License | Cloud-Eye Prime | 2026
"""

import asyncio
import json
import os
import subprocess
import sys
import tempfile
import time
import uuid
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Dict, List, Optional

# ---------------------------------------------------------------------------
# FastMCP import (pip install fastmcp)
# ---------------------------------------------------------------------------
try:
    from fastmcp import FastMCP
except ImportError:
    print("Install fastmcp:  pip install fastmcp", file=sys.stderr)
    sys.exit(1)

mcp = FastMCP(
    "Agent Forge",
    description=(
        "Dispatch AI coding agents (Claude Code, Copilot, OpenCode) "
        "as MCP tools. Fan out, poll, collect."
    ),
)


# ---------------------------------------------------------------------------
# Job registry
# ---------------------------------------------------------------------------
class JobStatus(str, Enum):
    QUEUED = "queued"
    RUNNING = "running"
    COMPLETE = "complete"
    FAILED = "failed"


@dataclass
class Job:
    job_id: str
    agent: str
    task: str
    cwd: str
    status: JobStatus = JobStatus.QUEUED
    output: str = ""
    error: str = ""
    started_at: float = 0.0
    finished_at: float = 0.0
    pid: Optional[int] = None


JOBS: Dict[str, Job] = {}


# ---------------------------------------------------------------------------
# Agent implementations
# ---------------------------------------------------------------------------

def _find_executable(name: str, fallbacks: List[str] = None) -> Optional[str]:
    """Locate an executable on PATH or in common install locations."""
    import shutil
    path = shutil.which(name)
    if path:
        return path
    for fb in (fallbacks or []):
        if Path(fb).exists():
            return fb
    return None


CLAUDE_CODE_PATH = _find_executable("claude", [
    r"C:\Users\grego\AppData\Roaming\npm\claude.cmd",
    "/usr/local/bin/claude",
    os.path.expanduser("~/.npm-global/bin/claude"),
])

COPILOT_PATH = _find_executable("github-copilot-cli", [
    r"C:\Users\grego\AppData\Roaming\npm\github-copilot-cli.cmd",
])

OPENCODE_PATH = _find_executable("opencode", [
    r"C:\Users\grego\AppData\Roaming\npm\opencode.cmd",
    "/usr/local/bin/opencode",
])


async def _run_claude_code(task: str, cwd: str, timeout: int = 300) -> Dict[str, Any]:
    """Dispatch a task to Claude Code (Sonnet 4.6 via Anthropic)."""
    if not CLAUDE_CODE_PATH:
        return {"error": "claude CLI not found. Install: npm install -g @anthropic-ai/claude-code"}

    cmd = [CLAUDE_CODE_PATH, "--print", "--output-format", "json", task]

    proc = await asyncio.create_subprocess_exec(
        *cmd,
        cwd=cwd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )

    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        proc.kill()
        return {"error": f"Claude Code timed out after {timeout}s"}

    output = stdout.decode("utf-8", errors="replace")

    # Claude Code --output-format json returns JSON lines
    result_lines = []
    for line in output.strip().splitlines():
        try:
            parsed = json.loads(line)
            if parsed.get("type") == "result":
                return {
                    "output": parsed.get("result", output),
                    "cost": parsed.get("cost_usd"),
                    "duration_ms": parsed.get("duration_ms"),
                    "model": parsed.get("model", "unknown"),
                }
            result_lines.append(parsed)
        except json.JSONDecodeError:
            result_lines.append({"raw": line})

    return {
        "output": output[:8000],
        "stderr": stderr.decode("utf-8", errors="replace")[:2000],
        "exit_code": proc.returncode,
    }


async def _run_copilot(task: str, cwd: str, timeout: int = 120) -> Dict[str, Any]:
    """Dispatch a task to GitHub Copilot CLI (free with GitHub Pro)."""
    if not COPILOT_PATH:
        return {"error": "github-copilot-cli not found. Install: npm install -g @githubnext/github-copilot-cli"}

    cmd = [COPILOT_PATH, task]
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        cwd=cwd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )

    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        proc.kill()
        return {"error": f"Copilot timed out after {timeout}s"}

    return {
        "output": stdout.decode("utf-8", errors="replace")[:8000],
        "stderr": stderr.decode("utf-8", errors="replace")[:2000],
        "exit_code": proc.returncode,
    }


async def _run_opencode(task: str, cwd: str, timeout: int = 120) -> Dict[str, Any]:
    """Dispatch a task to OpenCode (Gemini Flash via OpenRouter, ~$0.003/task)."""
    if not OPENCODE_PATH:
        return {"error": "opencode not found. Install: npm install -g opencode"}

    cmd = [OPENCODE_PATH, "--non-interactive", task]
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        cwd=cwd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )

    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        proc.kill()
        return {"error": f"OpenCode timed out after {timeout}s"}

    return {
        "output": stdout.decode("utf-8", errors="replace")[:8000],
        "stderr": stderr.decode("utf-8", errors="replace")[:2000],
        "exit_code": proc.returncode,
    }


AGENT_RUNNERS = {
    "claude_code": _run_claude_code,
    "copilot": _run_copilot,
    "opencode": _run_opencode,
}


# ---------------------------------------------------------------------------
# Background job executor
# ---------------------------------------------------------------------------

async def _execute_job(job: Job):
    """Run a job in the background."""
    job.status = JobStatus.RUNNING
    job.started_at = time.time()

    runner = AGENT_RUNNERS.get(job.agent)
    if not runner:
        job.status = JobStatus.FAILED
        job.error = f"Unknown agent: {job.agent}"
        job.finished_at = time.time()
        return

    try:
        result = await runner(job.task, job.cwd)
        job.output = json.dumps(result, indent=2)
        if result.get("error"):
            job.status = JobStatus.FAILED
            job.error = result["error"]
        else:
            job.status = JobStatus.COMPLETE
    except Exception as e:
        job.status = JobStatus.FAILED
        job.error = str(e)
    finally:
        job.finished_at = time.time()


# ---------------------------------------------------------------------------
# MCP Tools
# ---------------------------------------------------------------------------

@mcp.tool()
async def forge_dispatch(
    agent: str,
    task: str,
    cwd: str = ".",
) -> str:
    """
    Dispatch a coding task to an AI agent. Returns a job_id immediately.

    Agents:
    - claude_code: Claude Code (Sonnet 4.6). Best for complex, multi-file,
      agentic tasks. Reads CLAUDE.md if present. Costs ~$0.01-0.40/task.
    - copilot: GitHub Copilot CLI. Free with GitHub Pro. Best for
      structured analysis, Q&A, and read-only tasks.
    - opencode: OpenCode (Gemini Flash via OpenRouter). ~$0.003/task.
      Fast, good for simple rewrites and reads.

    Args:
        agent: One of "claude_code", "copilot", "opencode"
        task: Natural language description of what the agent should do
        cwd: Working directory (absolute path to the project root)
    """
    if agent not in AGENT_RUNNERS:
        return json.dumps({
            "error": f"Unknown agent '{agent}'. Choose: {list(AGENT_RUNNERS.keys())}"
        })

    cwd_path = os.path.abspath(os.path.expanduser(cwd))
    if not os.path.isdir(cwd_path):
        return json.dumps({"error": f"Directory not found: {cwd_path}"})

    job_id = f"forge-{uuid.uuid4().hex[:8]}"
    job = Job(job_id=job_id, agent=agent, task=task, cwd=cwd_path)
    JOBS[job_id] = job

    # Fire and forget
    asyncio.create_task(_execute_job(job))

    return json.dumps({
        "job_id": job_id,
        "agent": agent,
        "status": "queued",
        "message": f"Dispatched to {agent}. Poll with forge_status('{job_id}')",
    })


@mcp.tool()
async def forge_status(job_id: str, tail_chars: int = 4000) -> str:
    """
    Check the status of a dispatched agent job.

    Args:
        job_id: The job ID returned by forge_dispatch
        tail_chars: How many characters of output to return (from the end)
    """
    job = JOBS.get(job_id)
    if not job:
        return json.dumps({"error": f"Job not found: {job_id}"})

    elapsed = (job.finished_at or time.time()) - job.started_at if job.started_at else 0

    result = {
        "job_id": job.job_id,
        "agent": job.agent,
        "status": job.status.value,
        "elapsed_seconds": round(elapsed, 1),
    }

    if job.output:
        result["output_tail"] = job.output[-tail_chars:]
    if job.error:
        result["error"] = job.error

    return json.dumps(result)


@mcp.tool()
async def forge_list() -> str:
    """List all jobs with their current status."""
    jobs = []
    for job in JOBS.values():
        elapsed = (job.finished_at or time.time()) - job.started_at if job.started_at else 0
        jobs.append({
            "job_id": job.job_id,
            "agent": job.agent,
            "status": job.status.value,
            "elapsed_seconds": round(elapsed, 1),
            "task_preview": job.task[:100],
        })
    return json.dumps({"jobs": jobs, "total": len(jobs)})


@mcp.tool()
async def forge_run(
    agent: str,
    task: str,
    cwd: str = ".",
    timeout: int = 180,
) -> str:
    """
    Dispatch a task and wait for the result (synchronous).
    Use forge_dispatch + forge_status for long-running tasks instead.

    Args:
        agent: One of "claude_code", "copilot", "opencode"
        task: Natural language description
        cwd: Working directory
        timeout: Max seconds to wait
    """
    if agent not in AGENT_RUNNERS:
        return json.dumps({
            "error": f"Unknown agent '{agent}'. Choose: {list(AGENT_RUNNERS.keys())}"
        })

    cwd_path = os.path.abspath(os.path.expanduser(cwd))
    if not os.path.isdir(cwd_path):
        return json.dumps({"error": f"Directory not found: {cwd_path}"})

    runner = AGENT_RUNNERS[agent]
    start = time.time()
    result = await runner(task, cwd_path, timeout=timeout)
    elapsed = time.time() - start

    return json.dumps({
        "agent": agent,
        "elapsed_seconds": round(elapsed, 1),
        **result,
    })


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    mcp.run()
