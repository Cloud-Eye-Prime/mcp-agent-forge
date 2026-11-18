# PLAN_V3 -- what goes into mcp-agent-forge v3

v2 (on `master`) is a 600-line single `server.py`: dispatch, poll, bounded
plans. Since then the forge has been used daily as a private tool and grew
well beyond that. v3 brings the generally useful parts into the public repo
and leaves behind everything tied to one person's setup. The release is
built on `release/v3`.

## Decisions

1. **A package, not one file.** The grown server was too entangled to port as
   a single file. v3 is `forge_mcp/`, one concern per module. The v2 rule
   "keep server.py as a single file" is retired and CLAUDE.md updated. A thin
   root `server.py` keeps v2 client configs (`python server.py`) working.
2. **A stdlib-only core.** Only `forge_mcp/server.py` imports the MCP SDK
   (the official `mcp` package, which ships FastMCP). Every other module,
   and almost every test, runs on bare Python with pytest.
3. **v2 tool names stay** (`forge_dispatch`, `forge_status`, `forge_list`,
   `forge_run`, `forge_plan`, `forge_dispatch_plan`, and the `cwd` argument),
   so v2 users can upgrade without relearning. New tools sit beside them.
4. **The work jail is required configuration.** A default that guesses (the
   home directory, the server's cwd) would hand every agent a key to the
   whole machine. With `FORGE_WORK_ROOTS` unset, every dispatch is refused
   with a message saying how to set it.
5. **Profiles, not an API-key mode.** Any number of named Claude Code config
   homes (`FORGE_PROFILE_<NAME>=<dir>`), each verified as a subscription
   login before use. A home that authenticates by API key is refused.
6. **One state directory**, `~/.mcp-agent-forge/` by default
   (`FORGE_STATE_DIR`), for the cost ledger and the per-job logs.
7. **Overridable model aliases.** `opus`, `sonnet`, `haiku` and `fable` map
   to current public model ids; `FORGE_ALIAS_<NAME>` overrides or adds one,
   so a new model needs no code change.
8. **The ledger records every agent** and the model the CLI says it ran,
   not the one requested.
9. **The task goes to Claude Code on stdin**, not in argv: a task beginning
   with "-" would be parsed as an option, and Windows caps argv near 32k.

## In

| Feature | v3 home |
|---|---|
| Dispatch to Claude Code / Copilot CLI / OpenCode as background jobs | `jobs.py`, `runner.py` |
| Streaming job log, kill chain, oversized-line survival, last-line-preserving truncation | `runner.py` |
| Agent modes (execute / plan / review / validate) | `jobs.py` |
| multi_turn sessions, `forge_resume` (restrictions carried), `forge_sessions`, `base #n` labels | `jobs.py`, `server.py` |
| Named profiles, one `CLAUDE_CONFIG_DIR` each, verified subscription login, optional email pin | `profiles.py` |
| Model aliases and the effort dial | `models.py` |
| Append-only cost ledger, one terminal row per job, partial usage on timeout, `forge_cost_report` | `ledger.py` |
| Final-answer status view instead of the raw stream | `ledger.py` |
| Admission guard (RAM / commit / 5-min CPU / battery), Windows and Linux probes | `admission.py` |
| Windows Job Object reaping, no-op elsewhere | `job_object.py` |
| Background-task wait ceiling for `--print` | `runner.py` |
| Work jail (`FORGE_WORK_ROOTS`, symlinks resolved first) | `jail.py` |
| Reading a delegated agent's branch (`forge_hand_report`) | `hand_report.py` |
| Bounded plans (from v2) | `plan.py` |
| Transcript index with secret scrub, and its Stop hook | `tools/thread_index.py`, `tools/thread_index_hook.py` |
| The zikr recall practice | `skills/zikr/SKILL.md` |
| The queue auditor (read-only guard of the human's asks) | `skills/auditor/SKILL.md` |
| zikr + auditor under `/loop` for long projects | `docs/ANTI_DRIFT_LOOP.md` |
| Tests, including a fake Claude CLI and a scrub test | `tests/` |

## Out (left behind, and why)

| Left out | Why |
|---|---|
| Role and scope envelopes | Personas and scopes named after one person's systems. `append_system_prompt` covers the generic need. |
| Consult tools and mid-task "ask another model" hooks | Tied to a private setup, private keys and a private endpoint. |
| Output synthesis through a second model | Spends a per-token API key on every job. `forge_status` already returns the final answer, not the raw stream. |
| Raw shell, validation, scan, preflight and guide tools | Shell passthroughs and routing guides for one machine. A coding agent already runs commands; a second raw shell widens the attack surface. |
| Detached long-job supervisor and its spool | Built for one machine's long jobs. |
| The fallback ladder to a second agent | Opt-in extra spend; can come later as its own change. |
| Telemetry events | Written to a private dashboard path. |
| A remote bridge's verify protocol | Specific to a private bridge. |
| Review and benchmark experiments, their results and logs | Private experiments and outputs. |
| The private ledger, job logs, backups, config snippets and scratch tests | Private data and machine-specific scaffolding. |
| Thread index: archive and backup to a removable drive, the scheduled task, the pull from a second machine, the knowledge-base feed | Specific to one machine's storage and a private knowledge base. |
| Thread index: the private state page | Replaced by a generic `state` page (index stats, recent rulings, optional repos). |

Nothing private had to ship for an included feature to work.

## The scrub

Before every commit, every file git tracks plus untracked files is checked
for:

- the owner's personal names, handles and email address;
- private host names, tailnet addresses (the shared CGNAT range) and their DNS names;
- device and volume labels of private machines and drives;
- the names of private projects and platforms;
- home-directory paths on Windows, macOS and Linux, and the Windows
  per-user application-data folder;
- API-key shapes (Anthropic, OpenRouter and similar `sk-` prefixes);
- session UUIDs and any hex run of 32 or more characters.

The concrete word list is the owner's and is NOT written into this repo:
publishing the list would publish the words. `tests/test_scrub.py` holds
the private words only as truncated SHA-256 digests, compared against a
sliding window over every alphanumeric run of every file. The generic shapes
(paths, key prefixes, addresses, UUIDs, hex) are plain patterns. The suite
fails on any hit.

Allowed hits, each justified:

- **The public author name** (as in LICENSE) appears in the LICENSE
  copyright line, the README credit line, the repository URL, and the
  `authors` and URL fields of `pyproject.toml`. This is the identity the repo
  already publishes. The scrub test enforces exactly these places.
- **Example paths** use placeholders (`/home/you/projects`,
  `/path/to/mcp-agent-forge`).

Not covered by the test: prose that describes a private system without
naming it. This plan was reviewed for that by hand.

## Tests

Adapted from the private suites (admission, job object, profiles, models,
resume, ledger, hand_report, thread index), plus new tests for the jail,
profiles from the environment, the worker end to end against a fake Claude
CLI, the tool layer, Windows npm shims, and the scrub. Runner:
`python -m pytest`.
