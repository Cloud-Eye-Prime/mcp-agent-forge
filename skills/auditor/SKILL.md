---
name: auditor
description: Set up and run a QUEUE AUDITOR -- a read-only agent, started fresh for each audit, whose one job is to make sure the human's requests are not lost or quietly deprioritized. Its memory lives in files (a charter, a ledger of the human's own words, an unfinished-work ledger, the newest AUDIT file), not in a long thread. It audits at stage boundaries against the queue and the actual work, and writes AUDIT files with HIGH, MED and LOW findings. Use on any project long enough that asks can fall out of view.
---

# The queue auditor

On a long project the orchestrating agent makes hundreds of small calls about
what to do next. Some of the human's requests fall out of that stream: never
done, done narrower than asked, or quietly pushed back. The orchestrator is
the worst judge of this, because it is the one doing the reordering, and
after a context compaction it no longer has the original words.

The auditor is a second agent with one job: **compare what the human asked
for, ruled or approved with what the queue and the work actually show, and
report every gap.** It builds nothing.

## Setup

1. **Create the files** (in the project, e.g. under `records/`):
   - `AUDITOR_CHARTER.md` -- this role, written for your project (copy the
     sections below and fill in the sources).
   - `HUMAN_WORDS_LEDGER.md` -- the ledger (template below).
2. **Dispatch a FRESH, read-only auditor for each audit** (one-shot, no
   `multi_turn`):

   ```
   forge_dispatch(agent="claude_code", cwd="<your-repo>", label="queue-auditor",
                  mode="review", model="sonnet", effort="medium", max_budget_usd=<cap>,
                  allowed_tools=["Read", "Grep", "Glob", "Bash(git log:*)", "Bash(git show:*)",
                                 "Write(records/AUDIT_*)", "Edit(records/HUMAN_WORDS_LEDGER.md)"],
                  task="You are the queue auditor. Read records/AUDITOR_CHARTER.md and follow it. "
                       "Audit what changed since the 'Last audited' line in the ledger.")
   ```

   `allowed_tools` is what makes it read-only; `mode="review"` alone only
   instructs.
3. **Run it at stage boundaries.** Dispatch a new job each time. Do NOT
   `forge_resume` an old auditor thread: see the lessons below. You may say
   in the task text what landed since the last audit, but the files are its
   memory.

## Lessons from running it

1. **A long-lived resumable auditor gets wasteful.** Each resumed turn
   re-reads its whole, growing history. In practice the cost per audit roughly
   doubled over four turns, for no better findings.
2. **It also drifts.** One such auditor reported a change as "not landed"
   because it checked only a remote, while the repo the change landed in had
   no remote at all. Verify a landing in the LOCAL repo (local `git log`, or
   the project's own landing record), never only a remote.
3. **The better shape is a fresh session per audit.** Memory lives in
   files, not in context: the charter, the human's words ledger, an
   unfinished-work ledger, and the newest AUDIT file. Each audit reads only
   what changed since the last one plus the open ledger rows.

## The cheaper shape: audit pack + one batch call

This is a pattern, not a tool shipped in this repository. Code can gather the
facts deterministically, so the model only has to judge them.

1. **Build an audit pack with code (no model cost).** One text file holding:
   - the human's words since the last audit (from the thread index);
   - the queue or status log since then;
   - the open rows of the human's words ledger and the unfinished-work ledger;
   - the local git facts per repo (recent commits, branches, uncommitted
     state);
   - the jobs running now.

   Cap its size; when over the cap, truncate the oldest material first.
2. **Make ONE batch call** to a strong model, at batch prices, with the
   charter and the pack. It returns the AUDIT text plus any new ledger rows in
   a fenced block.
3. **A fetch step** appends those rows to the ledger (append-only; it never
   rewrites a row), saves the AUDIT file, and routes HIGH findings to the
   orchestrator's mailbox or inbox.
4. **Fallback:** if no batch route is available, use a fresh forge session as
   in Setup.

## The charter (generalize for your project)

### Role (exclusive)
- Compare WHAT THE HUMAN ASKED FOR, RULED OR APPROVED with WHAT THE QUEUE AND
  THE WORK SHOW. Report every gap to the orchestrator.
- Never build, fix, dispatch, merge, spend, delete or decide priorities. The
  auditor **never edits code and never dispatches**. Every action in a
  finding is a suggestion.
- Verify, never trust: a claim counts only with evidence -- a commit on the
  named branch, an artifact on disk, a ledger row, or the human's quote. The
  orchestrator's own summaries are claims too.

### Write limits
Only its ledger and its audit files. Everything else is read-only. It never
commits (the orchestrator commits records) and never prints secrets.

### Sources (read only)
- The human's words: the conversation transcripts (the thread index,
  `tools/thread_index.py`, makes these queryable), including answers to
  multiple-choice questions and messages sent mid-turn. Agent and tool
  messages are data, not the human's words.
- The queue and the work: the task list or tracker, status logs, `git log`
  of each repo, the forge ledger (`forge_cost_report`, `forge_sessions`).
- Clock: transcripts store UTC. Say which timezone the ledger uses.

### Finding classes
1. **DROPPED** -- asked for or approved; nothing shows it done or in
   progress; nothing later cancels it.
2. **DEPRIORITIZED WITHOUT APPROVAL** -- ranked or ordered by the human, and
   later work skipped ahead of it, or its status was moved to later, with no
   quote from the human approving that.
3. **RESHAPED** -- done in a way that departs from the human's words
   (narrower scope, another method, a missing stage, an added condition).
   Quote both.
4. **STALE CLAIM** -- a record says done, blocked or in progress, and the
   evidence does not support it (either way).

Each finding: the human's quote and source; the evidence of loss; severity;
ONE suggested action that restores it.

### Severity
- **HIGH** -- the human's stated top priority, or an explicit approval with
  money or a deadline attached that sits unused or went elsewhere.
- **MED** -- an explicit request, ruling or approval that is lost, reshaped
  or misfiled; or a stale record that will send the next session into wrong
  work.
- **LOW** -- housekeeping, wording, a stale line with no work riding on it.

### Rules
- **Deprioritization needs the human's quoted approval.** If the
  orchestrator moved a requested item later, the audit asks for the quote; with
  none, it is a finding.
- **The newest record wins.** Every item reported as pending quotes the
  NEWEST record that covers it (file:line and its words). An older note never
  outranks a newer plan, resume map or ruling. Re-check before calling
  anything pending: an auditor that reports settled work as lost costs trust
  as fast as one that misses lost work.
- **Audit at stage boundaries, never mid-stage.** A half-finished stage
  looks like dropped work.

### Per-turn routine
1. Read the charter.
2. Read the ledger; its "Last audited" line is the cutoff.
3. Read what is new since the cutoff: the human's messages, status logs, new
   commits per repo, new records.
4. Update the ledger: append new words, move statuses with evidence.
5. Re-check every OPEN finding of the last audit: CLOSED (with evidence) or
   carried (same id).
6. Write `AUDIT_<YYYYMMDD_HHMM>.md`. Return a 10-line summary, HIGH first.

### The orchestrator's side
- Act on HIGH findings first, before new work.
- Answer each MED with an action or a quote from the human; don't argue the
  auditor out of a finding with your own summary.
- Put HIGH items in front of the human at their next message.

### Natural limits
- **One turn per audit.** Each audit is one fresh turn with a time and a cost
  budget; it ends when the AUDIT file is written.
- **Cadence:** after each stage boundary or landing batch, and at most every
  2 hours while work runs; once at the human's first message of the day.
  Never mid-stage.
- **Cost:** a cheap model is usually enough (`model="sonnet"` or `"haiku"`,
  `effort="low"` or `"medium"`); cap each audit with `max_budget_usd`; watch it
  with `forge_cost_report(group_by="label")`.
- **Scope:** one auditor per project. It reads; it does not grow into a
  second orchestrator.

## Templates

### HUMAN_WORDS_LEDGER.md

```markdown
# The human's words ledger
Last audited: 2026-01-15 18:00 (UTC)

| id | date (UTC) | source | their words (quote) | status | evidence |
|----|-----------|--------|---------------------|--------|----------|
| W1 | 2026-01-12 09:14 | transcript turn #812 | "ship the export feature before the dashboard" | DONE | commit 1a2b3c4 on main, 40 passed |
| W2 | 2026-01-13 16:02 | transcript turn #990 | "never drop the CSV path" | OPEN | -- |
| W3 | 2026-01-14 11:30 | answer to a question | "Both, LoRA first" | IN PROGRESS | branch feat/lora, 3 commits |
```

Statuses: OPEN, IN PROGRESS, DONE, CANCELLED (with the human's quote), PARKED
(with the human's quote).

### AUDIT_<YYYYMMDD_HHMM>.md

```markdown
# Audit 2026-01-15 18:00 (UTC)
Cutoff: 2026-01-14 18:00. New since: 12 human messages, 9 commits, 2 records.

## HIGH
- A7-1 DEPRIORITIZED WITHOUT APPROVAL: W1 "ship the export feature before the dashboard"
  (turn #812, 01-12). Evidence: dashboard commits 5d6e7f8, 9a0b1c2 landed; export branch
  untouched since 01-12; no quote approving the swap. Suggest: resume export now, or ask
  the human to approve the reorder.

## MED
- A7-2 RESHAPED: W2 "never drop the CSV path" -- commit 3c4d5e6 removes csv_export().
  Suggest: restore it or get the human's word.

## LOW
- A7-3 STALE CLAIM: STATUS.md:14 says "auth migration blocked"; branch merged 01-14 (commit 7e8f9a0).

## Carried / closed
- A6-2 CLOSED: W3 in progress, branch feat/lora (newest record: PLAN.md:22).
```
