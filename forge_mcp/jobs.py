"""Background jobs: validate a request, start it, run the agent, record the result.

Every dispatch path (forge_dispatch, forge_run, forge_dispatch_plan,
forge_resume) goes through ``dispatch()`` here, so they share one set of
checks: the work jail, the profile, the timeout ceilings, the admission guard.

Jobs live in an in-memory registry for the server's lifetime; each finished
job also leaves one row in the ledger, which is what lets status, resume and
the sessions roster work after a restart.
"""
from __future__ import annotations

import asyncio
import json
import os
import time
import urllib.error
import urllib.request
import uuid
from dataclasses import dataclass, field, replace
from typing import Any, Dict, List, Optional, Tuple

from . import admission, ledger, runner
from .jail import jail_work_dir
from .models import normalise_effort, resolve_claude_model, resolve_opencode_model
from .plan import BoundedPlan
from .profiles import default_profile, resolve_profile, verify_profile

AGENTS = ("claude_code", "copilot", "opencode")
MODES = ("execute", "plan", "review", "validate")
MAX_PROMPT = 50_000
MAX_JOB_HISTORY = 50
#: Copilot takes the task in argv; Windows caps a command line at 32,767 chars.
COPILOT_WINDOWS_MAX = 30_000
TERMINAL = ("completed", "failed", "timeout", "cancelled", "refused_admission",
            "abandoned_waiting")
#: Not finished, not yet running: the job is waiting for the resource guard to pass.
WAITING = "waiting_admission"
#: The longest a dispatch may wait in the background for the guard; and how often it re-checks.
MAX_ADMISSION_WAIT = 900
ADMISSION_POLL_S = 30.0
_clock = time.monotonic  # tests replace these two to run a wait without waiting
_sleep = asyncio.sleep

#: Prefix that each mode puts in front of the task.
MODE_PREFIX = {
    "execute": "",
    "plan": ("PLANNING MODE: Think through this step by step. Do NOT modify any files. "
             "Do NOT run any commands that change state. Analyze the codebase, identify the "
             "approach, list the files that would need to change, and describe the "
             "implementation plan in detail.\n\nTASK: "),
    "review": ("REVIEW MODE: Check the recent changes in this project. Run the test suite if "
               "one exists. Check for lint errors. Review the git diff of the last 1-3 commits. "
               "Report issues, test failures, or concerns. Do NOT make changes.\n\nFOCUS: "),
    "validate": ("VALIDATION MODE: Run all available validation on the specified target: "
                 "syntax checks, type checks if available, tests, imports. Report pass/fail "
                 "with specific failure details. Do NOT fix anything -- only report.\n\nTARGET: "),
}

JOBS: Dict[str, Dict[str, Any]] = {}


def log_dir() -> str:
    """Per-job streaming logs live under the state dir."""
    return os.path.join(ledger.state_dir(), "job_logs")


@dataclass
class DispatchRequest:
    """One dispatch, before validation. ``validated()`` returns a checked copy or raises ValueError."""

    prompt: str
    cwd: str
    agent: str = "claude_code"
    mode: str = "execute"
    profile: Optional[str] = None
    model: Optional[str] = None
    effort: Optional[str] = None
    multi_turn: bool = False
    resume_session_id: Optional[str] = None
    timeout: int = runner.DEFAULT_TIMEOUT
    label: Optional[str] = None
    append_system_prompt: Optional[str] = None
    max_budget_usd: Optional[float] = None
    allowed_tools: Optional[List[str]] = None
    admission_override: bool = False
    wait_s: int = 0
    plan: Optional[Dict[str, Any]] = None
    config_dir: Optional[str] = field(default=None, repr=False)

    def validated(self) -> "DispatchRequest":
        """Check every field; refuse with a message that says what would be accepted."""
        prompt = (self.prompt or "").strip()
        if not prompt:
            raise ValueError("prompt cannot be empty")
        if len(prompt) > MAX_PROMPT:
            raise ValueError("prompt is %d chars; the limit is %d" % (len(prompt), MAX_PROMPT))
        agent = (self.agent or "").strip().lower()
        if agent not in AGENTS:
            raise ValueError("unknown agent %r -- choose one of %s" % (self.agent, ", ".join(AGENTS)))
        mode = (self.mode or "execute").strip().lower()
        if mode not in MODES:
            raise ValueError("unknown mode %r -- choose one of %s" % (self.mode, ", ".join(MODES)))
        cwd = jail_work_dir(self.cwd)
        try:
            timeout = int(self.timeout)
        except (TypeError, ValueError):
            raise ValueError("timeout must be a whole number of seconds")
        resumable = bool(self.multi_turn or self.resume_session_id)
        ceiling = runner.MAX_TIMEOUT_MULTI_TURN if resumable else runner.MAX_TIMEOUT
        if timeout < runner.MIN_TIMEOUT or timeout > ceiling:
            extra = ("" if resumable else "; up to %d is allowed with multi_turn=True or on a "
                     "resumed turn" % runner.MAX_TIMEOUT_MULTI_TURN)
            raise ValueError("timeout %d is outside %d-%d s%s"
                             % (timeout, runner.MIN_TIMEOUT, ceiling, extra))
        if resumable and agent != "claude_code":
            raise ValueError("multi_turn and resume are claude_code only")
        try:
            wait_s = int(self.wait_s or 0)
        except (TypeError, ValueError):
            raise ValueError("wait_s must be a whole number of seconds")
        if not 0 <= wait_s <= MAX_ADMISSION_WAIT:
            raise ValueError("wait_s %d is outside 0-%d s" % (wait_s, MAX_ADMISSION_WAIT))
        effort = normalise_effort(self.effort)
        budget = self.max_budget_usd
        if budget is not None and not (0.01 <= float(budget) <= 50.0):
            raise ValueError("max_budget_usd must be between 0.01 and 50")
        profile, config_dir = None, None
        if agent == "claude_code":
            profile, config_dir, err = resolve_profile(self.profile)
            if err:
                raise ValueError(err)
        elif self.profile and self.profile.strip():
            raise ValueError("profile applies to claude_code only")
        return replace(self, prompt=prompt, agent=agent, mode=mode, cwd=cwd, timeout=timeout, wait_s=wait_s,
                       effort=effort, profile=profile, config_dir=config_dir,
                       allowed_tools=[t for t in (self.allowed_tools or []) if t and t.strip()] or None)

    def full_prompt(self) -> str:
        """The task as the agent receives it: bounded-plan constraints, then the mode prefix."""
        task = BoundedPlan(**self.plan).to_constrained_prompt() if self.plan else self.prompt
        return MODE_PREFIX[self.mode] + task


# --------------------------------------------------------------------------- registry

def _prune() -> None:
    """Keep the newest MAX_JOB_HISTORY finished jobs; running jobs are never pruned."""
    done = [(jid, j) for jid, j in JOBS.items() if j["status"] not in ("running", WAITING)]
    if len(done) > MAX_JOB_HISTORY:
        done.sort(key=lambda x: x[1]["start_time"])
        for jid, _ in done[:len(done) - MAX_JOB_HISTORY]:
            del JOBS[jid]


def _new_job(req: DispatchRequest, status: str = "running") -> Tuple[str, Dict[str, Any]]:
    job_id = "forge-%s" % uuid.uuid4().hex[:8]
    label = (req.label or req.prompt[:80]).strip()
    job = {
        "job_id": job_id,
        "status": status,
        "started": status == "running",
        "agent": req.agent,
        "mode": req.mode,
        "profile": req.profile,
        "config_dir": req.config_dir,
        "model": req.model,
        "model_resolved": resolve_claude_model(req.model) if req.agent == "claude_code" else
        (resolve_opencode_model(req.model) if req.agent == "opencode" else req.model),
        "effort": req.effort,
        # The restrictions a resumed turn must inherit (a read-only thread
        # must not come back with full tools).
        "allowed_tools": req.allowed_tools,
        "max_budget_usd": req.max_budget_usd,
        "append_system_prompt": req.append_system_prompt,
        # ONE-SHOT UNLESS ASKED: an unnamed session leaves nothing behind.
        "session_id": req.resume_session_id or (str(uuid.uuid4()) if req.multi_turn else None),
        "resumed_from": req.resume_session_id,
        "multi_turn": bool(req.multi_turn or req.resume_session_id),
        "bounded": req.plan is not None,
        "label": label,
        "base_label": label,
        "turn": 1,
        "prompt": req.prompt[:200],
        "working_directory": req.cwd,
        "start_time": time.time(),
        "end_time": None,
        "elapsed_seconds": 0,
        "output": "",
        "stderr": "",
        "return_code": None,
        "timed_out": False,
        "log_path": os.path.join(log_dir(), "%s.log" % job_id),
        "task": None,
    }
    JOBS[job_id] = job
    return job_id, job


async def dispatch(req: DispatchRequest, base_label: Optional[str] = None,
                   turn: int = 1) -> Dict[str, Any]:
    """Validate, pass the admission guard, start the worker, return immediately."""
    try:
        req = req.validated()
    except ValueError as exc:
        return {"success": False, "status": "refused", "error": str(exc)}
    gate = admission.admit(req.admission_override)
    waiting = not gate["ok"]
    if waiting and not req.wait_s:
        return admission.refusal(gate, req.agent)
    job_id, job = _new_job(req, WAITING if waiting else "running")
    if base_label:
        job["base_label"] = base_label
        job["turn"] = turn
        job["label"] = thread_label(base_label, turn)
    if waiting:
        job.update(wait_s=req.wait_s, waited_s=0.0, readings=gate["readings"],
                   thresholds=gate["thresholds"])
        job["task"] = asyncio.ensure_future(_wait_then_run(job_id, req, _clock()))
    else:
        job["task"] = asyncio.ensure_future(_worker(job_id, req))
    out = {
        "success": True,
        "job_id": job_id,
        "status": WAITING if waiting else "dispatched",
        "agent": req.agent,
        "mode": req.mode,
        "profile": req.profile,
        "label": job["label"],
        "session_id": job["session_id"],
        "bounded": job["bounded"],
    }
    if waiting:
        out.update(readings=gate["readings"], thresholds=gate["thresholds"], wait_s=req.wait_s,
                   message=("Waiting in the background for the resource guard (up to %d s): %s. "
                            "Poll forge_status('%s')." % (req.wait_s, gate["reason"], job_id)))
    else:
        out.update(admission=admission.summary(gate),
                   message=("Running in the background. Poll with forge_status('%s')%s."
                            % (job_id, "; continue it with forge_resume('%s', ...)" % job_id
                               if job["session_id"] else "")))
    return out


# --------------------------------------------------------------------------- waiting for admission

_lock: Optional[asyncio.Lock] = None
_lock_loop: Optional[asyncio.AbstractEventLoop] = None


def _admission_lock() -> asyncio.Lock:
    """One lock per event loop, so waiters re-check and start one at a time: two of them must
    not both read the same free memory and both start on it."""
    global _lock, _lock_loop
    loop = asyncio.get_running_loop()
    if _lock_loop is not loop:
        _lock, _lock_loop = asyncio.Lock(), loop
    return _lock


def _end_waiting(job: Dict[str, Any], status: str, reason: str) -> None:
    if job.get("status") != WAITING:
        return
    job["status"] = status
    job["stderr"] = reason
    job["end_time"] = time.time()
    job["elapsed_seconds"] = round(job["end_time"] - job["start_time"], 1)
    _prune()


async def _wait_then_run(job_id: str, req: DispatchRequest, started_at: float) -> None:
    """Re-check the guard until it passes or wait_s has gone, then run (or end) the job.

    The deadline is measured on a monotonic clock and wins over a late pass, so a job never
    starts after the time the caller allowed.
    """
    job = JOBS[job_id]
    try:
        while job["status"] == WAITING:
            waited = min(req.wait_s, max(0.0, _clock() - started_at))
            job["waited_s"] = round(waited, 1)
            if waited >= req.wait_s:
                _end_waiting(job, "refused_admission", "not started: the resource guard did "
                             "not pass within %d s" % req.wait_s)
                return
            await _sleep(min(ADMISSION_POLL_S, req.wait_s - waited))
            async with _admission_lock():
                if _clock() - started_at >= req.wait_s:
                    continue
                gate = admission.admit(req.admission_override)
                job["readings"], job["thresholds"] = gate["readings"], gate["thresholds"]
                if gate["ok"]:
                    job.update(status="running", started=True, start_time=time.time(),
                               admission=admission.summary(gate))
    except asyncio.CancelledError:
        _end_waiting(job, "cancelled", "the admission wait was cancelled")
        raise
    await _worker(job_id, req)


async def abandon_waiting() -> None:
    """At shutdown: end every job still waiting, so none is left 'waiting' for good."""
    tasks = []
    for job in list(JOBS.values()):
        if job.get("status") == WAITING:
            _end_waiting(job, "abandoned_waiting", "the server shut down while the job waited")
            task = job.get("task")
            if task is not None and not task.done():
                task.cancel()
                tasks.append(task)
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)


# --------------------------------------------------------------------------- the worker

async def _run_claude(job: Dict[str, Any], req: DispatchRequest) -> Dict[str, Any]:
    cli = await runner.detect_cli(runner.claude_candidates(), "--version")
    if not cli:
        return {"success": False, "return_code": -1, "stdout": "", "timed_out": False,
                "stderr": "Claude Code not found. Install: npm install -g @anthropic-ai/claude-code "
                          "(or set FORGE_CLAUDE_BIN)."}
    ok, detail = await asyncio.to_thread(verify_profile, req.profile, cli)
    job["profile_verified"] = bool(ok)
    job["profile_detail"] = detail
    if not ok:
        return {"success": False, "return_code": -1, "stdout": "", "stderr": detail, "timed_out": False}
    args = runner.build_claude_args(
        cli, model=req.model, allowed_tools=req.allowed_tools,
        append_system_prompt=req.append_system_prompt, max_budget_usd=req.max_budget_usd,
        effort=req.effort, session_id=None if req.resume_session_id else job.get("session_id"),
        resume_session_id=req.resume_session_id)
    env = {"CLAUDE_CONFIG_DIR": req.config_dir} if req.config_dir else None
    return await runner.run_agent(args, cwd=req.cwd, timeout=req.timeout, env_override=env,
                                  log_path=job["log_path"], use_job_object=True,
                                  stdin_text=req.full_prompt())


async def _run_copilot(job: Dict[str, Any], req: DispatchRequest) -> Dict[str, Any]:
    cli = await runner.detect_cli(runner.copilot_candidates(), "--help")
    if not cli:
        return {"success": False, "return_code": -1, "stdout": "", "timed_out": False,
                "stderr": "GitHub Copilot CLI not found. Install: npm install -g @github/copilot "
                          "(or set FORGE_COPILOT_BIN)."}
    task = req.full_prompt()
    if task.startswith("-"):
        task = "Task: " + task  # a leading "-" would be parsed as an option
    if runner.IS_WINDOWS and len(task) > COPILOT_WINDOWS_MAX:
        return {"success": False, "return_code": -1, "stdout": "", "timed_out": False,
                "stderr": "task is %d chars; Copilot takes it on the command line, which Windows "
                          "caps near 32k. Shorten it or point the agent at a file." % len(task)}
    args = list(cli) + ["-p", task, "--silent"]
    if req.model:
        args += ["--model", req.model]
    if req.allowed_tools:
        for tool in req.allowed_tools:
            args += ["--allow-tool", tool]
    else:
        args.append("--allow-all-tools")
    return await runner.run_agent(args, cwd=req.cwd, timeout=req.timeout,
                                  log_path=job["log_path"], use_job_object=True)


def _post_json(url: str, body: Dict[str, Any], timeout: float) -> Dict[str, Any]:
    data = json.dumps(body).encode("utf-8")
    request = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"},
                                     method="POST")
    with urllib.request.urlopen(request, timeout=timeout) as resp:  # noqa: S310 local server
        raw = resp.read().decode("utf-8", errors="replace")
    try:
        parsed = json.loads(raw)
    except ValueError:
        return {"_raw": raw}
    return parsed if isinstance(parsed, dict) else {"_raw": raw}


async def _run_opencode(job: Dict[str, Any], req: DispatchRequest) -> Dict[str, Any]:
    """OpenCode through its HTTP server (``opencode serve``), OPENCODE_SERVER_URL."""
    base = os.environ.get("OPENCODE_SERVER_URL", "http://127.0.0.1:4096").rstrip("/")
    start = time.time()
    model = resolve_opencode_model(req.model)
    prompt = "Working directory: %s\n\n%s" % (req.cwd, req.full_prompt())
    body: Dict[str, Any] = {"parts": [{"type": "text", "text": prompt}]}
    provider, _, model_id = model.partition("/")
    body["model"] = ({"providerID": provider, "modelID": model_id} if model_id
                     else {"providerID": "openrouter", "modelID": model})
    try:
        session = await asyncio.wait_for(
            asyncio.to_thread(_post_json, base + "/session", {"projectID": "global"}, 15), timeout=20)
        sid = session.get("id") or session.get("session_id") or ""
        if not sid:
            raise ValueError("OpenCode server returned no session id")
        resp = await asyncio.wait_for(
            asyncio.to_thread(_post_json, "%s/session/%s/message" % (base, sid), body, req.timeout),
            timeout=req.timeout + 10)
    except asyncio.TimeoutError:
        return {"success": False, "return_code": -1, "stdout": "", "timed_out": True,
                "stderr": "OpenCode timed out after %ds" % req.timeout,
                "elapsed_seconds": round(time.time() - start, 1)}
    except (OSError, ValueError, urllib.error.URLError) as exc:
        return {"success": False, "return_code": -1, "stdout": "", "timed_out": False,
                "stderr": "OpenCode server at %s: %s: %s (start it with `opencode serve "
                          "--port 4096`)" % (base, type(exc).__name__, str(exc)[:200]),
                "elapsed_seconds": round(time.time() - start, 1)}
    texts = [p.get("text", "") for p in resp.get("parts", []) if isinstance(p, dict)
             and p.get("type") == "text"]
    info = resp.get("info") if isinstance(resp.get("info"), dict) else {}
    if info.get("modelID"):
        job["model_reported"] = "%s/%s" % (info.get("providerID", "?"), info["modelID"])
    if isinstance(info.get("cost"), (int, float)):
        job["cost_usd"] = info["cost"]
    out = "\n".join(texts) if texts else resp.get("_raw", json.dumps(resp))
    try:
        os.makedirs(os.path.dirname(job["log_path"]), exist_ok=True)
        with open(job["log_path"], "a", encoding="utf-8", errors="replace") as fh:
            fh.write(out + "\n")
    except OSError:
        pass
    return {"success": True, "return_code": 0, "stdout": out[:runner.MAX_OUTPUT_LENGTH],
            "stderr": "", "timed_out": False, "elapsed_seconds": round(time.time() - start, 1)}


_RUNNERS = {"claude_code": _run_claude, "copilot": _run_copilot, "opencode": _run_opencode}


async def _worker(job_id: str, req: DispatchRequest) -> None:
    """Run the agent and store the result; always leaves one terminal ledger row."""
    job = JOBS[job_id]
    raw_stdout = ""
    try:
        result = await _RUNNERS[req.agent](job, req)
        raw_stdout = str(result.get("stdout") or "")
        if req.agent == "claude_code" and raw_stdout:
            parsed = ledger.parse_stream_json(raw_stdout)
            job["output"] = parsed["text"] or raw_stdout
            job["cost_usd"] = parsed["cost_usd"]
            job["num_turns"] = parsed["num_turns"]
            job["stop_reason"] = parsed["stop_reason"]
            job["tools_used"] = parsed["tools_used"]
            # Provisional: replaced from the full log in finalize_job_ledger.
            job["result_text"] = parsed.get("result_text")
            job["last_assistant_text"] = parsed.get("last_assistant_text")
            if parsed.get("is_error"):
                result["success"] = False
        else:
            job["output"] = raw_stdout
        job["stderr"] = str(result.get("stderr") or "")
        job["return_code"] = result.get("return_code", -1)
        job["timed_out"] = bool(result.get("timed_out"))
        if result.get("job_killed"):
            job["job_killed"] = result["job_killed"]
        if job["timed_out"]:
            job["status"] = "timeout"
        elif result.get("success"):
            job["status"] = "completed"
        else:
            job["status"] = "failed"
    except asyncio.CancelledError:
        job["status"] = "cancelled"
    except Exception as exc:  # noqa: BLE001  the worker boundary: any error ends the job, not the server
        job["status"] = "failed"
        job["stderr"] = "%s: %s" % (type(exc).__name__, exc)
    finally:
        job["end_time"] = time.time()
        job["elapsed_seconds"] = round(job["end_time"] - job["start_time"], 1)
        if job.get("status") == "running":
            job["status"] = "failed"  # never write the non-terminal word to the ledger
        ledger.finalize_job_ledger(job, raw_stdout)
        _prune()


# --------------------------------------------------------------------------- reading jobs

def _from_ledger(job_id: str) -> Optional[Dict[str, Any]]:
    rows, _ = ledger.read_ledger()
    for row in reversed(rows):
        if row.get("job_id") == job_id:
            return row
    return None


def job_status(job_id: str, tail_chars: int = 2000, raw: bool = False) -> Dict[str, Any]:
    """A job's state. Running: elapsed and the live log tail. Finished: the final answer."""
    job = JOBS.get(job_id)
    if job is None:
        row = _from_ledger(job_id)
        if row is None:
            return {"error": "job %r not found" % job_id, "recent_jobs": list(JOBS)[-10:]}
        return {"job_id": job_id, "status": row.get("status"), "source": "ledger",
                "note": "this job finished before the server restarted; its output is in "
                        "the job log if it still exists",
                "log_path": os.path.join(log_dir(), "%s.log" % job_id),
                "ledger_row": row}
    running = job["status"] == "running"
    elapsed = round(time.time() - job["start_time"], 1) if running else job.get("elapsed_seconds", 0)
    out: Dict[str, Any] = {
        "job_id": job_id, "status": job["status"], "agent": job["agent"], "mode": job["mode"],
        "profile": job.get("profile"), "label": job["label"], "elapsed_seconds": elapsed,
        "timed_out": job.get("timed_out", False), "bounded": job.get("bounded", False),
        "session_id": job.get("session_id"),
    }
    cap = max(1, int(tail_chars))
    if job["status"] == WAITING:
        out.update(readings=job.get("readings"), thresholds=job.get("thresholds"),
                   waited_s=job.get("waited_s", 0), wait_s=job.get("wait_s"),
                   elapsed_seconds=round(time.time() - job["start_time"], 1),
                   message="Waiting for the resource guard to pass. Poll again later.")
        return out
    if running:
        tail = ""
        try:
            with open(job["log_path"], "r", encoding="utf-8", errors="replace") as fh:
                tail = fh.read()[-cap:]
        except OSError:
            tail = ""
        if tail:
            out["output_tail"] = tail
        out["log_path"] = job["log_path"]
        out["message"] = "Still running (%.0fs elapsed). Poll again later." % elapsed
        return out
    if raw:
        out["output"] = (job.get("output") or "")[:runner.MAX_OUTPUT_LENGTH]
    else:
        out.update(ledger.finished_output_view(job, cap, runner.MAX_OUTPUT_LENGTH))
    if job.get("stderr"):
        out["stderr"] = job["stderr"][:4000]
    for key in ("return_code", "cost_usd", "num_turns", "stop_reason", "model_reported",
                "profile_detail", "job_killed"):
        if job.get(key) is not None:
            out[key] = job[key]
    out["log_path"] = job["log_path"]
    return out


def list_jobs() -> Dict[str, Any]:
    """Every job in memory, newest last, with counts."""
    jobs = []
    for jid, job in JOBS.items():
        running = job["status"] == "running"
        jobs.append({
            "job_id": jid, "status": job["status"], "agent": job["agent"], "mode": job["mode"],
            "label": job["label"], "bounded": job.get("bounded", False),
            "elapsed_seconds": round(time.time() - job["start_time"], 1) if running
            else job.get("elapsed_seconds", 0),
        })
    return {
        "total": len(jobs),
        "running": sum(1 for j in jobs if j["status"] == "running"),
        "waiting": sum(1 for j in jobs if j["status"] == WAITING),
        "completed": sum(1 for j in jobs if j["status"] == "completed"),
        "failed": sum(1 for j in jobs if j["status"] in ("failed", "timeout", "cancelled",
                                                   "refused_admission", "abandoned_waiting")),
        "jobs": jobs,
    }


# --------------------------------------------------------------------------- resume and sessions

#: A resumed turn needs a real instruction: "ok" or "continue" is almost always a slip
#: (a scripted call with an empty variable) and still starts and bills a full turn.
MIN_RESUME_PROMPT = 20
PLACEHOLDER_PROMPTS = frozenset({"noop", "continue", "test", "ok", "x"})

#: A thread's name is capped so the shown label stays one line.
BASE_LABEL_MAX = 80


def label_lineage(record: Dict[str, Any], fallback: str = "") -> Tuple[str, int]:
    """(base_label, turn) for a job record or ledger row.

    The shown label is DERIVED from these two fields ("<base> #<n>"), never
    built by prefixing the previous label: that decays into
    "resume: resume: resume: ..." and threads can no longer be found by name.
    """
    base = record.get("base_label")
    turn = record.get("turn")
    if base and isinstance(turn, int) and not isinstance(turn, bool) and turn >= 1:
        return str(base)[:BASE_LABEL_MAX], turn
    return (str(record.get("label") or "").strip() or fallback)[:BASE_LABEL_MAX], 1


def thread_label(base_label: str, turn: int) -> str:
    """The label a caller sees: the base for turn 1, '<base> #<n>' after."""
    return base_label if turn <= 1 else "%s #%d" % (base_label, turn)


#: What a resumed turn takes from the job it continues.
_CARRIED = ("session_id", "profile", "working_directory", "label", "base_label", "turn", "mode",
            "allowed_tools", "max_budget_usd", "append_system_prompt")


def find_job_record(job_id: str) -> Optional[Dict[str, Any]]:
    """The dispatch details needed to continue a job: from memory, else from the ledger.

    The ledger fallback is the point: without it "resume" would mean "resume,
    unless the server restarted".
    """
    live = JOBS.get(job_id)
    if live and live.get("session_id"):
        rec = {k: live.get(k) for k in _CARRIED}
        rec["model"] = live.get("model")
        rec["source"] = "memory"
        return rec
    rows, _ = ledger.read_ledger()
    for row in reversed(rows):
        if row.get("job_id") == job_id and row.get("session_id"):
            rec = {k: row.get(k) for k in _CARRIED}
            rec["model"] = row.get("model_requested") or row.get("model")
            rec["source"] = "ledger"
            return rec
    return None


async def resume(job_id: str, prompt: str, timeout: int = runner.DEFAULT_TIMEOUT,
                 model: str = "", effort: str = "", profile: str = "",
                 admission_override: bool = False, wait_s: int = 0) -> Dict[str, Any]:
    """Continue a multi_turn claude_code job with its context intact.

    The profile is NOT a choice here: a session lives inside one config home,
    so the turn runs on the profile the job ran on. A ``profile`` that
    contradicts the record is refused -- resuming elsewhere finds nothing, or
    starts a new session on the wrong subscription and looks like it worked.
    """
    if len(prompt.strip()) < MIN_RESUME_PROMPT or prompt.strip().lower() in PLACEHOLDER_PROMPTS:
        return {"success": False, "status": "refused_resume_prompt", "error": (
            "resume refused: give a meaningful instruction of at least %d characters, not a "
            "placeholder. A resumed turn is billed like any other." % MIN_RESUME_PROMPT)}
    record = find_job_record(job_id)
    if not record:
        return {"success": False, "error": (
            "no session recorded for job %r. Either the id is wrong or the job was one-shot "
            "(dispatch with multi_turn=True to make a job resumable). Dispatch a fresh job and "
            "point it at whatever the first run left behind." % job_id)}
    recorded = str(record.get("profile") or default_profile()).lower()
    if profile and profile.strip().lower() != recorded:
        return {"success": False, "error": (
            "job %r ran on profile %r; refusing to resume it as %r. A session lives in one "
            "config home." % (job_id, recorded, profile))}
    busy = [(jid, j["status"]) for jid, j in JOBS.items()
            if j.get("session_id") == record["session_id"] and j.get("status") in ("running", WAITING)]
    if busy:
        return {"success": False, "status": "refused_resume_busy", "error": (
            "the thread is still %s as %s; wait for it to finish (forge_status) before "
            "resuming -- two turns at once would write one session."
            % ("waiting for admission" if busy[0][1] == WAITING else "running", busy[0][0]))}
    live = JOBS.get(job_id)
    if live is not None and live.get("started") is False:
        return {"success": False, "status": "refused_resume_not_started", "error": (
            "job %r never started (its status is %s), so there is no session to resume; "
            "dispatch it again" % (job_id, live["status"]))}
    if not record.get("working_directory"):
        return {"success": False, "error": "job %r has no working directory on record; dispatch "
                                           "a fresh job instead" % job_id}
    base, prev_turn = label_lineage(record, fallback=job_id)
    req = DispatchRequest(prompt=prompt, cwd=record["working_directory"], agent="claude_code",
                          mode=record.get("mode") or "execute", profile=recorded,
                          model=(model or record.get("model") or None),
                          effort=effort or None, resume_session_id=record["session_id"],
                          timeout=timeout, admission_override=admission_override,
                          wait_s=wait_s, allowed_tools=record.get("allowed_tools") or None,
                          max_budget_usd=record.get("max_budget_usd"),
                          append_system_prompt=record.get("append_system_prompt") or None)
    result = await dispatch(req, base_label=base, turn=prev_turn + 1)
    if result.get("success"):
        result.update({"base_label": base, "turn": prev_turn + 1, "resumed_job_id": job_id,
                       "resumed_session_id": record["session_id"],
                       "session_found_in": record["source"]})
    return result


def sessions(profile: str = "", limit: int = 25, label: str = "") -> Dict[str, Any]:
    """The resumable threads (multi_turn jobs), from the ledger and memory, newest first."""
    seen: Dict[str, Dict[str, Any]] = {}
    rows, _ = ledger.read_ledger()
    for row in rows:
        if not row.get("session_id"):
            continue
        base, turn = label_lineage(row)
        seen[str(row.get("job_id") or row["session_id"])] = {
            "job_id": row.get("job_id"), "session_id": row["session_id"],
            "profile": row.get("profile"), "model": row.get("model"), "label": row.get("label"),
            "base_label": base, "turn": turn, "working_directory": row.get("working_directory"),
            "last_ts": row.get("ts"), "status": row.get("status"), "source": "ledger"}
    for jid, job in JOBS.items():
        if not job.get("session_id"):
            continue
        base, turn = label_lineage(job)
        seen[jid] = {
            "job_id": jid, "session_id": job["session_id"], "profile": job.get("profile"),
            "model": job.get("model_reported") or job.get("model_resolved"), "label": job.get("label"),
            "base_label": base, "turn": turn, "working_directory": job.get("working_directory"),
            "last_ts": job.get("end_time") or job.get("start_time"), "status": job.get("status"),
            "source": "memory"}
    out = list(seen.values())
    if profile and profile.strip():
        want = profile.strip().lower()
        out = [r for r in out if str(r.get("profile") or "").lower() == want]
    if label and label.strip():
        needle = label.strip().lower()
        out = [r for r in out if needle in str(r.get("label") or "").lower()
               or needle in str(r.get("base_label") or "").lower()]
    out.sort(key=lambda r: r.get("last_ts") or 0, reverse=True)
    out = out[:max(1, int(limit or 25))]
    return {"success": True, "open_sessions": len(out), "sessions": out,
            "note": "only multi_turn jobs appear here; continue one with "
                    "forge_resume(job_id, 'next instruction')."}


def cost_report(group_by: str = "model", limit: int = 0, model: str = "",
                profile: str = "") -> Dict[str, Any]:
    """Ledger totals grouped by one key, optionally filtered by model substring and profile."""
    if group_by not in ledger.GROUP_KEYS:
        return {"success": False, "error": "cannot group by %r -- use %s"
                                           % (group_by, ", ".join(ledger.GROUP_KEYS))}
    rows, skipped = ledger.read_ledger(limit=limit or None)
    if model:
        needle = model.strip().lower()
        rows = [r for r in rows if needle in str(r.get("model") or "").lower()]
    if profile:
        want = profile.strip().lower()
        rows = [r for r in rows if str(r.get("profile") or "").lower() == want]
    groups = ledger.summarise_ledger(rows, group_by=group_by)
    return {
        "success": True, "ledger": ledger.ledger_path(), "rows_considered": len(rows),
        "malformed_lines_skipped": skipped, "group_by": group_by, "groups": groups,
        "total_cost_usd": round(sum(g["cost_usd"] for g in groups.values()), 6),
        "note": "cost_usd is what each CLI reported; a group whose priced_runs is below runs "
                "had runs that reported no cost (Copilot and subscription-billed runs may not).",
    }


async def wait_for(job_id: str, timeout: float) -> None:
    """Wait for a job's worker to finish (bounded); used by the blocking forge_run."""
    job = JOBS.get(job_id)
    task = job.get("task") if job else None
    if task is None:
        return
    try:
        await asyncio.wait_for(asyncio.shield(task), timeout=timeout)
    except asyncio.TimeoutError:
        pass
