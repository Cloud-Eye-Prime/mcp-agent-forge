# Changelog

## Unreleased

### Added
- **`wait_s` on `forge_dispatch` and `forge_resume`.** A start the resource
  guard refuses can wait in the background (up to 900 s) instead of bouncing.
  The call returns at once with `waiting_admission`; the guard is re-checked
  every 30 s under a lock; the deadline wins over a late pass; a cancelled
  wait or a server shutdown ends the job. Default 0 keeps today's behaviour.

### Changed
- **Behaviour change: resume refuses a placeholder prompt.** Under 8 characters, or `ok`,
  `continue`, `test`, `noop`, `x`, is refused before anything starts.
- **Resume refuses a thread whose turn is waiting**, and a job that never
  started (it has no session).

### Fixed
- **A git or auth check can no longer hang a call.** The remote lookup in
  `forge_hand_report` runs git with `core.fsmonitor` off, no optional locks
  and stdin closed; a repo that enables the fsmonitor daemon used to keep the
  captured pipes open past the timeout. `gh` and `claude auth status` also
  run with stdin closed.

## 3.0.1

Docs only.

### Changed
- **Auditor guidance.** Running the queue auditor on a long project showed a
  long-lived resumable session is wasteful (each turn re-reads its growing
  history; cost per audit roughly doubled over four turns) and drifts (it
  judged a landing by a remote alone). The skill and the anti-drift guide now
  recommend a fresh read-only session per audit with memory in files, and
  describe a cheaper pattern: code builds an audit pack, one batch call
  judges it, a fetch step appends the ledger rows. The pattern is described,
  not shipped as a tool.

## 3.0.0

A rewrite around what long-running use taught. The server is now a package
(`forge_mcp/`); `python server.py` still works for v2 configs.

### Added
- **Resumable sessions.** `multi_turn=True` on a dispatch names a Claude Code
  session; `forge_resume(job_id, prompt)` continues it, even after a server
  restart. `forge_sessions` lists the threads that can be continued; labels
  read `name`, `name #2`, `name #3`.
- **Profiles.** `FORGE_PROFILE_<NAME>=<config dir>` defines any number of
  Claude Code config homes. Each is verified before use: logged in, on a
  subscription (an API-key login is refused), and as the pinned account
  (`FORGE_EMAIL_<NAME>`). Unknown names are refused, never defaulted.
  `forge_profiles` lists and verifies them.
- **Model aliases and effort.** `opus`, `sonnet`, `haiku`, `fable`, overridable
  with `FORGE_ALIAS_<NAME>`; `effort` passes `--effort` (low to max), checked
  before the job starts.
- **Cost ledger.** One append-only JSONL row per finished job (all agents):
  profile, reported model, effort, tokens, cost, stop reason, partial usage
  for timeouts. `forge_cost_report` groups it by model, profile, effort,
  mode, stop reason, label, agent or status.
- **Resource guard.** Refuses a new job when free RAM, free commit
  (Windows), 5-minute CPU or battery are past configurable limits; Windows
  and Linux probes; `admission_override` per call.
- **Work jail.** `FORGE_WORK_ROOTS` is required; `cwd` must resolve
  (symlinks included) inside it.
- **Windows Job Objects.** Processes an agent leaves running are logged and
  ended with the job. No-op elsewhere.
- **Streaming job logs.** Output is written as it arrives, so a timeout keeps
  the partial work; `forge_status` shows the live tail while running and the
  final answer (not the raw stream) when done.
- **`forge_hand_report`.** Reads a delegated agent's branch through `gh`:
  commits ahead, diffstat, test-summary evidence. "Could not look" is never
  reported as "no work".
- **`forge_agents`.** Reports installed agents and the forge's configuration.
- **Thread index** (`tools/thread_index.py`). Indexes Claude Code transcripts
  into SQLite FTS5 with secret scrubbing: ingest, ranked query, show,
  rulings and lessons, a state page. Includes an optional Stop hook
  (`tools/thread_index_hook.py`).
- **The zikr skill** (`skills/zikr/SKILL.md`). When and how an agent should
  query the index.
- **The auditor skill** (`skills/auditor/SKILL.md`). A read-only multi-turn
  agent that keeps a ledger of the human's words and audits, at stage
  boundaries, that no request was dropped or quietly deprioritized.
- **The anti-drift loop** (`docs/ANTI_DRIFT_LOOP.md`). zikr and the auditor
  together under Claude Code's `/loop`, with a worked prompt and a stop rule.
- **Tests.** A pytest suite, including a fake Claude CLI for end-to-end
  worker tests and a scrub test that keeps personal data out of the repo.

### Changed
- Dependency: the official `mcp` SDK (`mcp>=1.10`) replaces `fastmcp`.
- `forge_dispatch`, `forge_run`, `forge_dispatch_plan`: `cwd` is now
  required and must be inside `FORGE_WORK_ROOTS`; Claude Code and Copilot run
  in `cwd`. OpenCode runs in its own server's directory and is not confined
  by the jail (see the README).
- Claude Code receives the task on stdin, not in argv (a task starting with
  "-" was parsed as an option; Windows caps argv near 32k characters).
- `forge_status` returns the final answer by default; `raw=True` returns the
  full captured output.
- Default timeout is 1200 s (ceiling 1800 s; 3600 s for multi-turn jobs).
  `forge_run` defaults to 300 s.
- Copilot now uses the GitHub Copilot CLI (`copilot -p`, or `gh copilot`).
  OpenCode goes through its HTTP server (`opencode serve`).
- Every dispatch path shares one validation and admission path.

### Removed
- The `ANTHROPIC_API_KEY` / `OPENROUTER_API_KEY` examples from the client
  config. Claude Code runs on subscription logins.

## 0.1.0 (v2)

Bounded Plans (`forge_plan`, `forge_dispatch_plan`) on top of v1's dispatch,
status, list and run tools.
