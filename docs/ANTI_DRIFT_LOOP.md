# The anti-drift loop: zikr + the auditor + /loop

A sprawling project (many days, many agents, several compactions) drifts.
No single step is wrong; the sum is a project that no longer does what the
human asked. This document puts three pieces together so the orchestrating
agent can run for a long time without drifting:

| Piece | What it does | Where |
|---|---|---|
| `/loop` (Claude Code) | Runs the orchestrator on its own schedule; it decides when to wake next. | built into Claude Code |
| zikr | The orchestrator returns to the human's actual words at set moments. | [skills/zikr/SKILL.md](../skills/zikr/SKILL.md), `tools/thread_index.py` |
| The queue auditor | A separate read-only agent checks, at stage boundaries, that nothing the human asked for was lost. | [skills/auditor/SKILL.md](../skills/auditor/SKILL.md) |

## The drift it prevents

1. **Dropped asks.** A request made in passing, between two larger tasks, is
   never picked up. *Caught by:* the auditor's ledger (finding DROPPED).
2. **The summary replaces the source.** After a compaction the orchestrator
   works from its own summary, which kept conclusions and lost the wording.
   *Caught by:* zikr right after a compaction; the auditor reads transcripts,
   not summaries.
3. **Repeated or contradicted rulings.** A question the human settled last
   week gets decided again, differently. *Caught by:* zikr before a decision
   that may repeat a past ruling.
4. **Work quietly reordered.** The human's priority slides behind work that
   was easier or more interesting. *Caught by:* the auditor (DEPRIORITIZED
   WITHOUT APPROVAL), and the rule that reordering needs the human's quote.

## Setup (once)

1. Install the forge and set `FORGE_WORK_ROOTS` (see the README).
2. Index the transcripts and keep the index fresh:
   `python tools/thread_index.py ingest`, plus the optional Stop hook
   (`examples/claude-settings-stop-hook.json`).
3. Install the two skills: copy `skills/zikr` and `skills/auditor` into
   `~/.claude/skills/` (or the project's `.claude/skills/`).
4. Set up the auditor as described in the auditor skill (a read-only
   dispatch, started fresh for each audit; its memory is the charter and the
   ledger files), and write the project's stage list somewhere the loop can read it (for example
   `PLAN.md` with one line per stage).

## Each tick

Run `/loop` with no interval, so the orchestrator paces itself, and a
prompt like the one below. Every tick does three things:

1. **Zikr** -- if one of the four moments has come (about to say "I can't find
   it"; the human's memory and the agent's differ; a decision that may repeat
   a ruling; just after a compaction), query the thread index, cite the turn
   and date, and re-check the present.
2. **Check the running jobs** -- `forge_list`, then `forge_status` on any that
   finished; verify a finished job's work with `forge_hand_report` or the
   diff, not its own summary. Relay results to the human in a few lines.
3. **At a stage boundary** (a stage's work landed, or a stage was abandoned),
   run a fresh audit and act on its HIGH findings before starting the next
   stage. Never audit mid-stage.

## Worked example

```
/loop Orchestrate the project in PLAN.md toward its current stage.
Each tick:
1. If the conversation was just compacted, or I am about to re-decide something or
   say I cannot find something, run `python tools/thread_index.py query "<their words>"`
   and cite the turn and date before acting.
2. forge_list; for each finished job, forge_status and verify its branch with
   forge_hand_report. Tell me in 3 lines what landed and what failed.
3. If a stage in PLAN.md just finished: dispatch a FRESH read-only auditor per the
   auditor skill (task: "audit now; landed since last audit: <list>"); do not resume an
   old audit thread. When the audit returns, act on every HIGH finding first and show me the HIGH and MED lines.
4. Otherwise dispatch the next task of the current stage (multi_turn=True), at most
   two jobs running at once.
Never reorder my requests without my quoted approval.
Stop when PLAN.md's last stage is done and the final audit has no HIGH findings.
```

## Wake cadence

Wake for the thing being waited on, not on a timer:

- **A job is running and the forge will report back** -- the orchestrator is
  woken when it can check; schedule only a long fallback (20-30 minutes) in
  case nothing reports.
- **Waiting on something the harness cannot see** (CI, a deploy) -- wake about
  when it should be done: one check at 8 minutes beats eight checks at 1.
- **Nothing running, nothing pending** -- 20-30 minutes, or stop.
- **The auditor** runs on stage boundaries, not on ticks. A tick that runs
  it every time spends money and finds half-finished stages it then reports as
  lost.

## The stop rule

Stop the loop (don't just let it idle) when any of these holds:

- the plan's last stage is done **and** the last audit has no HIGH findings;
- a HIGH finding needs the human's decision and nothing else can proceed
  without it (report it, then stop);
- the same failure repeats on two consecutive ticks (report it, then stop;
  a loop that retries a broken step only burns budget);
- the cost report shows the budget the human set is reached.

On stop, leave one message: what landed, the open findings, and what needs
the human.
