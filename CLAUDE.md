# CLAUDE.md

This is MCP Agent Forge -- an MCP server that dispatches AI coding agents.

## Structure
- `forge_mcp/` -- the package, one concern per module:
  - `server.py` -- the MCP tools (the only module that imports the MCP SDK).
  - `jobs.py` -- dispatch validation, the background worker, resume, sessions, cost report.
  - `runner.py` -- CLI discovery, argv building, the hardened subprocess runner.
  - `ledger.py` -- the append-only cost ledger, stream-json parsing, the output view.
  - `profiles.py`, `models.py`, `jail.py`, `admission.py`, `job_object.py`,
    `hand_report.py`, `plan.py` -- one feature each.
- `server.py` -- compatibility entry point for v2 client configs.
- `tools/thread_index.py`, `tools/thread_index_hook.py` -- the transcript index and its Stop hook.
- `skills/zikr/SKILL.md` -- the recall practice that uses the index.
- `skills/auditor/SKILL.md` -- how to set up a read-only queue auditor.
- `docs/ANTI_DRIFT_LOOP.md` -- zikr and the auditor in tandem with /loop.
- `docs/PROJECT_MAP.md` -- the project map method: one card per head, derived status, a nightly fidelity check.
- `tests/` -- pytest suite; `tests/test_scrub.py` keeps personal data out of the repo.

## Rules
- Core modules are stdlib-only; only `forge_mcp/server.py` imports `mcp`.
- Every dispatch path goes through `jobs.dispatch()` (one set of checks).
- Tools return JSON strings via `json.dumps()`.
- An unknown name (profile, agent, mode, effort, group) is refused, never defaulted.
- No hardcoded paths, users, hosts or keys; configuration comes from the environment.
- ASCII only in source. No emoji, no curly quotes.
- Run `python -m pytest` before committing; quote the "N passed" line.
