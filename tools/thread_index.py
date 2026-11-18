"""thread_index.py -- make Claude Code transcripts searchable, so an agent can recall what the human actually said.

Claude Code keeps every conversation as a JSONL transcript; those can only be grepped. This tool streams them into a
SQLite FTS5 index, one row per turn (the human's prompt, the assistant's prose, a one-line summary of each tool call,
the commit shas and file paths it touched), and answers questions against it.

  ingest        stream every transcript (by byte offset, resumable) into the index. --file <transcript> reads only
                that file (the Stop hook thread_index_hook.py calls it after every turn); --budget <s> stops early and
                the next run resumes. A message uuid is stored once however many forked sessions copy it. An answered
                AskUserQuestion (a "chip") is ONE turn of kind "chip": the question and the option the human chose.
  query         ranked recall over the human's words (TF-IDF rerank of an FTS5 OR); --all for every-word AND (bm25).
  show / rulings / lessons / merged / tag / untag / rescore / stats   read and curate the index.
  state         write STATE.md (default beside the database): index stats, recent rulings and lessons, recent
                merged turns, and the last merge or gate-line commits of each --repo.
  scan-secrets  count the stored rows the current scrub would still change (counts only, never a value).
  rescrub       re-scrub every stored row in place, after a timestamped backup of the database beside it.

  python tools/thread_index.py [--db PATH] [--projects DIR]... <command> ...

Transcript roots: --projects (repeatable), else env THREAD_INDEX_PROJECTS (os.pathsep-separated), else
~/.claude/projects. Database: --db, else env THREAD_INDEX_DB, else ~/.thread-index/index.sqlite. Repos for `state`:
--repo (repeatable), else env THREAD_INDEX_REPOS (os.pathsep-separated).

Dates are UTC, as the transcripts store them. Everything stored or printed is scrubbed of secret-shaped text and is
ASCII. Stdlib only.
"""
from __future__ import annotations

import argparse
import dataclasses
import datetime
import hashlib
import json
import math
import os
import re
import sqlite3
import subprocess
import sys
import time
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

USER_CAP = 8000
ASST_CAP = 20000
TOOL_LINES_CAP = 60
LIST_CAP = 60
TOOL_LABEL_CAP = 140

ENV_PROJECTS = "THREAD_INDEX_PROJECTS"
ENV_DB = "THREAD_INDEX_DB"
ENV_REPOS = "THREAD_INDEX_REPOS"


# --------------------------------------------------------------------------------------------- locations

def _env_list(name: str) -> List[str]:
    """The non-empty os.pathsep-separated entries of an environment variable."""
    return [p for p in os.environ.get(name, "").split(os.pathsep) if p.strip()]


def default_projects() -> List[str]:
    """Transcript roots: env THREAD_INDEX_PROJECTS, else ~/.claude/projects. Read at call time, never cached."""
    return _env_list(ENV_PROJECTS) or [os.path.join(os.path.expanduser("~"), ".claude", "projects")]


def default_db() -> str:
    """The index database: env THREAD_INDEX_DB, else ~/.thread-index/index.sqlite."""
    return os.environ.get(ENV_DB) or os.path.join(os.path.expanduser("~"), ".thread-index", "index.sqlite")


def default_repos() -> List[str]:
    """Repos whose merges the state page lists: env THREAD_INDEX_REPOS, else none."""
    return _env_list(ENV_REPOS)


# --------------------------------------------------------------------------------------------- scrubbing

#: Shapes that must never be stored or printed, whatever the transcript holds. A NAME=value rule matches a value on
#: the SAME line only: lines are scrubbed one at a time and then joined, so a rule that crossed a newline would hide
#: the next line's first word when the joined text is re-scrubbed, and scan-secrets would report a clean index as dirty.
#: A pattern with one group keeps that group (the name, so the reader sees WHAT was hidden) and hides the rest; with two groups it keeps both around the
#: hidden middle; with none it hides the whole match.
_SECRET_PATTERNS: List["re.Pattern[str]"] = [
    # provider API keys, JWTs, GitHub tokens
    re.compile(r"sk-[A-Za-z0-9_\-]{16,}"),
    re.compile(r"eyJ[A-Za-z0-9_\-]{20,}\.[A-Za-z0-9_\-.]*"),
    re.compile(r"gh[pousr]_[A-Za-z0-9]{20,}"),
    # key=, token:, Authorization: Bearer <tok>. The auth scheme word stays visible and the credential AFTER it is
    # hidden; without the optional scheme group only the word Bearer was hidden and a short token went out.
    re.compile(r"(?i)((?:api[_-]?key|token|secret|password|passwd|authorization)[ \t]*[=:][ \t]*(?:(?:bearer|basic|token)[ \t]+)?)\S+"),
    re.compile(r"(?i)(--token[ =])\S+"),
    re.compile(r"(?i)(\?key=)[^&\s\"']+"),
    # payment-provider and webhook secrets; Hugging Face tokens
    re.compile(r"\b(?:sk|rk|pk)_(?:live|test)_[A-Za-z0-9]{8,}|\bwhsec_[A-Za-z0-9]{8,}"),
    re.compile(r"\bhf_[A-Za-z0-9]{20,}"),
    # An env-style compound NAME (SECRET_KEY=v, DB_PASSWORD=v): the name stays, the value goes. Here the credential word
    # must END the name; the broader upper-case NAME rule further down is stricter still and hides any value after a
    # name containing a credential word. A value already hidden is left alone.
    re.compile(r"(?i)\b((?:(?:[a-z][a-z0-9]*_)+(?:secret|password|passwd|credentials?|token)"
               r"|(?:[a-z][a-z0-9]*_)*(?:secret_access_key|secret_key|api_key|private_key|access_key))"
               r"[ \t]*[=:][ \t]*[\"']?)(?!<hidden>)(?!(?:bearer|basic|token)[ \t]+<hidden>)[^\s\"',;]+"),
    # A compound NAME ending in _KEY or _KEY_ID, in any case: the value goes when it is credential-shaped (16+ key
    # characters).
    re.compile(r"(?i)\b((?:[a-z][a-z0-9]*_)+key(?:_id)?[ \t]*[=:][ \t]*[\"']?)(?!<hidden>)"
               r"(?=[A-Za-z0-9+/=_\-]{16})[^\s\"',;]+"),
    # A JSON or dict pair with a secret-looking key: the key and the quotes stay, the value goes. Both spans are capped
    # and stay on ONE line: unbounded they swallowed prose after an apostrophe and backtracked badly on long text. A
    # value that fills the cap is hidden on to the closing quote or the line end, never shown.
    re.compile(r"(?i)(\"[^\"\n]{0,64}(?:api[_-]?key|token(?!s)|secret|password|passwd|authorization|credential)"
               r"[^\"\n]{0,64}\"[ \t]*:[ \t]*\")(?:(?:[^\"\\\n]|\\.){0,512}(?=\")|(?:[^\"\\\n]|\\.){512}[^\"\n]*)"),
    re.compile(r"(?i)('[^'\n]{0,64}(?:api[_-]?key|token(?!s)|secret|password|passwd|authorization|credential)"
               r"[^'\n]{0,64}'[ \t]*:[ \t]*')(?:(?:[^'\\\n]|\\.){0,512}(?=')|(?:[^'\\\n]|\\.){512}[^'\n]*)"),
    # cloud access key ids, chat-app tokens, chat-bot tokens (digits:secret)
    re.compile(r"AKIA[0-9A-Z]{16}"),
    re.compile(r"xox[abprs]-[A-Za-z0-9\-]{10,}"),
    re.compile(r"\b[0-9]{8,10}:[A-Za-z0-9_\-]{30,}\b"),
    re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._\-~+/=]{16,}"),
    # the password inside a database or broker URL: scheme://user:<hidden>@host
    re.compile(r"(?i)((?:postgres(?:ql)?|mysql|mongodb(?:\+srv)?|redis|amqp)://[^:\s/@]+:)[^@\s]+(@)"),
    # an upper-case NAME containing a credential word, then = or :
    re.compile(r"(?i)\b([A-Z][A-Z0-9_]*(?:KEY|TOKEN|SECRET|PASSWORD|PASSWD)[A-Z0-9_]*[ \t]*[=:][ \t]*[\"']?)[^\s\"']+"),
    # a QUOTED name, as JSON and YAML write it ("SERVICE_KEY": "v", 'apiKey': 'v'): the closing quote between the name
    # and the colon defeats the line above
    re.compile(r"(?i)([\"'][A-Za-z0-9_\-]*(?:key|token|secret|password|passwd)[\"']\s*[=:]\s*[\"']?)"
               r"[^\s\"',}\]]+"),
    # an HTTP header that carries a credential: X-Api-Key: v, X-Auth-Token: v
    re.compile(r"(?i)(\bx-[a-z0-9\-]*(?:key|token|secret|auth)[a-z0-9\-]*\s*:\s*)\S+"),
    # a generated key shape: a long mixed-case alphanumeric run, one underscore, a second run; not inside a path
    re.compile(r"(?<![A-Za-z0-9_\-/\\.])(?=[A-Za-z0-9_]*[A-Z])(?=[A-Za-z0-9_]*[a-z])(?=[A-Za-z0-9_]*\d)"
               r"[A-Za-z0-9]{16,}_[A-Za-z0-9]{8,}(?![A-Za-z0-9_\-])"),
    # any 40+ character mixed-case run with a digit, not inside a path
    re.compile(r"(?<![A-Za-z0-9_\-/\\.])(?=[A-Za-z0-9_\-]*[A-Z])(?=[A-Za-z0-9_\-]*[a-z])(?=[A-Za-z0-9_\-]*\d)"
               r"[A-Za-z0-9_\-]{40,}(?![A-Za-z0-9_\-])"),
    # the password in ANY scheme://user:password@host URL (git remotes, HTTP), not only databases
    re.compile(r"(?i)(\b[a-z][a-z0-9+.\-]*://[^:\s/@]+:)[^@\s/]+(@)"),
    # a PEM private key block, whole (to its END line, or to the end of the text when cut)
    re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z0-9 ]*PRIVATE KEY-----|\Z)"),
    # cloud API keys, package-registry and code-host tokens, temporary cloud key ids
    re.compile(r"\bAIza[0-9A-Za-z_\-]{30,}"),
    re.compile(r"\bnpm_[A-Za-z0-9]{30,}"),
    re.compile(r"\bglpat-[A-Za-z0-9_\-]{16,}"),
    re.compile(r"\bASIA[0-9A-Z]{16}\b"),
    # --password value, --passwd=value
    re.compile(r"(?i)(--pass(?:word|wd)?[ =])\S+"),
    # curl -u user:password
    re.compile(r"((?:^|\s)-u[ \t]+[^:\s]+:)\S+"),
    # an upper-case *PASS=value environment assignment
    re.compile(r"\b([A-Z0-9_]*PASS[ \t]*=[ \t]*)\S+"),
]
_REMINDER = re.compile(r"<system-reminder[^>]*>.*?</system-reminder[^>]*>", re.S)
_TAGGED = re.compile(r"<(task-notification|cross-session-message|command-[a-z-]+|local-command-[a-z-]+)[^>]*>.*?</\1>",
                     re.S)


def scrub(text: str) -> str:
    """Replace secret-shaped substrings with <hidden>; everything stored in the index passes through here."""
    text = text.replace("\x00", "")
    for pat in _SECRET_PATTERNS:
        if pat.groups >= 2:
            text = pat.sub(lambda m: m.group(1) + "<hidden>" + m.group(2), text)
        elif pat.groups == 1:
            text = pat.sub(lambda m: m.group(1) + "<hidden>", text)
        else:
            text = pat.sub("<hidden>", text)
    return text


def clean_user_text(text: str) -> str:
    """A user message without harness-injected blocks (system reminders, notifications, command echoes)."""
    text = _REMINDER.sub("", text)
    text = _TAGGED.sub("", text)
    return text.strip()


def ascii_only(text: str) -> str:
    """Printable ASCII: non-ASCII characters become '?'."""
    return text.encode("ascii", "replace").decode("ascii")


def out(text: str = "") -> None:
    """Print one ASCII line."""
    print(ascii_only(text))


# --------------------------------------------------------------------------------------------- extraction

_SHA = re.compile(r"(?<![0-9A-Za-z_\-/.])([0-9a-f]{7,40})(?![0-9A-Za-z_\-])")
_COMMIT_LINE = re.compile(r"\[[^\]\s]+(?: \(root-commit\))? ([0-9a-f]{7,40})\]")
_UPDATING = re.compile(r"(?m)^Updating ([0-9a-f]{7,40})\.\.([0-9a-f]{7,40})")
_MERGE_CMD = re.compile(r"(?i)\bgit\s+(?:-C\s+\S+\s+)?merge\b|\bgh\s+pr\s+merge\b")
_MERGE_OUT = re.compile(r"(?m)^(?:Merge made by|Fast-forward)\b")
_WINPATH = re.compile(r"\b[A-Za-z]:[\\/][^\s\"'<>|*?`),;\]]+")
_POSIXPATH = re.compile(r"(?<![\w/\\.:@\-~])/(?:[\w.\-]+/)+[\w.\-]+")
_RELPATH = re.compile(r"(?<![\w/\\.:@\-])([\w.\-]+(?:/[\w.\-]+)+\.(?:py|md|json|jsonl|html|js|ts|ps1|txt|sqlite|"
                      r"yaml|yml|toml|bat|css|wav|mp3|mp4|png|jpg))\b")


def shas_in(text: str) -> List[str]:
    """Abbreviated or full commit-shaped tokens (hex with at least one digit and one letter)."""
    found = []
    for m in _SHA.finditer(text):
        tok = m.group(1)
        if len(tok) in (7, 8, 9, 10, 12, 40) and re.search(r"\d", tok) and re.search(r"[a-f]", tok):
            found.append(tok)
    return found


def shas_from_result(text: str) -> List[str]:
    """Shas a tool RESULT proves exist: `git commit` output lines and `Updating a..b`."""
    found = [m.group(1) for m in _COMMIT_LINE.finditer(text)]
    for m in _UPDATING.finditer(text):
        found.extend([m.group(1), m.group(2)])
    return found


def _home_forms() -> List[str]:
    """The user's home directory as it appears in paths (forward slashes), plus its Git Bash form on Windows."""
    home = os.path.expanduser("~").replace("\\", "/").rstrip("/")
    if len(home) < 2:
        return []
    forms = [home]
    if re.match(r"^[A-Za-z]:/", home):
        forms.append("/" + home[0].lower() + home[2:])
    return forms


def norm_path(raw: str) -> str:
    """Forward slashes, trailing punctuation dropped, and a path under the home directory written as '~/...'. Keeps
    the index free of the local user name and lets the same file match across machines."""
    p = raw.replace("\\", "/").rstrip(".,:;")
    fold = os.name == "nt"
    cmp_p = p.lower() if fold else p
    for home in _home_forms():
        cmp_h = home.lower() if fold else home
        if cmp_p == cmp_h:
            return "~"
        if cmp_p.startswith(cmp_h + "/"):
            return "~/" + p[len(home) + 1:]
    return p


def paths_in(text: str) -> List[str]:
    """File paths mentioned in text: drive-letter, absolute POSIX, and relative paths with a known extension."""
    found = [norm_path(m.group(0)) for m in _WINPATH.finditer(text)]
    found.extend(norm_path(m.group(0)) for m in _POSIXPATH.finditer(text))
    found.extend(norm_path(m.group(1)) for m in _RELPATH.finditer(text))
    return [p for p in found if len(p) > 3]


_LABEL_FIELDS = ("description", "action_summary", "summary", "file_path", "path", "url", "skill", "query",
                 "pattern", "command")


def tool_line(block: Dict[str, Any]) -> str:
    """'Tool: label' from the call's own description, a path, or the first line of its command; scrubbed."""
    name = str(block.get("name") or "tool").split("__")[-1]
    args = block.get("input")
    label = ""
    if isinstance(args, dict):
        for key in _LABEL_FIELDS:
            val = args.get(key)
            if isinstance(val, str) and val.strip():
                # scrub BEFORE the cut, so the cut can never land inside a secret and leave half of it
                label = scrub(val.strip().splitlines()[0][:2000])[:TOOL_LABEL_CAP]
                break
    return "%s: %s" % (name, label) if label else name


def _text_of(content: Any) -> str:
    """The text of a message content (a string or a list of blocks)."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for c in content:
            if isinstance(c, dict) and c.get("type") == "text" and isinstance(c.get("text"), str):
                parts.append(c["text"])
        return "\n".join(parts)
    return ""


_SKIP_PREFIXES = ("This session is being continued", "[Request interrupted", "<command-name>", "<local-command")


def prompt_of(rec: Dict[str, Any]) -> Optional[Tuple[str, str]]:
    """(kind, text) for a transcript user record that opens a turn, else None.

    kind 'human' is typed words: the record carries origin.kind == 'human'. kind 'brief' is a prompt dispatched into a
    headless session (no origin): indexed so the work is searchable, but never a ruling. Not a turn: tool results,
    meta records, compaction summaries, task notifications, peer and cross-session messages (origin kinds other than
    human). A peer message is data, never the human's word."""
    if rec.get("type") != "user" or rec.get("isMeta") or rec.get("isCompactSummary"):
        return None
    if rec.get("toolUseResult") is not None:
        return None
    origin = rec.get("origin")
    if origin is not None and not (isinstance(origin, dict) and origin.get("kind") == "human"):
        return None
    text = clean_user_text(_text_of((rec.get("message") or {}).get("content")))
    if not text or text.startswith(_SKIP_PREFIXES):
        return None
    return ("human" if origin is not None else "brief"), text


def queued_text(rec: Dict[str, Any]) -> Optional[str]:
    """A prompt the human typed while the assistant was busy (an attachment of type queued_command), else None."""
    att = rec.get("attachment")
    if rec.get("type") != "attachment" or not isinstance(att, dict) or att.get("type") != "queued_command":
        return None
    origin = att.get("origin")
    if att.get("commandMode") != "prompt" or att.get("isMeta") or not (
            isinstance(origin, dict) and origin.get("kind") == "human"):
        return None
    text = clean_user_text(_text_of(att.get("prompt")))
    if not text or text.startswith(_SKIP_PREFIXES) or text.startswith("<task-notification"):
        return None
    return text


# --------------------------------------------------------------------------------------------- chips

#: The turn kind of one answered AskUserQuestion (a "chip"): the human's choice, stored as their word. Defined once;
#: RANK_KINDS and the ingest both read it, so the default query answers from chips with no second list to keep in step.
CHIP_KIND = "chip"
CHIP_Q_CAP = 600
CHIP_A_CAP = 1200
#: How the harness opens the text of an answered chip.
_CHIP_OPENERS = ("Your questions have been answered:", "The user answered:")
#: Closing the chip without choosing: not a choice, so not indexed as one.
_CHIP_DISMISSED = "[User dismissed"
_CHIP_TAIL = re.compile(r'"\.\s+(?:You can now continue|Read the answers carefully)')


def _chip_pairs_from_text(text: str) -> List[Tuple[str, str]]:
    """(question, answer) pairs from the result sentence: `"Q1"="A1", "Q2"="A2". You can now ...`. Used only when the
    record has no structured toolUseResult. Splits on the quote boundaries, not on a pair regex, because a question
    may itself contain quotes."""
    opener = next((o for o in _CHIP_OPENERS if text.startswith(o)), None)
    if opener is None:
        return []
    body = text[len(opener):].strip()
    tail = _CHIP_TAIL.search(body)
    body = (body[:tail.start() + 1] if tail else body).strip().rstrip(".")
    if len(body) < 2 or body[0] != '"' or body[-1] != '"':
        return []
    pairs = []
    for seg in body[1:-1].split('", "'):
        q, sep, a = seg.partition('"="')
        if sep:
            pairs.append((q, a))
    return pairs


def chip_pairs(rec: Dict[str, Any]) -> Optional[List[Tuple[str, str]]]:
    """None when `rec` is not an answered chip. Else the (question, answer) pairs actually chosen, scrubbed and cut:
    the structured toolUseResult.answers when present (a multi-select answer is a list; a free-text answer is the typed
    string), else the result sentence. A dismissed question is dropped; a chip with no choice left returns []."""
    if rec.get("type") != "user":
        return None
    content = (rec.get("message") or {}).get("content")
    if not isinstance(content, list):
        return None
    tur = rec.get("toolUseResult")
    raw: List[Tuple[str, Any]] = []
    if isinstance(tur, dict) and isinstance(tur.get("answers"), dict) and isinstance(tur.get("questions"), list):
        raw = list(tur["answers"].items())
    elif tur is None:
        for blk in content:
            if isinstance(blk, dict) and blk.get("type") == "tool_result" and not blk.get("is_error"):
                text = blk.get("content")
                if isinstance(text, list):
                    text = _text_of(text)
                if isinstance(text, str) and text.startswith(_CHIP_OPENERS):
                    raw = _chip_pairs_from_text(text)
                    break
        if not raw:
            return None
    else:
        return None
    pairs = []
    for q, a in raw:
        ans = ", ".join(str(x) for x in a) if isinstance(a, list) else str(a)
        if not ans.strip() or ans.startswith(_CHIP_DISMISSED):
            continue
        pairs.append((scrub(str(q)).strip()[:CHIP_Q_CAP], scrub(ans).strip()[:CHIP_A_CAP]))
    return pairs


def chip_text(pairs: List[Tuple[str, str]]) -> str:
    """One turn's text: `Q: ...` / `A: ...` per question, so a query for the human's words lands on the turn."""
    return "\n".join("Q: %s\nA: %s" % (q, a) for q, a in pairs)[:USER_CAP]


def chip_sides(text: str) -> Tuple[str, str]:
    """(answers, questions) of a chip turn's text. Ranking weighs the answer as the human's word and the question as
    context, the same split a typed turn has between the prompt and the reply: without it a long question buries a
    three-word answer."""
    sides: Dict[str, List[str]] = {"A": [], "Q": []}
    side = "Q"
    for line in text.split("\n"):
        if line.startswith(("Q: ", "A: ")):
            side = line[0]
            line = line[3:]
        sides[side].append(line)
    return "\n".join(sides["A"]), "\n".join(sides["Q"])


def add_chip(conn: sqlite3.Connection, rec: Dict[str, Any], session: str) -> Optional[bool]:
    """Store one answered chip as ONE turn of kind CHIP_KIND. None: `rec` is not a chip (or holds no choice). True: a
    new turn. False: already stored. The key is the result record's uuid, so a replay or a fork that copies the record
    lands on the same row (a fork only adds its session). It leaves the ingest's open-turn buffer alone: the
    assistant's reply to the chip belongs to the turn that asked."""
    pairs = chip_pairs(rec)
    if not pairs:
        return None
    ts = str(rec.get("timestamp") or "")
    key = "chip:%s" % (rec.get("uuid") or "%s:%s" % (session, ts))
    text = chip_text(pairs)
    cur = conn.execute(
        "INSERT OR IGNORE INTO turns (key, ts, ts_end, kind, user_text, shas, paths) VALUES (?,?,?,?,?,?,?)",
        (key, ts, ts, CHIP_KIND, text, "\n".join(dict.fromkeys(shas_in(text)[:LIST_CAP])),
         "\n".join(dict.fromkeys(paths_in(text)[:LIST_CAP]))))
    new = cur.rowcount == 1
    tid = cur.lastrowid if new else conn.execute("SELECT id FROM turns WHERE key=?", (key,)).fetchone()[0]
    conn.execute("INSERT OR IGNORE INTO turn_sessions VALUES (?,?)", (tid, session))
    return new


# --------------------------------------------------------------------------------------------- schema

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE IF NOT EXISTS files (path TEXT PRIMARY KEY, size INTEGER, offset INTEGER, open_turn TEXT,
  session_id TEXT, done INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS sessions (id TEXT PRIMARY KEY, title TEXT, first_ts TEXT, last_ts TEXT, file TEXT);
CREATE TABLE IF NOT EXISTS turns (
  id INTEGER PRIMARY KEY, key TEXT UNIQUE NOT NULL, ts TEXT, ts_end TEXT, kind TEXT,
  user_text TEXT DEFAULT '', asst_text TEXT DEFAULT '', tools TEXT DEFAULT '', shas TEXT DEFAULT '',
  paths TEXT DEFAULT '', merged INTEGER DEFAULT 0);
CREATE INDEX IF NOT EXISTS turns_ts ON turns(ts);
CREATE TABLE IF NOT EXISTS turn_sessions (turn_id INTEGER, session_id TEXT, PRIMARY KEY (turn_id, session_id));
CREATE TABLE IF NOT EXISTS seen (h INTEGER PRIMARY KEY);
CREATE TABLE IF NOT EXISTS rulings (turn_id INTEGER PRIMARY KEY, kind TEXT, score INTEGER, source TEXT,
  title TEXT, reasons TEXT);
CREATE VIRTUAL TABLE IF NOT EXISTS turns_fts USING fts5(user_text, asst_text, tools, shas, paths,
  content='turns', content_rowid='id', tokenize='unicode61 remove_diacritics 2');
CREATE VIRTUAL TABLE IF NOT EXISTS turns_vocab USING fts5vocab('turns_fts', 'row');
CREATE TRIGGER IF NOT EXISTS turns_ai AFTER INSERT ON turns BEGIN
  INSERT INTO turns_fts(rowid, user_text, asst_text, tools, shas, paths)
  VALUES (new.id, new.user_text, new.asst_text, new.tools, new.shas, new.paths); END;
CREATE TRIGGER IF NOT EXISTS turns_ad AFTER DELETE ON turns BEGIN
  INSERT INTO turns_fts(turns_fts, rowid, user_text, asst_text, tools, shas, paths)
  VALUES ('delete', old.id, old.user_text, old.asst_text, old.tools, old.shas, old.paths); END;
CREATE TRIGGER IF NOT EXISTS turns_au AFTER UPDATE ON turns BEGIN
  INSERT INTO turns_fts(turns_fts, rowid, user_text, asst_text, tools, shas, paths)
  VALUES ('delete', old.id, old.user_text, old.asst_text, old.tools, old.shas, old.paths);
  INSERT INTO turns_fts(rowid, user_text, asst_text, tools, shas, paths)
  VALUES (new.id, new.user_text, new.asst_text, new.tools, new.shas, new.paths); END;
CREATE VIEW IF NOT EXISTS lessons AS
  SELECT t.id AS turn_id, t.ts AS ts, r.title AS title, r.score AS score, r.source AS source, t.user_text AS user_text
  FROM rulings r JOIN turns t ON t.id = r.turn_id WHERE r.kind = 'lesson';
"""


def open_db(path: str, timeout: float = 120) -> sqlite3.Connection:
    """Open (and create) the index. `timeout` is sqlite's busy timeout in seconds."""
    parent = os.path.dirname(os.path.abspath(path))
    os.makedirs(parent, exist_ok=True)
    conn = sqlite3.connect(path, timeout=timeout)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.executescript(SCHEMA)
    return conn


def uuid_hash(uuid: str) -> int:
    """56 bits of the uuid: the dedupe set stays small; a collision is not a concern at this scale."""
    return int.from_bytes(hashlib.sha1(uuid.encode("utf-8")).digest()[:7], "big")


# --------------------------------------------------------------------------------------------- ingest

@dataclasses.dataclass
class Buf:
    """The turn being assembled; flushed to its row when the turn changes or the run ends."""
    id: int
    key: str
    asst: str = ""
    tools: List[str] = dataclasses.field(default_factory=list)
    shas: List[str] = dataclasses.field(default_factory=list)
    paths: List[str] = dataclasses.field(default_factory=list)
    merged: bool = False
    ts_end: str = ""
    dirty: bool = False

    def add_text(self, text: str) -> None:
        """Append scrubbed assistant prose, up to ASST_CAP."""
        text = scrub(text).strip()
        if not text or len(self.asst) >= ASST_CAP:
            return
        self.asst = (self.asst + "\n" + text if self.asst else text)[:ASST_CAP]
        self.dirty = True

    def add_list(self, mine: List[str], items: Iterable[str], cap: int) -> None:
        """Append new distinct items to one of this turn's lists, up to `cap`."""
        for item in items:
            if item and item not in mine and len(mine) < cap:
                mine.append(item)
                self.dirty = True

    def touch(self, ts: str) -> None:
        """Extend the turn's end time."""
        if ts and ts > self.ts_end:
            self.ts_end = ts
            self.dirty = True


class Ingestor:
    """Streams transcripts into the index. All state that matters is committed together with the byte offset."""

    def __init__(self, conn: sqlite3.Connection, deadline: Optional[float] = None) -> None:
        self.conn = conn
        self.deadline = deadline
        self.buf: Optional[Buf] = None
        self.session = ""
        self.title = ""
        self.first_ts = ""
        self.last_ts = ""
        self.stats: Dict[str, int] = {"files": 0, "lines": 0, "turns_new": 0, "turns_seen": 0, "bytes": 0,
                                      "incomplete": 0, "chips_new": 0, "chips_seen": 0}

    # -- turn buffer
    def flush(self) -> None:
        """Write the open turn's accumulated fields to its row."""
        b = self.buf
        if b is None or not b.dirty:
            return
        self.conn.execute(
            "UPDATE turns SET asst_text=?, tools=?, shas=?, paths=?, merged=?, ts_end=? WHERE id=?",
            (b.asst, "\n".join(b.tools), "\n".join(b.shas), "\n".join(b.paths), int(b.merged), b.ts_end, b.id))
        b.dirty = False

    def start_turn(self, key: str, ts: str, kind: str, user_text: str) -> None:
        """Open the turn `key`: reload it when it is already stored (a fork or a resume), else insert it."""
        self.flush()
        row = self.conn.execute("SELECT id, asst_text, tools, shas, paths, merged, ts_end FROM turns WHERE key=?",
                                (key,)).fetchone()
        if row:
            self.buf = Buf(row[0], key, row[1], [x for x in row[2].split("\n") if x],
                           [x for x in row[3].split("\n") if x], [x for x in row[4].split("\n") if x],
                           bool(row[5]), row[6] or "")
            self.stats["turns_seen"] += 1
        else:
            text = scrub(user_text)[:USER_CAP]
            shas = list(dict.fromkeys(shas_in(text)[:LIST_CAP]))
            paths = list(dict.fromkeys(paths_in(text)[:LIST_CAP]))
            cur = self.conn.execute(
                "INSERT INTO turns (key, ts, ts_end, kind, user_text, shas, paths) VALUES (?,?,?,?,?,?,?)",
                (key, ts, ts, kind, text, "\n".join(shas), "\n".join(paths)))
            self.buf = Buf(cur.lastrowid, key, ts_end=ts, shas=shas, paths=paths)
            self.stats["turns_new"] += 1
        self.conn.execute("INSERT OR IGNORE INTO turn_sessions VALUES (?,?)", (self.buf.id, self.session))

    def ensure_turn(self, ts: str) -> Buf:
        """The open turn, or a synthetic 'start' turn for output that precedes any prompt."""
        if self.buf is None:
            self.start_turn("s:%s:start" % self.session, ts, "start", "")
        assert self.buf is not None
        return self.buf

    def first_sight(self, uuid: str) -> bool:
        """True the first time this message uuid is seen anywhere (forks copy their parent's history)."""
        if not uuid:
            return True
        cur = self.conn.execute("INSERT OR IGNORE INTO seen VALUES (?)", (uuid_hash(uuid),))
        return cur.rowcount == 1

    # -- records
    def handle(self, rec: Dict[str, Any]) -> None:
        """Route one transcript record."""
        kind = rec.get("type")
        ts = str(rec.get("timestamp") or "")
        if ts:
            self.first_ts = self.first_ts or ts
            self.last_ts = max(self.last_ts, ts)
        if kind == "custom-title":
            self.title = scrub(str(rec.get("customTitle") or ""))[:200]
            return
        if rec.get("isSidechain"):
            return
        uuid = str(rec.get("uuid") or "")
        if kind == "user":
            opened = prompt_of(rec)
            if opened is not None:
                self.start_turn(uuid or "u:%s:%s" % (self.session, ts), ts, opened[0], opened[1])
            else:
                chip = add_chip(self.conn, rec, self.session)
                if chip is not None:
                    self.stats["chips_new" if chip else "chips_seen"] += 1
                if self.first_sight(uuid):
                    self.absorb_result(rec, ts)
        elif kind == "assistant":
            if self.first_sight(uuid):
                self.absorb_assistant(rec, ts)
        elif kind == "attachment":
            text = queued_text(rec)
            if text is not None:
                self.start_turn(uuid or "q:%s:%s" % (self.session, ts), ts, "queued", text)

    def absorb_assistant(self, rec: Dict[str, Any], ts: str) -> None:
        """Add an assistant message's prose, tool lines, shas, paths and merge evidence to the open turn."""
        content = (rec.get("message") or {}).get("content")
        if not isinstance(content, list):
            return
        b = self.ensure_turn(ts)
        b.touch(ts)
        for blk in content:
            if not isinstance(blk, dict):
                continue
            if blk.get("type") == "text" and isinstance(blk.get("text"), str):
                b.add_text(blk["text"])
                b.add_list(b.shas, shas_in(blk["text"]), LIST_CAP)
                b.add_list(b.paths, paths_in(blk["text"]), LIST_CAP)
            elif blk.get("type") == "tool_use":
                b.add_list(b.tools, [tool_line(blk)], TOOL_LINES_CAP)
                args = blk.get("input") if isinstance(blk.get("input"), dict) else {}
                for key in ("file_path", "path", "notebook_path"):
                    if isinstance(args.get(key), str):
                        b.add_list(b.paths, [norm_path(args[key])], LIST_CAP)
                cmd = args.get("command") if isinstance(args.get("command"), str) else ""
                if cmd:
                    b.add_list(b.shas, shas_in(scrub(cmd)), LIST_CAP)
                    b.add_list(b.paths, paths_in(scrub(cmd)), LIST_CAP)
                if "merge" in str(blk.get("name") or "").lower() or _MERGE_CMD.search(cmd):
                    if not b.merged:
                        b.merged = True
                        b.dirty = True

    def absorb_result(self, rec: Dict[str, Any], ts: str) -> None:
        """Add the shas and merge evidence a tool result proves to the open turn."""
        content = (rec.get("message") or {}).get("content")
        if not isinstance(content, list) or self.buf is None:
            return
        b = self.buf
        for blk in content:
            if not isinstance(blk, dict) or blk.get("type") != "tool_result":
                continue
            text = _text_of(blk.get("content"))[:6000]
            if not text:
                continue
            b.add_list(b.shas, shas_from_result(text), LIST_CAP)
            if _MERGE_OUT.search(text) and not b.merged:
                b.merged = True
                b.dirty = True
        b.touch(ts)

    # -- files
    def ingest_file(self, path: str) -> bool:
        """Ingest the new bytes of one transcript. Returns True when the file was read to its end."""
        size = os.path.getsize(path)
        row = self.conn.execute("SELECT size, offset, open_turn, session_id FROM files WHERE path=?",
                                (path,)).fetchone()
        offset = row[1] if row else 0
        if row and size < row[1]:
            offset = 0  # rewritten or truncated: start over; the uuid dedupe makes the replay harmless
        self.session = os.path.splitext(os.path.basename(path))[0]
        self.title = self.first_ts = self.last_ts = ""
        self.buf = None
        if row and row[2] and offset:
            self.start_turn_resume(row[2])
        if offset >= size:
            self.conn.execute("INSERT OR REPLACE INTO files VALUES (?,?,?,?,?,1)",
                              (path, size, offset, row[2] if row else None, self.session))
            return True
        complete = True
        n = 0
        start = offset
        with open(path, "rb") as fh:
            fh.seek(offset)
            for line in fh:
                if not line.endswith(b"\n"):
                    break  # the live tail: a half-written line is read next time
                offset += len(line)
                n += 1
                if b'"user"' in line or b'"assistant"' in line or b"queued_command" in line \
                        or b"custom-title" in line:
                    try:
                        rec = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(rec, dict):
                        self.handle(rec)
                if n % 2000 == 0 and self.deadline is not None and time.time() > self.deadline:
                    complete = False
                    break
        self.flush()
        self.stats["lines"] += n
        self.stats["bytes"] += offset - start
        self.conn.execute("INSERT OR REPLACE INTO files VALUES (?,?,?,?,?,?)",
                          (path, size, offset, self.buf.key if self.buf else None, self.session,
                           int(complete and offset >= size)))
        self.record_session(path)
        self.conn.commit()
        return complete

    def start_turn_resume(self, key: str) -> None:
        """Reopen the turn a previous run left open, so its reply keeps growing across runs."""
        row = self.conn.execute("SELECT id FROM turns WHERE key=?", (key,)).fetchone()
        if row:
            self.start_turn(key, "", "", "")

    def record_session(self, path: str) -> None:
        """Upsert the session's title and time span."""
        old = self.conn.execute("SELECT title, first_ts, last_ts FROM sessions WHERE id=?",
                                (self.session,)).fetchone()
        title = self.title or (old[0] if old else "") or ""
        first = min([x for x in (self.first_ts, old[1] if old else "") if x] or [""])
        last = max([self.last_ts, old[2] if old and old[2] else ""])
        self.conn.execute("INSERT OR REPLACE INTO sessions VALUES (?,?,?,?,?)",
                          (self.session, title, first, last, path))


def transcript_files(projects: List[str]) -> List[str]:
    """Conversation transcripts: <root>/<project>/<session>.jsonl only. Subagent transcripts (<session>/subagents/...)
    belong to their parent session and are not indexed on their own. Oldest first, so parents precede forks."""
    found = []
    for root in projects:
        if not os.path.isdir(root):
            continue
        for proj in sorted(os.scandir(root), key=lambda e: e.name):
            if not proj.is_dir():
                continue
            for ent in os.scandir(proj.path):
                if ent.is_file() and ent.name.endswith(".jsonl"):
                    found.append((ent.stat().st_mtime, ent.path))
    return [p for _, p in sorted(found)]


def ingest(conn: sqlite3.Connection, projects: List[str], budget_s: Optional[float] = None,
           log: Callable[[str], None] = out, files: Optional[List[str]] = None) -> Dict[str, int]:
    """Stream new transcript bytes into the index. `files` names the transcripts to read (the Stop hook passes the one
    transcript that just grew, so the run is O(new bytes)); None scans every root in `projects`."""
    deadline = time.time() + budget_s if budget_s else None
    ing = Ingestor(conn, deadline)
    paths = transcript_files(projects) if files is None else [os.path.abspath(f) for f in files if f.endswith(".jsonl")]
    for path in paths:
        if deadline is not None and time.time() > deadline:
            ing.stats["incomplete"] += 1
            continue
        try:
            row = conn.execute("SELECT size, offset FROM files WHERE path=?", (path,)).fetchone()
            if row and row[1] >= os.path.getsize(path) >= row[0]:
                continue
            ing.stats["files"] += 1
            if not ing.ingest_file(path):
                ing.stats["incomplete"] += 1
        except OSError as exc:
            log("skip %s: %s" % (path, exc))
    conn.execute("INSERT OR REPLACE INTO meta VALUES ('last_ingest', ?)", (datetime.datetime.now().isoformat(),))
    score_new_turns(conn)
    conn.commit()
    ing.stats["transcripts"] = len(paths)
    return ing.stats


# --------------------------------------------------------------------------------------------- rulings

#: (pattern, points, name). A ruling is a human turn that sets direction; these are heuristics. The manual `tag`
#: command is the authority and is never overwritten.
_DIRECTIVE = [
    (re.compile(r"(?i)\b(from now on|going forward|henceforth|moving forward|in future)\b"), 3, "standing"),
    (re.compile(r"(?i)\b(i want|i need|i would like|i'd like|i prefer|my rule|the rule|ruling|my call)\b"), 2, "want"),
    (re.compile(r"(?i)\b(always|never)\b"), 1, "always-never"),
    (re.compile(r"(?i)\b(do not|don't|dont|must not|must|should not|shouldn't|stop)\b"), 1, "must"),
    (re.compile(r"(?i)\b(remember|keep in mind|make sure|ensure)\b"), 1, "remember"),
    (re.compile(r"(?i)\b(decided|decision|let's|lets|the plan|priority|prioriti[sz]e|instead of|rather than)\b"),
     1, "decision"),
    (re.compile(r"(?i)^\s*(yes|yep|yeah|approved|approve|go ahead|do it|proceed|agreed|sounds good)\b"), 2,
     "approval"),
]
_LESSON = [
    (re.compile(r"(?i)\b(why did you|you should have|you shouldn't have|you didn't|you forgot|you missed)\b"), 3,
     "blame"),
    (re.compile(r"(?i)\b(lesson|root cause|never again|don't ever|do not ever|i told you|i already said)\b"), 3,
     "lesson"),
    (re.compile(r"(?i)\b(mistakes?|wrong|incorrect|broke|broken|regress\w*|incident|wasted|errored|went wrong)\b"),
     2, "fault"),
    (re.compile(r"(?i)\b(again|still|keeps?|repeated)\b"), 1, "repeat"),
]
MIN_RULING_SCORE = 2
_SENTENCE_END = re.compile(r"[.!?;](?:\s|$)")
_PASTED = re.compile(r"<pasted_content[^>]*>.*?</pasted_content[^>]*>", re.S)


def own_words(text: str) -> str:
    """The human's text without blocks pasted in from elsewhere (someone else's words, not a ruling)."""
    return _PASTED.sub(" ", text).strip()


def rule_score(text: str) -> Tuple[int, str, str]:
    """(score, kind, reasons) for one human turn; kind is 'ruling', 'lesson' or '' when it does not qualify."""
    text = own_words(text)
    head = text[:1500]
    if len(text) < 12:
        return 0, "", ""
    direct, lesson, why = 0, 0, []
    for pat, pts, name in _DIRECTIVE:
        if pat.search(head):
            direct += pts
            why.append(name)
    for pat, pts, name in _LESSON:
        if pat.search(head):
            lesson += pts
            why.append(name)
    if len(text) >= 200 and direct:
        direct += 1
    score = direct + lesson
    if lesson >= 3 and lesson >= direct:
        return score, "lesson", ",".join(why)
    if direct >= MIN_RULING_SCORE:
        return score, "ruling", ",".join(why)
    return 0, "", ""


def make_title(text: str) -> str:
    """A short title: the first sentence-ish run of the text, whitespace collapsed."""
    flat = re.sub(r"\s+", " ", text).strip()
    for m in _SENTENCE_END.finditer(flat):
        if m.start() >= 15:  # a dot inside "8.24$" or "e.g." is not the end
            return flat[:m.start()][:100].strip()
    return flat[:100].strip()


def score_new_turns(conn: sqlite3.Connection) -> int:
    """Apply the heuristics to turns not yet scored (typed and queued human turns only; a chip is Q/A, not a sentence,
    and a brief is a dispatched prompt). Manual tags are never touched."""
    last = int(((conn.execute("SELECT v FROM meta WHERE k='scored_upto'").fetchone() or ["0"])[0]))
    rows = conn.execute("SELECT id, user_text FROM turns WHERE id>? AND kind IN ('human','queued') ORDER BY id",
                        (last,)).fetchall()
    n, top = 0, last
    for tid, text in rows:
        top = tid
        score, kind, why = rule_score(text)
        if kind:
            conn.execute("INSERT OR IGNORE INTO rulings VALUES (?,?,?,?,?,?)",
                         (tid, kind, score, "heuristic", make_title(own_words(text)), why))
            n += 1
    conn.execute("INSERT OR REPLACE INTO meta VALUES ('scored_upto', ?)", (str(top),))
    return n


def rescore(conn: sqlite3.Connection) -> int:
    """Re-run the heuristics over every turn (after the rules change). Manual tags are kept."""
    conn.execute("DELETE FROM rulings WHERE source='heuristic'")
    conn.execute("INSERT OR REPLACE INTO meta VALUES ('scored_upto', '0')")
    n = score_new_turns(conn)
    conn.commit()
    return n


# --------------------------------------------------------------------------------------------- queries

def fts_expr(words: str, any_word: bool = False) -> str:
    """An FTS5 MATCH expression of the quoted word tokens (AND by default, OR with any_word)."""
    toks = re.findall(r"[A-Za-z0-9_]+\*?", words)
    quoted = ['"%s"*' % t[:-1] if t.endswith("*") else '"%s"' % t for t in toks]
    return (" OR " if any_word else " ").join(quoted)


def _day(ts: str) -> str:
    return ts[:10]


def query(conn: sqlite3.Connection, words: str, limit: int = 10, any_word: bool = False) -> List[Dict[str, Any]]:
    """Every-word FTS5 search over every turn kind, bm25 order, with snippets."""
    expr = fts_expr(words, any_word)
    if not expr:
        return []
    rows = conn.execute(
        "SELECT t.id, t.ts, t.kind, snippet(turns_fts,0,'[',']','...',20), snippet(turns_fts,1,'[',']','...',24), "
        "(SELECT COUNT(*) FROM turn_sessions s WHERE s.turn_id=t.id) "
        "FROM turns_fts JOIN turns t ON t.id=turns_fts.rowid WHERE turns_fts MATCH ? ORDER BY bm25(turns_fts) LIMIT ?",
        (expr, limit)).fetchall()
    return [{"id": r[0], "ts": r[1], "kind": r[2], "user": r[3], "reply": r[4], "sessions": r[5]} for r in rows]


#: Words that carry no meaning for recall; dropped from the question before it meets the index (with them in, an OR
#: query ranks turns that merely repeat "what did they say" above the turn that holds the answer).
STOP_WORDS = frozenset("""a about after again all an and any are as at be because been before being but by can could did do does
doing done for from had has have he her here him his how i if in into is it its just me more most my no nor not of off on
only or other our out over same she should so some such than that the their them then there these they this those
through to too under until up very was we were what when where which while who whom why will with would you your yours
say said says tell told ask asked want wanted earlier""".split())
_WORD = re.compile(r"[a-z0-9]+")
RANK_CANDIDATES = 1000
RANK_REPLY_CHARS = 2000
RANK_HUMAN_WEIGHT = 2
#: The turns a question is answered from by default: typed and queued human words and chips (a brief is a dispatched
#: prompt, not the human's word).
RANK_KINDS: Tuple[str, ...] = ("human", "queued", CHIP_KIND)


def query_tokens(words: str) -> List[str]:
    """Lower-case word tokens, stop-words and single letters dropped (the FTS tokenizer splits the same way)."""
    return [w for w in _WORD.findall(words.lower()) if w not in STOP_WORDS and len(w) > 1]


def _tfidf_vector(counts: Dict[str, float], idf: Callable[[str], float]) -> Dict[str, float]:
    vec = {t: (1.0 + math.log(c)) * idf(t) for t, c in counts.items() if c > 0}
    norm = math.sqrt(sum(x * x for x in vec.values())) or 1.0
    return {t: x / norm for t, x in vec.items()}


def ranked_query(conn: sqlite3.Connection, words: str, limit: int = 10, since: str = "",
                 candidates: int = RANK_CANDIDATES, kinds: Optional[Tuple[str, ...]] = RANK_KINDS) -> List[Dict[str, Any]]:
    """Meaning-ish search without a model. FTS5 OR over the question's tokens picks `candidates` turns by bm25; a
    TF-IDF cosine over the human's text (weight RANK_HUMAN_WEIGHT) plus the first RANK_REPLY_CHARS of the reply reranks
    them. Document frequencies come from turns_vocab, which FTS5 maintains, so no second count of anything is stored.
    A paraphrase whose words never all appear in one turn still finds it; an every-word AND would not. kinds=None
    searches every kind."""
    toks = query_tokens(words)
    if not toks:
        return []
    expr = " OR ".join('"%s"' % t for t in toks)
    kind_sql = "" if not kinds else " AND t.kind IN (%s)" % ",".join("?" * len(kinds))
    rows = conn.execute(
        "SELECT t.id, t.ts, t.kind, t.user_text, substr(t.asst_text, 1, ?) FROM turns_fts JOIN turns t "
        "ON t.id=turns_fts.rowid WHERE turns_fts MATCH ? AND t.ts>=?%s ORDER BY bm25(turns_fts) LIMIT ?" % kind_sql,
        (RANK_REPLY_CHARS, expr, since) + tuple(kinds or ()) + (candidates,)).fetchall()
    if not rows:
        return []
    n_docs = conn.execute("SELECT COUNT(*) FROM turns").fetchone()[0]
    df = dict(conn.execute("SELECT term, doc FROM turns_vocab").fetchall())

    def idf(term: str) -> float:
        return math.log((1.0 + n_docs) / (1.0 + df.get(term, 0)))

    qcounts: Dict[str, float] = {}
    for t in toks:
        qcounts[t] = qcounts.get(t, 0.0) + 1.0
    qv = _tfidf_vector(qcounts, idf)
    scored = []
    for tid, ts, kind, user_text, reply in rows:
        counts: Dict[str, float] = {}
        mine, context = chip_sides(user_text) if kind == CHIP_KIND else (user_text, reply or "")
        for t in query_tokens(mine):
            counts[t] = counts.get(t, 0.0) + RANK_HUMAN_WEIGHT
        for t in query_tokens(context):
            counts[t] = counts.get(t, 0.0) + 1.0
        dv = _tfidf_vector(counts, idf)
        score = sum(w * dv.get(t, 0.0) for t, w in qv.items())
        scored.append((score, tid, ts, kind, user_text, reply))
    scored.sort(key=lambda r: (-r[0], -r[1]))
    out_rows = []
    for score, tid, ts, kind, user_text, reply in scored[:limit]:
        sessions = conn.execute("SELECT COUNT(*) FROM turn_sessions WHERE turn_id=?", (tid,)).fetchone()[0]
        out_rows.append({"id": tid, "ts": ts, "kind": kind, "score": round(score, 3), "user": user_text,
                         "reply": reply or "", "sessions": sessions})
    return out_rows


def _one_line(text: str, n: int = 110) -> str:
    return re.sub(r"\s+", " ", text).strip()[:n]


STAT_QUERIES: List[Tuple[str, str]] = [
    ("turns", "SELECT COUNT(*) FROM turns"),
    ("sessions", "SELECT COUNT(*) FROM sessions"),
    ("files", "SELECT COUNT(*) FROM files"),
    ("files done", "SELECT COUNT(*) FROM files WHERE done=1"),
    ("rulings", "SELECT COUNT(*) FROM rulings WHERE kind='ruling'"),
    ("lessons", "SELECT COUNT(*) FROM rulings WHERE kind='lesson'"),
    ("chips", "SELECT COUNT(*) FROM turns WHERE kind='%s'" % CHIP_KIND),
    ("merged turns", "SELECT COUNT(*) FROM turns WHERE merged=1"),
    ("turns in >1 session", "SELECT COUNT(*) FROM (SELECT turn_id FROM turn_sessions GROUP BY turn_id "
                            "HAVING COUNT(*)>1)"),
]


def stats(conn: sqlite3.Connection) -> List[Tuple[str, int]]:
    """(label, count) for each line of STAT_QUERIES; the `stats` command and the state page both read it."""
    return [(label, conn.execute(sql).fetchone()[0]) for label, sql in STAT_QUERIES]


# --------------------------------------------------------------------------------------------- state page

def git_out(repo: str, args: List[str]) -> str:
    """stdout of `git -C repo <args>`, or '' on any failure."""
    try:
        res = subprocess.run(["git", "-C", repo] + args, capture_output=True, text=True, timeout=60,
                             encoding="utf-8", errors="replace")
    except (OSError, subprocess.SubprocessError):
        return ""
    return res.stdout if res.returncode == 0 else ""


_GATE = re.compile(r"\b\d+ passed\b[^\n]*")


def repo_merges(repo: str, n: int = 6) -> Tuple[str, List[Tuple[str, str, str, str]]]:
    """(ref, [(sha, date, subject, gate line)]) for the last merges of one repo. A repo that merges by fast-forward
    has no merge commits, so it falls back to commits whose subject carries a test-gate line ('N passed')."""
    ref = "HEAD"
    for cand in ("main", "master"):
        if git_out(repo, ["rev-parse", "--verify", "--quiet", cand]).strip():
            ref = cand
            break
    raw = git_out(repo, ["log", ref, "--merges", "-n", str(n), "--format=%h%x1f%cs%x1f%s%x1f%b%x1e"])
    rows = []
    for rec in raw.split("\x1e"):
        parts = rec.strip("\n").split("\x1f")
        if len(parts) < 3 or not parts[0].strip():
            continue
        gate = _GATE.search(parts[2] + "\n" + (parts[3] if len(parts) > 3 else ""))
        rows.append((parts[0].strip(), parts[1], parts[2], gate.group(0)[:100] if gate else ""))
    if not rows:
        raw = git_out(repo, ["log", ref, "-n", "300", "--format=%h%x1f%cs%x1f%s"])
        for line in raw.splitlines():
            parts = line.split("\x1f")
            gate = _GATE.search(parts[2]) if len(parts) == 3 else None
            if gate:
                rows.append((parts[0], parts[1], parts[2], gate.group(0)[:100]))
                if len(rows) >= n:
                    break
    return ref, rows


def _is_git_checkout(repo: str) -> bool:
    return os.path.isdir(os.path.join(repo, ".git")) or os.path.isfile(os.path.join(repo, ".git"))


def render_state(conn: sqlite3.Connection, repos: Optional[List[str]] = None,
                 now: Optional[datetime.datetime] = None) -> str:
    """The state page: a fresh thread reads it first to see what the index holds and what was decided lately."""
    now = now or datetime.datetime.now()
    since = (now - datetime.timedelta(days=7)).strftime("%Y-%m-%d")
    lines: List[str] = []
    lines.append("# THREAD INDEX STATE (generated; do not edit)")
    lines.append("")
    lines.append("Generated %s by `python tools/thread_index.py state`." % now.strftime("%Y-%m-%d %H:%M"))
    lines.append("")
    lines.append("## Index")
    lines.append("")
    for label, n in stats(conn):
        lines.append("- %s: %d" % (label, n))
    last = (conn.execute("SELECT v FROM meta WHERE k='last_ingest'").fetchone() or ["never"])[0]
    lines.append("- last ingest: %s" % last[:16])
    lines.append("")
    lines.append("## Recent rulings and lessons (since %s; `rulings --since`, `show <id>`)" % since)
    lines.append("")
    rows = conn.execute("SELECT t.id, t.ts, r.kind, r.title FROM rulings r JOIN turns t ON t.id=r.turn_id "
                        "WHERE t.ts>=? AND (r.source='manual' OR r.score>=4) ORDER BY t.ts DESC LIMIT 12",
                        (since,)).fetchall()
    for tid, ts, kind, title in rows:
        lines.append("- #%d %s %s: %s" % (tid, _day(ts), kind, _one_line(scrub(title or ""), 120)))
    if not rows:
        lines.append("- none")
    lines.append("")
    lines.append("## Recent merged turns (since %s; `merged --since`)" % since)
    lines.append("")
    rows = conn.execute("SELECT id, ts, shas, user_text, asst_text FROM turns WHERE merged=1 AND ts>=? "
                        "ORDER BY ts DESC LIMIT 10", (since,)).fetchall()
    for tid, ts, shas, user_text, reply in rows:
        lines.append("- #%d %s shas=%s | %s" % (tid, ts[:16], ",".join(x for x in shas.split("\n")[:4] if x),
                                               _one_line(scrub(reply or user_text), 100)))
    if not rows:
        lines.append("- none")
    repos = default_repos() if repos is None else repos
    if repos:
        lines.append("")
        lines.append("## Last merges and their gate lines")
        lines.append("")
        for repo in repos:
            label = os.path.basename(os.path.abspath(repo)) or repo
            if not _is_git_checkout(repo):
                lines.append("- %s: not a git checkout" % label)
                continue
            ref, merges = repo_merges(repo)
            lines.append("- %s (%s):" % (label, ref))
            for sha, day, subject, gate in merges:
                lines.append("  - %s %s %s%s" % (sha, day, _one_line(scrub(subject), 120),
                                                ("  -> " + gate) if gate else ""))
            if not merges:
                lines.append("  - (no merge commits found)")
    lines.append("")
    return ascii_only("\n".join(lines))


def write_state(conn: sqlite3.Connection, path: str, repos: Optional[List[str]] = None) -> str:
    """Write the state page atomically to `path`; returns the path."""
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path + ".tmp", "w", encoding="ascii", newline="\n") as fh:
        fh.write(render_state(conn, repos))
    os.replace(path + ".tmp", path)
    return path


# --------------------------------------------------------------------------------------------- rescrub

#: Every stored text column the scrub governs: (table, key column, text columns). ONE list; rescrub and scan read it.
SCRUBBED_COLUMNS: List[Tuple[str, str, Tuple[str, ...]]] = [
    ("turns", "id", ("user_text", "asst_text", "tools")),
    ("rulings", "turn_id", ("title",)),
    ("sessions", "id", ("title",)),
]


def scan_secrets(conn: sqlite3.Connection) -> Dict[str, int]:
    """Rows whose stored text the CURRENT scrub would still change, per table. Counts only; never a value."""
    found: Dict[str, int] = {}
    for table, _key, cols in SCRUBBED_COLUMNS:
        n = 0
        for row in conn.execute("SELECT %s FROM %s" % (", ".join(cols), table)):
            if any(isinstance(v, str) and scrub(v) != v for v in row):
                n += 1
        found[table] = n
    return found


def backup_db(db: str, when: Optional[datetime.datetime] = None) -> str:
    """A consistent copy of the database file (sqlite backup API, so a WAL tail is included) named
    <db>.bak-<YYYYmmddTHHMMSS> beside it. Refuses to overwrite an existing backup."""
    stamp = (when or datetime.datetime.now()).strftime("%Y%m%dT%H%M%S")
    dest = "%s.bak-%s" % (db, stamp)
    if os.path.exists(dest):
        raise FileExistsError(dest)
    src = sqlite3.connect(db, timeout=120)
    try:
        dst = sqlite3.connect(dest)
        try:
            src.backup(dst)
        finally:
            dst.close()
    finally:
        src.close()
    return dest


def rescrub(conn: sqlite3.Connection, db: str, backup: Callable[[str], str] = backup_db) -> Dict[str, Any]:
    """Re-scrub every stored row in place with the current scrub, after a timestamped backup of the file.
    Returns counts per table (rows changed), the backup path and the residue scan afterwards; never a value.
    The FTS triggers propagate each UPDATE, so the search index follows."""
    dest = backup(db)
    changed: Dict[str, int] = {}
    for table, key, cols in SCRUBBED_COLUMNS:
        n = 0
        rows = conn.execute("SELECT %s, %s FROM %s" % (key, ", ".join(cols), table)).fetchall()
        for row in rows:
            new = [scrub(v) if isinstance(v, str) else v for v in row[1:]]
            if any(a != b for a, b in zip(new, row[1:])):
                conn.execute("UPDATE %s SET %s WHERE %s=?" % (table, ", ".join("%s=?" % c for c in cols), key),
                             tuple(new) + (row[0],))
                n += 1
        changed[table] = n
    conn.commit()
    return {"backup": dest, "changed": changed, "residue": scan_secrets(conn)}


# --------------------------------------------------------------------------------------------- CLI

def main(argv: Optional[List[str]] = None) -> int:
    """The command line. Returns the process exit code."""
    ap = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    ap.add_argument("--db", default=None, help="index database (default: $%s or ~/.thread-index/index.sqlite)" % ENV_DB)
    ap.add_argument("--projects", action="append", default=None,
                    help="transcript root, repeatable (default: $%s or ~/.claude/projects)" % ENV_PROJECTS)
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("ingest")
    p.add_argument("--budget", type=float, default=None, help="seconds; resumable by byte offset")
    p.add_argument("--file", action="append", default=None,
                   help="one transcript to read (repeatable); default: every transcript under the roots")
    p = sub.add_parser("query")
    p.add_argument("words")
    p.add_argument("--limit", type=int, default=10)
    p.add_argument("--all", action="store_true", help="every word must appear (bm25 order, every kind)")
    p.add_argument("--since", default="", help="only turns at or after this UTC date/time")
    p.add_argument("--kinds", default=",".join(RANK_KINDS),
                   help="turn kinds to answer from (default: %s; 'all' for every kind)" % ",".join(RANK_KINDS))
    p = sub.add_parser("show")
    p.add_argument("id", type=int)
    for name in ("rulings", "lessons", "merged"):
        p = sub.add_parser(name)
        p.add_argument("--since", default="1970-01-01")
        p.add_argument("--limit", type=int, default=40)
        if name == "rulings":
            p.add_argument("--min-score", type=int, default=MIN_RULING_SCORE)
    p = sub.add_parser("tag")
    p.add_argument("id", type=int)
    p.add_argument("title")
    p.add_argument("--kind", choices=["ruling", "lesson"], default="ruling")
    p = sub.add_parser("untag")
    p.add_argument("id", type=int)
    sub.add_parser("rescore")
    sub.add_parser("stats")
    p = sub.add_parser("state")
    p.add_argument("--out", default=None, help="page path (default: STATE.md beside the database)")
    p.add_argument("--repo", action="append", default=None,
                   help="git repo whose merges to list, repeatable (default: $%s)" % ENV_REPOS)
    sub.add_parser("scan-secrets")
    sub.add_parser("rescrub")
    a = ap.parse_args(argv)

    projects = a.projects or default_projects()
    dbp = a.db or default_db()
    conn = open_db(dbp)
    try:
        return _dispatch(a, conn, dbp, projects)
    finally:
        conn.close()


def _dispatch(a: argparse.Namespace, conn: sqlite3.Connection, dbp: str, projects: List[str]) -> int:
    """Run one parsed command against an open index."""
    if a.cmd == "ingest":
        st = ingest(conn, projects, a.budget, files=a.file)
        out("ingest: " + json.dumps(st))
        return 0
    if a.cmd == "query":
        kinds = None if a.kinds == "all" else tuple(k for k in a.kinds.split(",") if k)
        hits = query(conn, a.words, a.limit) if a.all else ranked_query(conn, a.words, a.limit, a.since, kinds=kinds)
        for h in hits:
            out("#%d %s %s sessions=%d%s" % (h["id"], h["ts"][:16], h["kind"], h["sessions"],
                                             (" score=%.3f" % h["score"]) if "score" in h else ""))
            out("   user: " + _one_line(h["user"], 160))
            out("   reply: " + _one_line(h["reply"], 160))
        out("%d hits" % len(hits))
        return 0
    if a.cmd == "show":
        row = conn.execute("SELECT id, ts, kind, user_text, asst_text, tools, shas, paths, merged FROM turns "
                           "WHERE id=?", (a.id,)).fetchone()
        if not row:
            out("no such turn")
            return 1
        sess = [r[0] for r in conn.execute("SELECT session_id FROM turn_sessions WHERE turn_id=?", (a.id,))]
        out("#%d %s %s merged=%s sessions=%s" % (row[0], row[1], row[2], bool(row[8]), ",".join(sess)))
        out("USER: " + row[3])
        out("REPLY: " + row[4])
        out("TOOLS:\n" + row[5])
        out("SHAS: " + row[6].replace("\n", " "))
        out("PATHS: " + row[7].replace("\n", " "))
        return 0
    if a.cmd in ("rulings", "lessons"):
        sql = ("SELECT t.id, t.ts, r.kind, r.score, r.source, r.title FROM rulings r JOIN turns t ON t.id=r.turn_id "
               "WHERE t.ts>=? AND (r.source='manual' OR r.score>=?) %s ORDER BY t.ts DESC LIMIT ?")
        kind = " AND r.kind='lesson'" if a.cmd == "lessons" else ""
        rows = conn.execute(sql % kind, (a.since, getattr(a, "min_score", MIN_RULING_SCORE), a.limit)).fetchall()
        for tid, ts, k, score, src, title in rows:
            out("#%d %s %-6s s=%d %s %s" % (tid, ts[:10], k, score, src[0], title))
        out("%d rows" % len(rows))
        return 0
    if a.cmd == "merged":
        rows = conn.execute("SELECT id, ts, shas, user_text, asst_text FROM turns WHERE merged=1 AND ts>=? "
                            "ORDER BY ts DESC LIMIT ?", (a.since, a.limit)).fetchall()
        for tid, ts, shas, user_text, reply in rows:
            out("#%d %s shas=%s | %s" % (tid, ts[:16], ",".join(shas.split("\n")[:4]), _one_line(reply or user_text, 100)))
        out("%d rows" % len(rows))
        return 0
    if a.cmd == "tag":
        if not conn.execute("SELECT 1 FROM turns WHERE id=?", (a.id,)).fetchone():
            out("no such turn")
            return 1
        conn.execute("INSERT OR REPLACE INTO rulings VALUES (?,?,?,?,?,?)",
                     (a.id, a.kind, 99, "manual", scrub(a.title)[:100], "manual"))
        conn.commit()
        out("tagged #%d as %s" % (a.id, a.kind))
        return 0
    if a.cmd == "untag":
        conn.execute("DELETE FROM rulings WHERE turn_id=? AND source='manual'", (a.id,))
        conn.commit()
        return 0
    if a.cmd == "rescore":
        out("rescored: %d heuristic rulings" % rescore(conn))
        return 0
    if a.cmd == "stats":
        for label, n in stats(conn):
            out("%s: %d" % (label, n))
        return 0
    if a.cmd == "state":
        path = a.out or os.path.join(os.path.dirname(os.path.abspath(dbp)), "STATE.md")
        out("wrote " + write_state(conn, path, a.repo))
        return 0
    if a.cmd == "scan-secrets":
        res = scan_secrets(conn)
        out(json.dumps(res))
        return 0 if not any(res.values()) else 2
    if a.cmd == "rescrub":
        res = rescrub(conn, dbp)
        out(json.dumps(res))
        return 0 if not any(res["residue"].values()) else 2
    return 1


if __name__ == "__main__":
    sys.exit(main())
