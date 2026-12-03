# The project map: one reference card per head

On a long project an agent drifts. It forgets what each major part does,
what already works, and what comes next. Zikr returns to the human's words
and the auditor checks that requests are not lost. The project map adds a
third reference: **one short card per major part (a "head")**, kept in
files, so every session reads the same truth about the work itself.

## A card

Each head gets one Markdown file with three parts:

1. **What it does** - two or three sentences.
2. **What it can do now** - each item with its evidence: a commit id or a
   record path. No evidence, no item.
3. **Build path** - the ordered next steps (rungs).

Plus a `Last verified: <date>` line.

## Rules

1. **One fact, one place.** A card points to the file or commit that owns a
   fact; it never restates it. A second copy of a fact is the defect that
   drifts first.
2. **Derive, don't type.** The status of each rung comes from git, not
   from a typed word. An evidence file maps a rung to a commit, a path or a
   commit-message pattern; a script prints `DONE <sha>`, `OPEN` or
   `NO-EVIDENCE` for every rung and flags a card that disagrees with git
   (`--check` exits non-zero on any conflict).
3. **The page assembles itself.** The rendered map is built on each request
   from the card files and the git history of every repository that has a
   head, behind a cache keyed on file times and branch heads. It keeps no
   state of its own and shows how old each source is. Keep ONE list of
   repositories; a repository missing from that list is a head whose
   landings never appear.
4. **Staleness is visible.** A card whose `Last verified` is older than N
   days (a few days on a busy project) is flagged on the page.
5. **Update at the moment of change.** After a landing or a ruling on a
   head, update its card and its evidence in the same commit.
6. **A scheduled, read-only fidelity check.** Nightly and at every stage
   boundary, a script lists: open items the map does not show, items shown
   done that are still open, stale cards, and recent human requests with no
   ledger row. It writes a report file and changes nothing.

## With zikr and the auditor

- **Zikr** opens the head's card before work on that head, trusts only
  rungs that git derives, and reads the latest fidelity report after a
  compaction and at stage boundaries.
- **The auditor** reads the fidelity report first and acts on its gaps.
- The map is the view, the scripts count, the auditor judges fidelity to the
  human's goals, and the human decides.

## Running checks safely

The map's own git calls run often and unattended (on every page request and
in the scheduled check). Run each with `stdin` closed, a short timeout, and
`-c core.fsmonitor=false`: in a repository that enables fsmonitor, a git
started by a long-running server can spawn the fsmonitor daemon, which
inherits the captured pipes and keeps the call from returning even after
its timeout.

## A minimal layout

An example layout; this repository does not ship these files - you write
them for your own project.

```
records/heads/heads.json      # order of heads, stale_days, repository list
records/heads/<HEAD>.md       # one card per head
records/heads/evidence.json   # rung -> commit / path / message pattern
tools/heads_status.py         # derived rung status, --check
tools/map_fidelity.py         # the read-only nightly report
```
