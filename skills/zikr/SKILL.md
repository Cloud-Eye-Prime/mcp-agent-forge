---
name: zikr
description: Recall what the human actually said by querying the thread index (tools/thread_index.py) at four set moments -- before saying "I can't find it", when the human's memory and yours differ, before a decision that may repeat or contradict a past ruling, and right after a context compaction. Cite the turn and date, then re-verify the present before acting. Use whenever a conversation's history matters more than your summary of it.
---

# Zikr: the practice of returning

*Zikr* is an Arabic word for remembrance as a practice: not a store you
fill, but a returning you do. Paired with the Ubuntu saying "I am because
we are", it names this skill in one line: **to remember to remember -- I am
because we are.** What was said between the human and the agent is shared
ground. Neither side owns it, and neither should overwrite it from memory.

## Why

A long session gets compacted. A summary keeps conclusions and drops
sources: *what* was decided survives, *who said it, when, and in what
words* does not. The human's memory of the conversation then turns out to
be right more often than the agent's summary of it. The full record still
exists in the transcripts; the failure is not returning to it.

The index already exists. This skill is the habit of going back to it.

## The tool

`tools/thread_index.py` indexes Claude Code transcripts (by default
`~/.claude/projects`) into SQLite full-text search: one row per turn, with
the human's words, the assistant's prose, a one-line summary of each tool
call, and the commits and paths it touched. Secret-shaped text is scrubbed
before anything is stored.

```bash
python tools/thread_index.py ingest                      # index new transcript bytes (resumable)
python tools/thread_index.py query "words they would have used"
python tools/thread_index.py show 1234                   # the full turn: their words, the reply, tools, commits
python tools/thread_index.py rulings --since 2026-01-01  # turns that set direction
```

`query` ranks by the human's words first. It matches words, not meaning:
phrase the query the way *they* would have said it, and try a second
phrasing before concluding there is nothing.

For a fresh index without remembering to run `ingest`, install the
optional Stop hook (`tools/thread_index_hook.py`; see the README). It
indexes each turn as it ends.

## The four moments

Query the index:

1. **Before saying "I can't find it."** That sentence is a claim about the
   record, so check the record first. "I can't find it" after a query is a
   finding; before one, it is a guess.
2. **When the human's memory and yours differ.** Don't argue from your
   summary. Look up the turn. If they were right, say so plainly.
3. **Before a decision that may repeat or contradict a past ruling.** If
   the question has been settled before, the earlier answer and its reasons
   are in the record. Find them before deciding again, and before letting a
   reviewer's argument overturn a call the human made on purpose.
4. **Right after a context compaction.** This is when sources were just
   dropped. Re-read the turns your summary leans on before acting on it.

## How to use what you find

- **Cite it.** Give the turn number and date (`#1234, 2026-03-02`) and
  quote the words that matter. A citation lets the human check you in
  seconds.
- **Re-verify the present before acting.** An old turn is evidence of what
  was said then, not of how things are now. Files change, branches merge,
  decisions get revisited. Check the current state, then act.
- **Pull, never push.** Query when one of the four moments arrives. Don't
  paste history into every prompt, and don't feed the index's contents to
  other systems or people on your own initiative. The index serves recall
  inside the conversation it came from.
- **Check the map for the work itself.** If the project keeps a project map
  (one card per major part; see docs/PROJECT_MAP.md), open the card for
  the part you are about to work on, trust only the rung statuses git
  derives, and read the latest fidelity report after a compaction.
- **Don't coach the record.** Report what was said, including when it cuts
  against your current plan. The point is the human's actual words, not
  the ones that would be convenient.

## Privacy

The index holds your conversations. It stays on your machine (by default
`~/.thread-index/`), is scrubbed of secret-shaped strings on the way in,
and can be deleted at any time by removing that directory.
`python tools/thread_index.py scan-secrets` counts any stored rows the
current scrub would still change; `rescrub` fixes them after a backup.
