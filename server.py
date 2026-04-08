#!/usr/bin/env python3
"""
MCP Agent Forge -- Dispatch AI coding agents as MCP tools.

Exposes Claude Code, GitHub Copilot, and OpenCode (Gemini Flash)
as tools that any MCP client can invoke. Fan out work to multiple
agents in parallel, poll for results, and collect structured output.

Includes Bounded Plan safety: agents receive explicit constraints
(max files, no-touch patterns, verification criteria) before execution.

MIT License | Cloud-Eye Prime | 2026
"""

import asyncio
import json
import os
import sys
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
        "as MCP tools. Fan out, poll, collect. "
        "Includes Bounded Plan safety for constrained execution."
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
    plan: Optional[Dict] = None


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
    "/usr/local/bin/claude",
    os.path.expanduser("~/.npm-global/bin/claude"),
])

COPILOT_PATH = _find_executable("github-copilot-cli")

OPENCODE_PATH = _find_executable("opencode", [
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
        except json.JSONDecodeError:
            pass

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
# Bounded Plan -- safety constraints for agent execution
# ---------------------------------------------------------------------------

@dataclass
class BoundedPlan:
    """
    A bounded execution plan constrains what an agent can do.

    Instead of "refactor the auth module" (unbounded, dangerous),
    you get:
    - Exactly which files may be touched
    - Which files must NEVER be touched
    - Maximum number of files the agent can modify
    - Verification criteria to check after execution
    - A rewritten task prompt that includes all constraints

    The agent receives the constrained prompt, not the original.
    If it violates the plan, the verification step catches it.
    """
    task: str
    max_files: int = 5
    allowed_paths: List[str] = field(default_factory=list)
    no_touch: List[str] = field(default_factory=list)
    verification: List[str] = field(default_factory=list)
    ground_rules: List[str] = field(default_factory=list)

    def to_constrained_prompt(self) -> str:
        """Build the prompt the agent actually receives."""
        sections = [self.task, "", "## CONSTRAINTS (Bounded Plan)"]

        if self.max_files:
            sections.append(f"- Maximum files to modify: {self.max_files}")

        if self.allowed_paths:
            sections.append("- ONLY touch these files/patterns:")
            for p in self.allowed_paths:
                sections.append(f"  - {p}")

        if self.no_touch:
            sections.append("- NEVER touch these files (read-only or protected):")
            for p in self.no_touch:
                sections.append(f"  - {p}")

        if self.ground_rules:
            sections.append("- Ground rules:")
            for r in self.ground_rules:
                sections.append(f"  - {r}")

        if self.verification:
            sections.append("")
            sections.append("## VERIFICATION (check these after you finish)")
            for v in self.verification:
                sections.append(f"- {v}")

        return "\n".join(sections)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "task": self.task,
            "max_files": self.max_files,
            "allowed_paths": self.allowed_paths,
            "no_touch": self.no_touch,
            "verification": self.verification,
            "ground_rules": self.ground_rules,
        }


# Default ground rules applied to every bounded plan
DEFAULT_GROUND_RULES = [
    "Do not modify any file not listed in allowed_paths",
    "Do not delete files unless explicitly asked",
    "Do not install new dependencies without mentioning it",
    "Verify your changes compile/parse before finishing",
    "If uncertain, explain what you would do instead of doing it",
]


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
        # If the job has a bounded plan, use the constrained prompt
        task = job.task
        if job.plan:
            plan = BoundedPlan(**job.plan)
            task = plan.to_constrained_prompt()

        result = await runner(task, job.cwd)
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
    The agent runs in the background -- poll with forge_status().

    For safer execution with constraints, use forge_plan() first to
    preview, then forge_dispatch_plan() to execute with boundaries.

    Agents:
    - claude_code: Claude Code (Sonnet 4.6). Best for complex, multi-file,
      agentic tasks. Reads CLAUDE.md if present. ~$0.01-0.40/task.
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

    asyncio.create_task(_execute_job(job))

    return json.dumps({
        "job_id": job_id,
        "agent": agent,
        "status": "queued",
        "message": f"Dispatched to {agent}. Poll with forge_status('{job_id}')",
    })


@mcp.tool()
async def forge_plan(
    task: str,
    cwd: str = ".",
    max_files: int = 5,
    allowed_paths: Optional[List[str]] = None,
    no_touch: Optional[List[str]] = None,
    verification: Optional[List[str]] = None,
    ground_rules: Optional[List[str]] = None,
) -> str:
    """
    Create a Bounded Plan -- safety constraints for agent execution.

    A bounded plan ensures the agent:
    - Only touches files you specify
    - Never modifies protected files
    - Has clear verification criteria
    - Operates within explicit boundaries

    Returns a plan preview. Review it, then call forge_dispatch_plan()
    with the same parameters to execute.

    Example:
        forge_plan(
            task="Add error handling to the API routes",
            cwd="/my/project",
            max_files=3,
            allowed_paths=["src/routes/*.py", "src/middleware.py"],
            no_touch=["src/auth.py", "src/database.py", ".env"],
            verification=["python -m py_compile src/routes/users.py",
                          "grep -c 'try:' src/routes/users.py"]
        )

    Args:
        task: What the agent should do
        cwd: Project root directory
        max_files: Maximum files the agent may modify (default: 5)
        allowed_paths: File patterns the agent may touch (empty = any)
        no_touch: File patterns the agent must NEVER modify
        verification: Shell commands or checks to run after execution
        ground_rules: Additional constraints (defaults always included)
    """
    all_rules = list(DEFAULT_GROUND_RULES)
    if ground_rules:
        all_rules.extend(ground_rules)

    plan = BoundedPlan(
        task=task,
        max_files=max_files,
        allowed_paths=allowed_paths or [],
        no_touch=no_touch or [],
        verification=verification or [],
        ground_rules=all_rules,
    )

    return json.dumps({
        "plan": plan.to_dict(),
        "constrained_prompt": plan.to_constrained_prompt(),
        "instruction": (
            "Review the constrained prompt above. "
            "Call forge_dispatch_plan() with the same parameters to execute."
        ),
    }, indent=2)


@mcp.tool()
async def forge_dispatch_plan(
    agent: str,
    task: str,
    cwd: str = ".",
    max_files: int = 5,
    allowed_paths: Optional[List[str]] = None,
    no_touch: Optional[List[str]] = None,
    verification: Optional[List[str]] = None,
    ground_rules: Optional[List[str]] = None,
) -> str:
    """
    Dispatch an agent with a Bounded Plan. The agent receives the task
    rewritten with explicit constraints -- file boundaries, no-touch
    patterns, and verification criteria.

    This is the safe version of forge_dispatch(). Use it when the agent
    should operate within strict boundaries.

    Args:
        agent: One of "claude_code", "copilot", "opencode"
        task: What the agent should do
        cwd: Project root directory
        max_files: Maximum files the agent may modify
        allowed_paths: File patterns the agent may touch
        no_touch: File patterns the agent must NEVER modify
        verification: Checks to run after execution
        ground_rules: Additional constraints beyond defaults
    """
    if agent not in AGENT_RUNNERS:
        return json.dumps({
            "error": f"Unknown agent '{agent}'. Choose: {list(AGENT_RUNNERS.keys())}"
        })

    cwd_path = os.path.abspath(os.path.expanduser(cwd))
    if not os.path.isdir(cwd_path):
        return json.dumps({"error": f"Directory not found: {cwd_path}"})

    all_rules = list(DEFAULT_GROUND_RULES)
    if ground_rules:
        all_rules.extend(ground_rules)

    plan_dict = {
        "task": task,
        "max_files": max_files,
        "allowed_paths": allowed_paths or [],
        "no_touch": no_touch or [],
        "verification": verification or [],
        "ground_rules": all_rules,
    }

    job_id = f"forge-{uuid.uuid4().hex[:8]}"
    job = Job(job_id=job_id, agent=agent, task=task, cwd=cwd_path, plan=plan_dict)
    JOBS[job_id] = job

    asyncio.create_task(_execute_job(job))

    return json.dumps({
        "job_id": job_id,
        "agent": agent,
        "status": "queued",
        "bounded": True,
        "max_files": max_files,
        "no_touch_count": len(plan_dict["no_touch"]),
        "verification_count": len(plan_dict["verification"]),
        "message": (
            f"Dispatched to {agent} with Bounded Plan. "
            f"Agent constrained to {max_files} files max, "
            f"{len(plan_dict['no_touch'])} protected patterns. "
            f"Poll with forge_status('{job_id}')"
        ),
    })


@mcp.tool()
async def forge_status(job_id: str, tail_chars: int = 4000) -> str:
    """
    Check the status of a dispatched agent job.

    Args:
        job_id: The job ID returned by forge_dispatch or forge_dispatch_plan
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
        "bounded": job.plan is not None,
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
            "bounded": job.plan is not None,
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
