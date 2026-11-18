"""Finding the agent CLIs and running them as hardened subprocesses.

Hardening layers in ``run_agent``:
  1. Windows .cmd/.bat shims run through ``cmd /c`` (npm shims break direct exec piping).
  2. A hard timeout, then a graceful kill chain: terminate -> grace -> kill.
  3. A STREAMING WORK-LOG: every stdout/stderr line is appended to the job's
     log as it arrives, so a timeout never loses the work streamed so far.
  4. Lines longer than the stream buffer are dropped with a marker instead of
     failing the job (a large tool result in stream-json can exceed 64 KB).
  5. Output truncation that preserves the LAST line (for stream-json that is
     the result event: cost, turns, answer).
  6. Optional Windows Job Object: every process the agent backgrounds dies
     when the job ends (no-op elsewhere).
"""
from __future__ import annotations

import asyncio
import os
import re
import shutil
import sys
import time
from typing import Dict, List, Optional, Tuple

from . import job_object
from .models import normalise_effort, resolve_claude_model

IS_WINDOWS = sys.platform == "win32"

DEFAULT_TIMEOUT = 1200          # 20 min: deep multi-file builds overrun 5 min
MAX_TIMEOUT = 1800              # one-shot ceiling
MAX_TIMEOUT_MULTI_TURN = 3600   # a multi_turn or resumed turn may run longer:
                                # a supervised thread can be corrected between turns
MIN_TIMEOUT = 30
MAX_OUTPUT_LENGTH = 80_000      # chars kept in memory per job
KILL_GRACE_PERIOD = 5           # seconds between terminate and kill
STREAM_READER_LIMIT = 16 * 1024 * 1024  # asyncio line buffer for agent output

#: After the agent's turn ends, the CLI in --print mode waits this long for its
#: background tasks (subagents, backgrounded tests) and then kills them. Its own
#: default (600 s) can kill legitimate work; the natural limit is the job's own
#: timeout less a margin, so the CLI ends cleanly before the forge's hard kill.
BG_WAIT_ENV = "CLAUDE_CODE_PRINT_BG_WAIT_CEILING_MS"
BG_WAIT_MARGIN_S = 120
BG_WAIT_FLOOR_S = 600

#: After the agent exits, how long a backgrounded child may hold its output
#: pipes open before the job object ends the leftovers.
JOB_PIPE_GRACE_S = 5


def bg_wait_ceiling_ms(timeout: int) -> int:
    """The CLI's background-task wait ceiling for a job of ``timeout`` seconds, in ms."""
    return max(BG_WAIT_FLOOR_S, int(timeout) - BG_WAIT_MARGIN_S) * 1000


def timeout_help(default: int = DEFAULT_TIMEOUT, ceiling: int = MAX_TIMEOUT,
                 multi_turn_ceiling: Optional[int] = MAX_TIMEOUT_MULTI_TURN) -> str:
    """A timeout description BUILT FROM the bounds it describes, so the advice
    a caller reads can never drift from what validation accepts."""
    text = "Hard timeout in seconds (%d-%d; default %d)" % (MIN_TIMEOUT, ceiling, default)
    if multi_turn_ceiling and multi_turn_ceiling != ceiling:
        text += "; up to %d for a multi_turn or resumed job" % multi_turn_ceiling
    return text + ". Budget generously: a too-small budget kills the agent mid-write."


# --------------------------------------------------------------------------- CLI discovery

def claude_candidates() -> List[List[str]]:
    """Claude Code CLI candidates. FORGE_CLAUDE_BIN overrides.

    On Windows the npm shim resolves (see unshim) to the native launcher
    bin/claude.exe, which captures stdout cleanly under asyncio.
    """
    pinned = os.environ.get("FORGE_CLAUDE_BIN", "").strip()
    return [[pinned]] if pinned else [["claude"]]


def opencode_candidates() -> List[List[str]]:
    """OpenCode CLI candidates (used for detection; dispatch goes through its HTTP server)."""
    pinned = os.environ.get("FORGE_OPENCODE_BIN", "").strip()
    return [[pinned]] if pinned else [["opencode"], ["opencode-cli"]]


def copilot_candidates() -> List[List[str]]:
    """GitHub Copilot CLI candidates: the standalone ``copilot`` binary, then ``gh copilot``."""
    pinned = os.environ.get("FORGE_COPILOT_BIN", "").strip()
    if pinned:
        return [[pinned]]
    return [["copilot"], ["gh", "copilot", "--"]]


#: npm's Windows shims end with the real target: "%dp0%\node_modules\...\<target>" %*
_SHIM_TARGET = re.compile(r'"%dp0%[\\/](node_modules[^"]+)"')
#: Characters cmd.exe acts on even inside quotes, plus the line breaks that end a cmd line.
_CMD_UNSAFE = re.compile(r'[\r\n"%!^&|<>()]|[^\x00-\x7f]')


def _is_shim(exe: str) -> bool:
    return IS_WINDOWS and exe.lower().endswith((".cmd", ".bat"))


def unshim(path: str) -> Optional[List[str]]:
    """The argv prefix an npm .cmd shim would run, so the target runs WITHOUT cmd.exe.

    Through ``cmd /c`` a prompt is re-parsed by the shell: a newline ends the
    command (a multi-line task arrives cut short) and ``& | > %`` act as shell
    syntax. npm shims name their target: a native .exe, or a JS file run by
    node (the shim's own node.exe if present, else node on PATH). None when the
    shim cannot be read or names no target.
    """
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            text = fh.read(8192)
    except OSError:
        return None
    found = _SHIM_TARGET.findall(text)
    if not found:
        return None
    target = os.path.join(os.path.dirname(path), *re.split(r"[\\/]", found[-1]))
    if not os.path.isfile(target):
        return None
    if target.lower().endswith(".exe"):
        return [target]
    local_node = os.path.join(os.path.dirname(path), "node.exe")
    node = local_node if os.path.isfile(local_node) else shutil.which("node")
    return [node, target] if node else None


def _shell_line(args: List[str]) -> str:
    """A ``cmd /c`` line for a shim that could not be resolved (arguments already checked safe)."""
    return "cmd /c " + " ".join('"%s"' % a if " " in a else a for a in args)


def resolve_argv(args: List[str]) -> Tuple[List[str], bool, Optional[str]]:
    """(argv, needs_shell, refusal). A Windows shim is replaced by its target when possible;
    otherwise it may run through cmd only if no argument contains cmd syntax or a line break."""
    if not args or not _is_shim(args[0]):
        return list(args), False, None
    direct = unshim(args[0])
    if direct:
        return direct + list(args[1:]), False, None
    if any(_CMD_UNSAFE.search(a) for a in args[1:]):
        return list(args), True, (
            "refusing to pass this task through cmd.exe: %s is a .cmd/.bat shim this forge could "
            "not resolve, and the task contains a line break or one of \" %% ! ^ & | < > that "
            "cmd would treat as syntax. Point the FORGE_*_BIN variable at the real executable."
            % os.path.basename(args[0]))
    return list(args), True, None


async def detect_cli(candidates: List[List[str]], probe_flag: str = "--version") -> Optional[List[str]]:
    """The first candidate that exists and answers ``probe_flag`` with exit 0, else None.

    communicate() drains both pipes, so a child that fills a pipe buffer
    cannot deadlock the probe.
    """
    for cmd_base in candidates:
        found = shutil.which(cmd_base[0])
        if not (found or os.path.isfile(cmd_base[0])):
            continue
        # A bare name becomes its full path; a Windows .cmd shim becomes its
        # target, so later runs never go through cmd.exe.
        cmd_base = [found or cmd_base[0]] + list(cmd_base[1:])
        if _is_shim(cmd_base[0]):
            direct = unshim(cmd_base[0])
            if direct:
                cmd_base = direct + cmd_base[1:]
        exe = cmd_base[0]
        try:
            if _is_shim(exe):
                proc = await asyncio.create_subprocess_shell(
                    _shell_line([*cmd_base, probe_flag]), stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE, stdin=asyncio.subprocess.DEVNULL)
            else:
                proc = await asyncio.create_subprocess_exec(
                    *cmd_base, probe_flag, stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE, stdin=asyncio.subprocess.DEVNULL)
            try:
                await asyncio.wait_for(proc.communicate(), timeout=10)
            except asyncio.TimeoutError:
                try:
                    proc.kill()
                    await proc.wait()
                except ProcessLookupError:
                    pass
                continue
            if proc.returncode == 0:
                return cmd_base
        except OSError:
            continue
    return None


# --------------------------------------------------------------------------- argv

def build_claude_args(cli_base: List[str], *,
                      model: Optional[str] = None,
                      allowed_tools: Optional[List[str]] = None,
                      append_system_prompt: Optional[str] = None,
                      max_budget_usd: Optional[float] = None,
                      effort: Optional[str] = None,
                      session_id: Optional[str] = None,
                      resume_session_id: Optional[str] = None,
                      permission_mode: Optional[str] = None) -> List[str]:
    """The argv for a one-shot ``claude --print`` dispatch.

    Tool posture: a permission mode or an allowlist restricts the agent;
    with neither, the agent runs with --dangerously-skip-permissions (full
    autonomy inside the work jail), the forge's long-standing default.

    The task is NOT in argv: run_agent pipes it on stdin. In argv a task that
    begins with "-" is parsed as an option (a bulleted task fails; a task that
    IS a flag changes the posture), and Windows caps a command line at about
    32k characters.

    Sessions: naming (--session-id) or resuming (--resume) a session is what
    makes a job continuable. Either one replaces --no-session-persistence;
    passing both would produce a session id that names nothing.
    """
    args = list(cli_base) + ["--print", "--output-format", "stream-json", "--verbose"]
    if permission_mode:
        args += ["--permission-mode", permission_mode]
    for tool in allowed_tools or []:
        args += ["--allowedTools", tool]
    if not allowed_tools and not permission_mode:
        args.append("--dangerously-skip-permissions")
    resolved = resolve_claude_model(model)
    if resolved:
        args += ["--model", resolved]
    level = normalise_effort(effort)
    if level:
        args += ["--effort", level]
    if append_system_prompt:
        args += ["--append-system-prompt", append_system_prompt]
    if resume_session_id:
        args += ["--resume", resume_session_id]
    elif session_id:
        args += ["--session-id", session_id]
    else:
        args.append("--no-session-persistence")
    if max_budget_usd is not None:
        args += ["--max-budget-usd", str(max_budget_usd)]
    return args


# --------------------------------------------------------------------------- environment

def agent_env(timeout: int, env_override: Optional[Dict[str, str]] = None) -> Dict[str, str]:
    """The child's environment: the server's, plus what agent CLIs need to run headless."""
    env = os.environ.copy()
    if IS_WINDOWS:
        git_bash = os.path.join(os.environ.get("ProgramFiles", r"C:\Program Files"), "Git", "bin", "bash.exe")
        if "CLAUDE_CODE_GIT_BASH_PATH" not in env and os.path.isfile(git_bash):
            env["CLAUDE_CODE_GIT_BASH_PATH"] = git_bash
        # A server spawned by a desktop app can inherit a PATH without the
        # Windows shell directories; an agent then cannot run git or tests.
        sysroot = os.environ.get("SystemRoot", r"C:\Windows")
        need = [os.path.join(sysroot, "System32"),
                os.path.join(sysroot, "System32", "WindowsPowerShell", "v1.0")]
        have = [p.lower().rstrip("\\") for p in env.get("PATH", "").split(os.pathsep) if p]
        env["PATH"] = os.pathsep.join([env.get("PATH", "")] + [p for p in need if p.lower() not in have])
    env.setdefault("NODE_OPTIONS", "--max-old-space-size=4096")
    # A nested Claude Code refuses to start when it sees its parent's marker.
    env.pop("CLAUDECODE", None)
    env["DISABLE_AUTOUPDATER"] = "1"
    env.setdefault(BG_WAIT_ENV, str(bg_wait_ceiling_ms(timeout)))
    if env_override:
        env.update(env_override)
    return env


# --------------------------------------------------------------------------- the runner

def _truncate_keep_last_line(text: str, cap: int = MAX_OUTPUT_LENGTH) -> str:
    """Cut to ``cap`` chars but keep the final line (stream-json's result event)."""
    if len(text) <= cap:
        return text
    last_line = text.rstrip().rsplit("\n", 1)[-1]
    head_room = max(0, cap - len(last_line) - 24)
    return text[:head_room] + "\n...[truncated]...\n" + last_line


def _fail(stderr: str, elapsed: float = 0.0) -> Dict[str, object]:
    return {"success": False, "return_code": -1, "stdout": "", "stderr": stderr,
            "elapsed_seconds": round(elapsed, 1), "timed_out": False}


async def run_agent(args: List[str], cwd: Optional[str] = None, timeout: int = DEFAULT_TIMEOUT,
                    env_override: Optional[Dict[str, str]] = None, log_path: Optional[str] = None,
                    use_job_object: bool = False, stdin_text: Optional[str] = None) -> Dict[str, object]:
    """Run one agent subprocess with the hardening described in the module docstring.

    ``stdin_text`` is written to the child's stdin and then closed (the task
    for ``claude --print``); without it stdin is /dev/null.

    Returns success, return_code, stdout, stderr, elapsed_seconds, timed_out,
    log_path, and job_killed (survivors reaped by the job object) when any.
    """
    env = agent_env(timeout, env_override)
    start = time.time()
    args, needs_shell, refusal = resolve_argv(args)
    if refusal:
        return _fail(refusal)
    stdin = asyncio.subprocess.DEVNULL if stdin_text is None else asyncio.subprocess.PIPE
    try:
        if needs_shell:
            proc = await asyncio.create_subprocess_shell(
                _shell_line(args), stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                stdin=stdin, cwd=cwd, env=env, limit=STREAM_READER_LIMIT)
        else:
            proc = await asyncio.create_subprocess_exec(
                *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                stdin=stdin, cwd=cwd, env=env, limit=STREAM_READER_LIMIT)
    except FileNotFoundError:
        return _fail("Command not found: %s" % (args[0] if args else "(empty)"))
    except OSError as exc:
        return _fail("Execution error: %s: %s" % (type(exc).__name__, exc), time.time() - start)

    jobobj = job_object.JobObject.open(proc.pid, log_path) if use_job_object else None
    if stdin_text is not None and proc.stdin is not None:
        try:
            proc.stdin.write(stdin_text.encode("utf-8"))
            await proc.stdin.drain()
        except (BrokenPipeError, ConnectionResetError):
            pass  # the child exited early; its output says why
        finally:
            proc.stdin.close()
    stdout_chunks: List[str] = []
    stderr_chunks: List[str] = []
    log_fh = None
    if log_path:
        try:
            os.makedirs(os.path.dirname(log_path), exist_ok=True)
            # newline="": the child's own line endings are written as they came
            # (text mode would turn a Windows "\r\n" into "\r\r\n").
            log_fh = open(log_path, "a", encoding="utf-8", errors="replace", newline="")
        except OSError:
            log_fh = None

    async def _drain(stream: Optional[asyncio.StreamReader], sink: List[str]) -> None:
        if stream is None:
            return
        while True:
            try:
                line = await stream.readline()
            except (asyncio.LimitOverrunError, ValueError):
                # readline() already discarded the oversized chunk; keep going.
                line = b"...[oversized line dropped: exceeded stream buffer limit]...\n"
            if not line:
                break
            text = line.decode("utf-8", errors="replace")
            sink.append(text)
            if log_fh is not None:
                try:
                    log_fh.write(text)
                    log_fh.flush()
                except OSError:
                    pass

    job_killed: List[object] = []

    async def _drain_and_reap() -> None:
        drains = asyncio.ensure_future(asyncio.gather(_drain(proc.stdout, stdout_chunks),
                                                      _drain(proc.stderr, stderr_chunks)))
        if jobobj is not None:
            # A backgrounded child inherits the pipes and holds them open after
            # the agent exits; end the job once the agent is gone. Poll the
            # return code: proc.wait() itself can block until the pipes close.
            while proc.returncode is None and not drains.done():
                await asyncio.sleep(0.25)
            done, _ = await asyncio.wait({drains}, timeout=JOB_PIPE_GRACE_S)
            if not done:
                job_killed.extend(jobobj.reap(log_path))
        try:
            await drains
        except asyncio.CancelledError:
            drains.cancel()
            raise

    timed_out = False
    try:
        await asyncio.wait_for(_drain_and_reap(), timeout=timeout)
        await asyncio.wait_for(proc.wait(), timeout=KILL_GRACE_PERIOD + 5)
    except asyncio.TimeoutError:
        timed_out = True
        try:
            proc.terminate()
            try:
                await asyncio.wait_for(proc.wait(), timeout=KILL_GRACE_PERIOD)
            except asyncio.TimeoutError:
                proc.kill()
                await asyncio.wait_for(proc.wait(), timeout=5)
        except ProcessLookupError:
            pass
    finally:
        # Cancelled (the server is shutting down) or anything unexpected: the
        # agent must not outlive the job. The job object covers its children
        # on Windows; elsewhere the agent itself is killed here.
        if proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
        if log_fh is not None:
            try:
                log_fh.close()
            except OSError:
                pass
        if jobobj is not None:
            job_killed.extend(jobobj.reap(log_path))

    elapsed = time.time() - start
    stdout = _truncate_keep_last_line("".join(stdout_chunks)).strip()
    stderr = "".join(stderr_chunks)[:MAX_OUTPUT_LENGTH].strip()
    result: Dict[str, object] = {
        "success": (proc.returncode == 0) and not timed_out,
        "return_code": -1 if timed_out else proc.returncode,
        "stdout": stdout,
        "stderr": stderr,
        "elapsed_seconds": round(elapsed, 1),
        "timed_out": timed_out,
        "log_path": log_path or "",
    }
    if timed_out:
        result["stderr"] = (stderr + "\nTIMEOUT after %.1fs (limit: %ds). Partial output preserved%s."
                            % (elapsed, timeout, (" in " + log_path) if log_path else
                               " in the returned stdout")).strip()
    if job_killed:
        result["job_killed"] = job_killed
    return result
