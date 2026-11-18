"""Tests for tools/thread_index.py and tools/thread_index_hook.py.

Fixtures are small and synthetic. No real transcript and no real home directory is ever read: every test points the
database and the transcript roots at tmp_path, and the home directory and THREAD_INDEX_* variables are patched.
Fake secrets are built by concatenation at runtime so no literal in this file looks like a real credential.
"""
from __future__ import annotations

import datetime
import io
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import time
from typing import Any, Dict, List

import pytest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TOOLS = os.path.join(REPO, "tools")
if TOOLS not in sys.path:
    sys.path.insert(0, TOOLS)
import thread_index as TI  # noqa: E402
import thread_index_hook as H  # noqa: E402

#: A synthetic token of the generated-key shape: 16+ mixed alphanumerics, one underscore, 8+ more.
SYN = "7qLmNoPqRsTuVwXyZ9Ab" + "_" + "3CdEfGh1234"


# ------------------------------------------------------------------------------------------ fixture builders

def user(uuid: str, text: str, ts: str, origin: Any = "human", **extra: Any) -> Dict[str, Any]:
    rec: Dict[str, Any] = {"type": "user", "uuid": uuid, "timestamp": ts, "sessionId": "S", "isSidechain": False,
                           "message": {"role": "user", "content": text}}
    if origin:
        rec["origin"] = {"kind": origin}
    rec.update(extra)
    return rec


def asst(uuid: str, blocks: List[Dict[str, Any]], ts: str) -> Dict[str, Any]:
    return {"type": "assistant", "uuid": uuid, "timestamp": ts, "sessionId": "S", "isSidechain": False,
            "message": {"role": "assistant", "content": blocks}}


def text_block(text: str) -> Dict[str, Any]:
    return {"type": "text", "text": text}


def bash(cmd: str, desc: str = "") -> Dict[str, Any]:
    inp: Dict[str, Any] = {"command": cmd}
    if desc:
        inp["description"] = desc
    return {"type": "tool_use", "id": "t1", "name": "Bash", "input": inp}


def result(uuid: str, text: str, ts: str) -> Dict[str, Any]:
    return {"type": "user", "uuid": uuid, "timestamp": ts, "sessionId": "S", "isSidechain": False,
            "toolUseResult": {"ok": True},
            "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": text}]}}


def queued(uuid: str, text: str, ts: str) -> Dict[str, Any]:
    return {"type": "attachment", "uuid": uuid, "timestamp": ts, "sessionId": "S", "isSidechain": False,
            "attachment": {"type": "queued_command", "commandMode": "prompt", "prompt": text,
                           "origin": {"kind": "human"}}}


def write_jsonl(path: str, recs: List[Dict[str, Any]], tail: str = "") -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        for r in recs:
            fh.write(json.dumps(r) + "\n")
        fh.write(tail)


@pytest.fixture(autouse=True)
def isolate(tmp_path, monkeypatch):
    """No test sees the real home directory or the caller's THREAD_INDEX_* settings."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    for name in (TI.ENV_PROJECTS, TI.ENV_DB, TI.ENV_REPOS):
        monkeypatch.delenv(name, raising=False)
    return home


@pytest.fixture()
def env(tmp_path):
    projects = tmp_path / "projects"
    db = str(tmp_path / "idx" / "index.sqlite")
    conn = TI.open_db(db)
    box = {"tmp": tmp_path, "projects": str(projects), "db": db, "conn": conn,
           "base": ["--db", db, "--projects", str(projects)]}
    yield box
    box["conn"].close()


def sess_path(env: Dict[str, Any], name: str, proj: str = "P") -> str:
    return os.path.join(env["projects"], proj, name + ".jsonl")


BASE = [
    user("u1", "From now on never merge without the whole suite. Remember commit abc1234 stays.", "2026-10-01T10:00:00Z"),
    asst("a1", [text_block("Understood. Checking tools/thread_index.py now."), bash("git merge feature/x", "merge it")],
         "2026-10-01T10:00:05Z"),
    result("r1", "[master 9f3c2d1] merge feature/x\n 1 file changed", "2026-10-01T10:00:09Z"),
    asst("a2", [text_block("Merged; 12 passed.")], "2026-10-01T10:00:20Z"),
]


# ------------------------------------------------------------------------------------------ locations

def test_default_roots_and_env_overrides(isolate, monkeypatch, tmp_path):
    assert TI.default_projects() == [os.path.join(str(isolate), ".claude", "projects")]
    assert TI.default_db() == os.path.join(str(isolate), ".thread-index", "index.sqlite")
    assert TI.default_repos() == []
    a, b = str(tmp_path / "a"), str(tmp_path / "b")
    monkeypatch.setenv(TI.ENV_PROJECTS, a + os.pathsep + os.pathsep + b)
    assert TI.default_projects() == [a, b]
    db = str(tmp_path / "envdb" / "x.sqlite")
    monkeypatch.setenv(TI.ENV_DB, db)
    assert TI.default_db() == db
    monkeypatch.setenv(TI.ENV_REPOS, a)
    assert TI.default_repos() == [a]


def test_cli_honours_the_env_variables(monkeypatch, tmp_path, capsys):
    projects = str(tmp_path / "envprojects")
    write_jsonl(os.path.join(projects, "P", "s.jsonl"), BASE)
    db = str(tmp_path / "envdb" / "x.sqlite")
    monkeypatch.setenv(TI.ENV_PROJECTS, projects)
    monkeypatch.setenv(TI.ENV_DB, db)
    assert TI.main(["ingest"]) == 0
    assert json.loads(capsys.readouterr().out.split("ingest: ", 1)[1])["turns_new"] == 1
    conn = sqlite3.connect(db)
    assert conn.execute("SELECT COUNT(*) FROM turns").fetchone()[0] == 1
    conn.close()
    # nothing was written under the (patched) home directory
    assert not os.path.exists(os.path.join(os.path.expanduser("~"), ".thread-index"))


def test_a_home_dir_path_is_stored_as_tilde(env, isolate):
    target = os.path.join(str(isolate), "proj", "sub", "x.py")
    assert TI.norm_path(target) == "~/proj/sub/x.py"
    assert TI.norm_path(str(isolate)) == "~"
    assert "~/proj/sub/x.py" in TI.paths_in("edit %s now" % target)
    sibling = str(isolate) + "-other" + os.sep + "y.py"  # a prefix that is not the home dir itself
    assert not TI.norm_path(sibling).startswith("~")
    recs = [user("u1", "look at %s please" % target, "2026-10-01T10:00:00Z"),
            asst("a1", [{"type": "tool_use", "id": "t", "name": "Read", "input": {"file_path": target}}],
                 "2026-10-01T10:00:01Z")]
    write_jsonl(sess_path(env, "s"), recs)
    TI.ingest(env["conn"], [env["projects"]])
    paths = env["conn"].execute("SELECT paths FROM turns").fetchone()[0].split("\n")
    assert paths == ["~/proj/sub/x.py"]


# ------------------------------------------------------------------------------------------ scrub / extraction

def test_scrub_hides_secret_shapes():
    key = "sk-" + "A1b2C3d4E5f6G7h8I9j0"
    bot = "123456789:" + "ABCdefGHIjklMNOpqrSTUvwxYZ012345678"
    bearer = "abcdefghijklmnop" + "1234"
    text = "use %s and bot %s and DATABASE_PASSWORD=hunter2 and Bearer %s and https://x/y?key=zzz" % (key, bot, bearer)
    got = TI.scrub(text)
    for bad in (key, bot, "hunter2", bearer, "key=zzz"):
        assert bad not in got
    assert got.count("<hidden>") >= 5


def test_scrub_hides_more_provider_shapes():
    cases = ["gh" + "p_" + "x" * 30, "AK" + "IA" + "ABCDEFGHIJKLMNOP", "xo" + "xb-" + "1234567890abc",
             "hf_" + "a" * 24, "sk_" + "live_" + "b" * 12, "postgres://bob:" + "pw1234" + "@db.example:5432/x"]
    for case in cases:
        got = TI.scrub("value %s end" % case)
        assert case not in got and "<hidden>" in got, case
    assert TI.scrub("postgres://bob:" + "pw1234" + "@db") == "postgres://bob:<hidden>@db"


def test_scrub_hides_long_mixed_token_but_keeps_paths_and_shas():
    tok = "Zk3" + "aB9xQ2" * 8
    text = "%s lives at tools/%s.py and commit 9f3c2d1" % (tok, "a" * 3)
    got = TI.scrub(text)
    assert tok not in got
    assert "tools/aaa.py" in got and "9f3c2d1" in got


def test_scrub_hides_quoted_names_headers_and_the_key_shape():
    """`val` is deliberately NOT key-shaped (no upper case), so each case is hidden by its own rule and nothing else."""
    val = "s3cr3t-value.42"
    for case, kept in (('"SERVICE_KEY": "%s"', '"SERVICE_KEY": "<hidden>"'), ("'apiKey': '%s'", "'apiKey': '<hidden>'"),
                       ('"api_key":"%s",', '"api_key":"<hidden>",'), ("SERVICE_KEY: '%s'", "SERVICE_KEY: '<hidden>'"),
                       ("X-Service-Key: %s", "X-Service-Key: <hidden>"), ("X-Auth-Token: %s", "X-Auth-Token: <hidden>")):
        assert TI.scrub(case % val) == kept, case
    assert TI.scrub("the key %s works" % SYN) == "the key <hidden> works"


def test_scrub_keeps_prose_paths_and_identifiers():
    keep = ["the key: is to remember the token count", '"the monkey": "banana"',
            "LARGE_CONSTANT_NAME_2 and my_var_name_42", "Model3_0p6B and sha256_prefix and thread_index.py",
            "DEFAULT_PROJECTS and RANK_KINDS and SCRUBBED_COLUMNS and MAX_TOKENS",
            "D:/work/project/tools/thread_index.py", "/home/you/project/tools/x.py",
            "git log 9f3c2d1..abc1234 -- tools/x.py"]
    for text in keep:
        assert TI.scrub(text) == text, text


def test_shas_and_paths_extraction():
    assert TI.shas_in("see 9f3c2d1 and 20261011 and deadbeef and abc-def1234") == ["9f3c2d1"]
    assert TI.shas_from_result("[master (root-commit) a1b2c3d] first\n[feat/X 0123abc] second") == ["a1b2c3d", "0123abc"]
    paths = TI.paths_in("edit D:\\work\\proj\\tools\\x.py and docs/NOTE_1.md, not http://a.com/b/c.html")
    assert "D:/work/proj/tools/x.py" in paths and "docs/NOTE_1.md" in paths
    assert not any("a.com" in p for p in paths)


def test_clean_user_text_strips_injected_blocks():
    text = "<system-reminder>hidden context</system-reminder>real words<task-notification>x</task-notification>"
    assert TI.clean_user_text(text) == "real words"


def test_prompt_of_kinds():
    assert TI.prompt_of(user("x", "hello there friend", "t")) == ("human", "hello there friend")
    assert TI.prompt_of(user("x", "dispatched brief text", "t", origin=None)) == ("brief", "dispatched brief text")
    assert TI.prompt_of(user("x", "<task-notification>x</task-notification>", "t", origin="task-notification")) is None
    assert TI.prompt_of(user("x", "peer words", "t", origin="peer")) is None
    assert TI.prompt_of(user("x", "meta words", "t", isMeta=True)) is None
    assert TI.prompt_of(result("x", "output", "t")) is None
    assert TI.prompt_of(user("x", "<system-reminder>only this</system-reminder>", "t")) is None
    assert TI.prompt_of(user("x", "This session is being continued from a previous", "t")) is None


# ------------------------------------------------------------------------------------------ ingest

def test_turn_assembly(env):
    write_jsonl(sess_path(env, "sess1"), BASE)
    st = TI.ingest(env["conn"], [env["projects"]])
    assert st["turns_new"] == 1
    row = env["conn"].execute("SELECT kind, user_text, asst_text, tools, shas, paths, merged FROM turns").fetchone()
    assert row[0] == "human"
    assert "never merge" in row[1]
    assert "Merged; 12 passed." in row[2] and "Understood" in row[2]
    assert "Bash: merge it" in row[3]
    assert "abc1234" in row[4] and "9f3c2d1" in row[4]
    assert "tools/thread_index.py" in row[5]
    assert row[6] == 1


def test_tool_summary_is_scrubbed_and_ascii_safe(env):
    secret = "sk-" + "Q" * 24
    recs = [user("u1", "go", "2026-10-01T10:00:00Z"),
            asst("a1", [bash("curl -H 'x: %s' http://h" % secret)], "2026-10-01T10:00:01Z")]
    write_jsonl(sess_path(env, "s"), recs)
    TI.ingest(env["conn"], [env["projects"]])
    tools = env["conn"].execute("SELECT tools FROM turns").fetchone()[0]
    assert secret not in tools and "Bash:" in tools and tools.isascii()


def test_tool_label_is_scrubbed_before_it_is_cut():
    secret = "sk-" + "Q" * 30
    cmd = "x" * (TI.TOOL_LABEL_CAP - 8) + secret  # the cut would land inside the key if it ran first
    line = TI.tool_line(bash(cmd))
    assert "sk-Q" not in line and "QQQQ" not in line


def test_brief_and_noise_are_not_rulings(env):
    recs = [user("b1", "From now on you must never skip the gate. Always remember it.", "2026-10-01T10:00:00Z", origin=None),
            user("p1", "From now on never skip the gate, always", "2026-10-01T10:01:00Z", origin="peer"),
            asst("a1", [text_block("ok")], "2026-10-01T10:00:03Z")]
    write_jsonl(sess_path(env, "s"), recs)
    TI.ingest(env["conn"], [env["projects"]])
    assert env["conn"].execute("SELECT kind FROM turns").fetchall() == [("brief",)]
    assert env["conn"].execute("SELECT COUNT(*) FROM rulings").fetchone()[0] == 0


def test_queued_prompt_is_a_human_turn(env):
    recs = [user("u1", "start", "2026-10-01T10:00:00Z"),
            asst("a1", [text_block("working")], "2026-10-01T10:00:01Z"),
            queued("q1", "also, always run the full suite from now on", "2026-10-01T10:00:02Z"),
            asst("a2", [text_block("noted")], "2026-10-01T10:00:03Z")]
    write_jsonl(sess_path(env, "s"), recs)
    TI.ingest(env["conn"], [env["projects"]])
    kinds = [r[0] for r in env["conn"].execute("SELECT kind FROM turns ORDER BY id")]
    assert kinds == ["human", "queued"]
    assert "noted" in env["conn"].execute("SELECT asst_text FROM turns WHERE kind='queued'").fetchone()[0]


def test_fork_dedupe_stores_each_turn_once(env):
    write_jsonl(sess_path(env, "parent"), BASE)
    fork = BASE + [user("u2", "next ask about the report", "2026-10-02T09:00:00Z"),
                   asst("a3", [text_block("reporting")], "2026-10-02T09:00:01Z")]
    write_jsonl(sess_path(env, "fork"), fork)
    st = TI.ingest(env["conn"], [env["projects"]])
    conn = env["conn"]
    assert conn.execute("SELECT COUNT(*) FROM turns").fetchone()[0] == 2
    assert st["turns_seen"] >= 1
    assert conn.execute("SELECT COUNT(*) FROM turn_sessions WHERE turn_id=1").fetchone()[0] == 2
    # the shared assistant text is not doubled
    assert conn.execute("SELECT asst_text FROM turns WHERE id=1").fetchone()[0].count("Merged; 12 passed.") == 1
    assert conn.execute("SELECT COUNT(*) FROM turn_sessions WHERE turn_id=2").fetchone()[0] == 1


def test_incremental_resume_with_half_written_tail(env):
    path = sess_path(env, "live")
    extra = json.dumps(asst("a9", [text_block("late reply")], "2026-10-01T10:05:00Z"))
    write_jsonl(path, BASE, tail=extra[:25])  # a line cut mid-write, no newline
    TI.ingest(env["conn"], [env["projects"]])
    assert "late reply" not in env["conn"].execute("SELECT asst_text FROM turns").fetchone()[0]
    with open(path, "a", encoding="utf-8", newline="\n") as fh:
        fh.write(extra[25:] + "\n")
        fh.write(json.dumps(user("u3", "another question", "2026-10-01T10:06:00Z")) + "\n")
    TI.ingest(env["conn"], [env["projects"]])
    rows = env["conn"].execute("SELECT user_text, asst_text FROM turns ORDER BY id").fetchall()
    assert len(rows) == 2
    assert "late reply" in rows[0][1]  # the open turn kept growing across the two runs
    assert rows[1][0] == "another question"
    again = TI.ingest(env["conn"], [env["projects"]])
    assert again["files"] == 0 and env["conn"].execute("SELECT COUNT(*) FROM turns").fetchone()[0] == 2


def test_budget_stops_and_next_run_resumes(env):
    recs = []
    for i in range(1500):
        recs.append(user("u%d" % i, "question number %d" % i, "2026-10-01T10:%02d:00Z" % (i % 60)))
        recs.append(asst("a%d" % i, [text_block("reply %d" % i)], "2026-10-01T10:%02d:01Z" % (i % 60)))
    write_jsonl(sess_path(env, "big"), recs)
    ing = TI.Ingestor(env["conn"], deadline=time.time() - 1)  # already out of time: stops at the first check
    assert ing.ingest_file(sess_path(env, "big")) is False
    skipped = TI.ingest(env["conn"], [env["projects"]], budget_s=-1.0)  # no time at all: the file is left alone
    assert skipped["incomplete"] == 1
    got = env["conn"].execute("SELECT COUNT(*) FROM turns").fetchone()[0]
    assert 0 < got < 1500
    TI.ingest(env["conn"], [env["projects"]])
    assert env["conn"].execute("SELECT COUNT(*) FROM turns").fetchone()[0] == 1500
    assert env["conn"].execute("SELECT done FROM files").fetchone()[0] == 1


def test_subagent_transcripts_are_not_indexed_alone(env):
    write_jsonl(sess_path(env, "main"), BASE)
    write_jsonl(os.path.join(env["projects"], "P", "main", "subagents", "agent-1.jsonl"),
                [user("sub1", "subagent prompt", "2026-10-01T11:00:00Z", origin=None)])
    TI.ingest(env["conn"], [env["projects"]])
    assert env["conn"].execute("SELECT COUNT(*) FROM files").fetchone()[0] == 1
    assert env["conn"].execute("SELECT COUNT(*) FROM turns").fetchone()[0] == 1


def test_ingest_file_reads_only_the_named_transcript(env, capsys):
    """The hook names the one transcript that grew; the root scan is skipped, other files stay un-indexed."""
    write_jsonl(sess_path(env, "a"), BASE)
    write_jsonl(sess_path(env, "b"), [user("u9", "a second session", "2026-10-02T10:00:00Z")])
    base = env["base"]
    assert TI.main(base + ["ingest", "--file", sess_path(env, "a")]) == 0
    st = json.loads(capsys.readouterr().out.split("ingest: ", 1)[1])
    assert st["files"] == 1 and st["turns_new"] == 1 and st["transcripts"] == 1
    conn = env["conn"]
    assert conn.execute("SELECT COUNT(*) FROM turns").fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM files").fetchone()[0] == 1
    # a second call with nothing new is a no-op; the file grows -> only the tail is read
    assert TI.main(base + ["ingest", "--file", sess_path(env, "a")]) == 0
    assert json.loads(capsys.readouterr().out.split("ingest: ", 1)[1])["bytes"] == 0
    with open(sess_path(env, "a"), "a", encoding="utf-8") as fh:
        fh.write(json.dumps(user("u2", "and one more ruling: never again", "2026-10-01T11:00:00Z")) + "\n")
    TI.main(base + ["ingest", "--file", sess_path(env, "a")])
    st = json.loads(capsys.readouterr().out.split("ingest: ", 1)[1])
    assert st["turns_new"] == 1 and st["lines"] == 1
    # a path that is not a transcript is ignored, not an error
    assert TI.main(base + ["ingest", "--file", os.path.join(env["projects"], "notes.txt")]) == 0
    st = json.loads(capsys.readouterr().out.split("ingest: ", 1)[1])
    assert st["files"] == 0 and st["transcripts"] == 0


def test_ingest_without_file_scans_every_root(env, capsys):
    write_jsonl(sess_path(env, "a"), BASE)
    write_jsonl(sess_path(env, "b"), [user("u9", "a second session", "2026-10-02T10:00:00Z")])
    other = str(env["tmp"] / "projects2")
    write_jsonl(os.path.join(other, "Q", "c.jsonl"), [user("u8", "a third session", "2026-10-03T10:00:00Z")])
    TI.main(env["base"] + ["--projects", other, "ingest"])
    assert json.loads(capsys.readouterr().out.split("ingest: ", 1)[1])["files"] == 3


def test_open_db_timeout_is_honoured(env):
    conn = TI.open_db(env["db"], timeout=1)
    assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 1000
    conn.close()


# ------------------------------------------------------------------------------------------ rulings, queries

def test_rule_score_cases():
    assert TI.rule_score("From now on never merge without the suite")[1] == "ruling"
    assert TI.rule_score("Yes, and ship the docs too")[1] == "ruling"
    assert TI.rule_score("why did you forget the test, that was a mistake again")[1] == "lesson"
    assert TI.rule_score("ok thanks")[1] == ""
    pasted = "<pasted_content id='1'>from now on never always must stop remember</pasted_content> sounds fine"
    assert TI.rule_score(pasted)[1] == ""


def test_make_title():
    assert TI.make_title("there are 8.24$ in credits on the account. I want more") == \
        "there are 8.24$ in credits on the account"
    assert TI.make_title("short") == "short"


def test_rulings_manual_tag_survives_and_cli(env, capsys):
    write_jsonl(sess_path(env, "s"), BASE + [user("u2", "looks fine to me, thanks a lot", "2026-10-03T08:00:00Z")])
    base = env["base"]
    assert TI.main(base + ["ingest"]) == 0
    capsys.readouterr()
    assert TI.main(base + ["rulings", "--since", "2026-10-01"]) == 0
    got = capsys.readouterr().out
    assert "ruling" in got and "From now on never merge" in got
    assert TI.main(base + ["tag", "2", "They liked the report", "--kind", "lesson"]) == 0
    capsys.readouterr()
    TI.main(base + ["ingest"])
    TI.main(base + ["lessons"])
    assert "They liked the report" in capsys.readouterr().out
    conn = env["conn"]
    assert conn.execute("SELECT source FROM rulings WHERE turn_id=2").fetchone()[0] == "manual"
    TI.score_new_turns(conn)  # a re-score never overwrites a manual tag
    conn.commit()
    assert conn.execute("SELECT title FROM rulings WHERE turn_id=2").fetchone()[0] == "They liked the report"
    TI.main(base + ["rulings", "--since", "2026-10-02"])
    assert "From now on never merge" not in capsys.readouterr().out
    assert TI.main(base + ["untag", "2"]) == 0
    assert conn.execute("SELECT COUNT(*) FROM rulings WHERE turn_id=2").fetchone()[0] == 0
    assert TI.main(base + ["tag", "99", "no such"]) == 1


def test_rescore_keeps_manual_tags(env, capsys):
    write_jsonl(sess_path(env, "s"), BASE + [user("u2", "just a remark about colour", "2026-10-03T08:00:00Z")])
    TI.ingest(env["conn"], [env["projects"]])
    env["conn"].execute("INSERT INTO rulings VALUES (2,'ruling',99,'manual','Colour','manual')")
    env["conn"].execute("UPDATE rulings SET title='stale' WHERE turn_id=1")
    assert TI.rescore(env["conn"]) == 1
    rows = dict(env["conn"].execute("SELECT turn_id, title FROM rulings").fetchall())
    assert rows[2] == "Colour" and rows[1].startswith("From now on never merge")
    assert TI.main(env["base"] + ["rescore"]) == 0
    assert "rescored: 1" in capsys.readouterr().out


def test_query_and_show_and_merged(env, capsys):
    write_jsonl(sess_path(env, "s"), BASE)
    base = env["base"]
    TI.main(base + ["ingest"])
    capsys.readouterr()
    assert TI.main(base + ["query", "whole suite"]) == 0
    got = capsys.readouterr().out
    assert "#1" in got and "1 hits" in got
    TI.main(base + ["query", "--kinds", "all", "9f3c2d1"])  # a sha is searchable
    assert "1 hits" in capsys.readouterr().out
    TI.main(base + ["query", "nonexistentword"])
    assert "0 hits" in capsys.readouterr().out
    assert TI.main(base + ["query", 'weird "quote" AND (paren']) == 0
    capsys.readouterr()
    TI.main(base + ["merged", "--since", "2026-09-01"])
    got = capsys.readouterr().out
    assert "#1" in got and "9f3c2d1" in got
    TI.main(base + ["merged", "--since", "2026-11-01"])
    assert "0 rows" in capsys.readouterr().out
    assert TI.main(base + ["show", "1"]) == 0
    got = capsys.readouterr().out
    assert "Bash: merge it" in got and "USER: From now on" in got
    assert TI.main(base + ["show", "99"]) == 1


def test_output_is_ascii(env, capsys):
    write_jsonl(sess_path(env, "s"), [user("u1", "caf\u00e9 \u2014 never again, from now on", "2026-10-01T10:00:00Z")])
    base = env["base"]
    TI.main(base + ["ingest"])
    TI.main(base + ["rulings"])
    TI.main(base + ["query", "cafe never"])
    TI.main(base + ["show", "1"])
    assert capsys.readouterr().out.isascii()


def test_stats_command(env, capsys):
    write_jsonl(sess_path(env, "s"), BASE)
    TI.main(env["base"] + ["ingest"])
    capsys.readouterr()
    assert TI.main(env["base"] + ["stats"]) == 0
    got = capsys.readouterr().out
    assert "turns: 1" in got and "merged turns: 1" in got and "chips: 0" in got


# ------------------------------------------------------------------------------------------ ranked query

def test_query_tokens_drop_stop_words_and_single_letters():
    assert TI.query_tokens("What did he say about the Falcon's tail, in S3?") == ["falcon", "tail", "s3"]
    assert TI.query_tokens("what did he say") == []


#: Six unrelated turns: a corpus of two makes every shared word's document frequency total, so idf collapses to 0.
FILLER = [user("f%d" % i, w, "2026-09-%02dT10:00:00Z" % (i + 1)) for i, w in enumerate(
    ["draft the plan tonight", "the build is green", "the harp sample at 96", "rotate the api token later",
     "the river project waits", "landing page draft"])]

RANK_DOCS = FILLER + [
    user("q1", "too much on the shelf at once to rate correctly", "2026-11-04T22:00:00Z"),
    asst("qa1", [text_block("Understood: one item at a time from now on.")], "2026-11-04T22:00:05Z"),
    user("q2", "never merge without the whole suite", "2026-10-01T10:00:00Z"),
    asst("qa2", [text_block("The shelf shows a few items. " + " ".join("word%d" % i for i in range(60)))],
         "2026-10-01T10:00:05Z"),
]
HUMAN_TURN, REPLY_ONLY = 7, 8  # turn ids of q1 and q2 (the filler takes 1-6)


def ingest_docs(env, docs):
    write_jsonl(sess_path(env, "r"), docs)
    TI.main(env["base"] + ["ingest"])
    return env["base"]


def test_query_default_is_ranked_or_and_all_is_the_every_word_and(env, capsys):
    base = ingest_docs(env, RANK_DOCS)
    capsys.readouterr()
    # a paraphrase, none of whose words all appear in one turn: the human's turn first, the reply that mentions it second
    assert TI.main(base + ["query", "how many shelf items does he want to rate"]) == 0
    got = capsys.readouterr().out
    assert got.splitlines()[0].startswith("#%d " % HUMAN_TURN) and "score=" in got and "2 hits" in got
    assert "#%d " % REPLY_ONLY in got
    TI.main(base + ["query", "--all", "shelf rate"])
    assert "1 hits" in capsys.readouterr().out
    TI.main(base + ["query", "--all", "shelf harp"])  # no single turn holds both words
    assert "0 hits" in capsys.readouterr().out
    TI.main(base + ["query", "what did he say"])  # only stop-words: nothing to search for
    assert "0 hits" in capsys.readouterr().out
    TI.main(base + ["query", "shelf", "--since", "2026-11-01"])  # --since narrows the candidates
    got = capsys.readouterr().out
    assert "#%d " % HUMAN_TURN in got and "#%d " % REPLY_ONLY not in got
    # --kinds: a brief is not the human's word; 'all' searches every kind
    write_jsonl(sess_path(env, "b"), [user("b1", "shelf items brief", "2026-11-05T10:00:00Z", origin=None)])
    TI.main(base + ["ingest"])
    capsys.readouterr()
    TI.main(base + ["query", "shelf items", "--since", "2026-11-05"])
    assert "0 hits" in capsys.readouterr().out
    TI.main(base + ["query", "shelf items", "--since", "2026-11-05", "--kinds", "all"])
    assert "1 hits" in capsys.readouterr().out


def test_ranked_query_weights_human_words_over_a_reply(env):
    """Same words, same lengths: the turn where the HUMAN said them outranks the turn where only the reply did."""
    docs = FILLER + [
        user("w1", "shelf items", "2026-11-01T10:00:00Z"),
        asst("wa1", [text_block("alpha beta gamma delta epsilon zeta eta theta iota kappa")], "2026-11-01T10:00:05Z"),
        user("w2", "alpha beta gamma delta epsilon zeta eta theta iota kappa", "2026-11-01T11:00:00Z"),
        asst("wa2", [text_block("shelf items")], "2026-11-01T11:00:05Z"),
    ]
    ingest_docs(env, docs)
    hits = TI.ranked_query(env["conn"], "shelf items", 2)
    assert [h["id"] for h in hits] == [7, 8] and hits[0]["score"] > hits[1]["score"]


def test_ranked_query_uses_document_frequency(env):
    """A word in every turn carries no weight: the turn with the rare word wins over the one repeating the common one."""
    docs = [
        user("d1", "monocle alpha beta gamma delta epsilon zeta shelf", "2026-11-01T10:00:00Z"),
        user("d2", "shelf shelf shelf shelf shelf theta", "2026-11-01T11:00:00Z"),
        user("d3", "shelf eta", "2026-11-01T12:00:00Z"),
        user("d4", "shelf iota", "2026-11-01T13:00:00Z"),
    ]
    ingest_docs(env, docs)
    hits = TI.ranked_query(env["conn"], "monocle shelf", 4)
    assert hits[0]["id"] == 1
    assert env["conn"].execute("SELECT doc FROM turns_vocab WHERE term='shelf'").fetchone()[0] == 4


# ------------------------------------------------------------------------------------------ chips

CHIP_Q = "How should the schema migration and the cache fix be sequenced?"
CHIP_ANSWER_WORDS = "Both, migration first"


def chip_use(uuid: str, tid: str, questions: List[str], ts: str) -> Dict[str, Any]:
    qs = [{"question": q, "header": "h", "multiSelect": False, "options": [{"label": "x", "description": "d"}]}
          for q in questions]
    return asst(uuid, [text_block("Asking you."), {"type": "tool_use", "id": tid, "name": "AskUserQuestion",
                                                   "input": {"questions": qs}}], ts)


def chip_result(uuid: str, tid: str, answers: Dict[str, Any], ts: str, form: str = "dict", **extra: Any) -> Dict[str, Any]:
    """form 'dict': structured toolUseResult (the common case). 'text': no toolUseResult, only the sentence.
    'other': the 'The user answered:' opener."""
    opener = "The user answered: " if form == "other" else "Your questions have been answered: "
    pairs = ", ".join('"%s"="%s"' % (q, a if isinstance(a, str) else ",".join(a)) for q, a in answers.items())
    tail = ". Read the answers carefully." if form == "other" else ". You can now continue with these answers in mind."
    rec: Dict[str, Any] = {"type": "user", "uuid": uuid, "timestamp": ts, "sessionId": "S", "isSidechain": False,
                           "message": {"role": "user", "content": [
                               {"type": "tool_result", "tool_use_id": tid, "content": opener + pairs + tail}]}}
    if form == "dict":
        rec["toolUseResult"] = {"questions": [{"question": q, "options": []} for q in answers], "answers": answers}
    rec.update(extra)
    return rec


CHIP_RECS = [
    user("u1", "Plan the release work for tonight.", "2026-11-07T20:00:00Z"),
    chip_use("a1", "tu1", [CHIP_Q], "2026-11-07T20:10:00Z"),
    chip_result("r1", "tu1", {CHIP_Q: CHIP_ANSWER_WORDS}, "2026-11-07T20:15:00Z"),
    asst("a2", [text_block("Going with both, migration first.")], "2026-11-07T20:15:30Z"),
]


def chip_turns(env) -> List[Any]:
    return env["conn"].execute("SELECT id, ts, user_text, asst_text, key FROM turns WHERE kind=? ORDER BY id",
                               (TI.CHIP_KIND,)).fetchall()


def ingest_store(env) -> Dict[str, int]:
    return TI.ingest(env["conn"], [env["projects"]])


def test_a_chip_is_one_turn_and_a_query_finds_the_choice(env, capsys):
    write_jsonl(sess_path(env, "a"), CHIP_RECS)
    st = ingest_store(env)
    assert st["chips_new"] == 1
    rows = env["conn"].execute("SELECT kind FROM turns ORDER BY id").fetchall()
    assert [r[0] for r in rows] == ["human", "chip"]
    (tid, ts, text, reply, key), = chip_turns(env)
    assert ts == "2026-11-07T20:15:00Z" and key == "chip:r1" and reply == ""
    assert text == "Q: %s\nA: %s" % (CHIP_Q, CHIP_ANSWER_WORDS)
    assert [r[0] for r in env["conn"].execute("SELECT session_id FROM turn_sessions WHERE turn_id=?", (tid,))] == ["a"]
    hits = TI.ranked_query(env["conn"], "Both migration first")
    assert hits[0]["id"] == tid and hits[0]["kind"] == TI.CHIP_KIND
    assert TI.main(env["base"] + ["query", "Both migration first"]) == 0
    first = capsys.readouterr().out.splitlines()[0]
    assert first.startswith("#%d 2026-11-07T20:15 chip sessions=1" % tid)
    assert TI.main(env["base"] + ["show", str(tid)]) == 0
    assert "USER: Q: %s" % CHIP_Q in capsys.readouterr().out


def test_a_chip_does_not_take_over_the_turn_that_asked(env):
    """The reply to the chip, and the time taken to answer, belong to the turn that asked."""
    write_jsonl(sess_path(env, "a"), CHIP_RECS)
    ingest_store(env)
    asked = env["conn"].execute("SELECT asst_text, ts_end FROM turns WHERE kind='human'").fetchone()
    assert "Going with both, migration first." in asked[0] and "Asking you." in asked[0]
    assert asked[1] == "2026-11-07T20:15:30Z"
    assert chip_turns(env)[0][3] == ""
    write_jsonl(sess_path(env, "c"), [user("w1", "Another plan.", "2026-11-08T08:00:00Z"),
                                      chip_use("w2", "tw", ["Go?"], "2026-11-08T08:01:00Z"),
                                      chip_result("w3", "tw", {"Go?": "Yes"}, "2026-11-08T08:09:00Z")])
    ingest_store(env)
    assert env["conn"].execute("SELECT ts_end FROM turns WHERE key='w1'").fetchone()[0] == "2026-11-08T08:09:00Z"


def test_a_rerun_of_the_ingest_adds_no_chip(env):
    write_jsonl(sess_path(env, "a"), CHIP_RECS)
    ingest_store(env)
    before = env["conn"].execute("SELECT COUNT(*) FROM turns").fetchone()[0]
    assert ingest_store(env)["chips_new"] == 0
    # a rewritten transcript replays from byte 0: the chip is seen again, not stored again
    env["conn"].execute("DELETE FROM files")
    env["conn"].execute("DELETE FROM seen")
    st = ingest_store(env)
    assert st["chips_new"] == 0 and st["chips_seen"] == 1
    assert env["conn"].execute("SELECT COUNT(*) FROM turns").fetchone()[0] == before
    assert len(chip_turns(env)) == 1


def test_a_chip_is_scrubbed_in_every_result_form(env):
    key = "sk-" + "A1b2C3d4E5f6G7h8I9j0"
    for n, form in enumerate(("dict", "text", "other")):
        q = "Which token goes in SERVICE_KEY=%s%d for the %s form?" % (key, n, form)
        write_jsonl(sess_path(env, "s%d" % n), [chip_result("r%d" % n, "t", {q: "use " + key + " now"},
                                                            "2026-11-07T20:1%d:00Z" % n, form=form)])
    ingest_store(env)
    rows = chip_turns(env)
    assert len(rows) == 3
    for row in rows:
        assert key not in row[2] and "A1b2C3d4E5f6" not in row[2] and "<hidden>" in row[2]
    assert env["conn"].execute("SELECT COUNT(*) FROM turns_fts WHERE turns_fts MATCH ?",
                               ('"%s"' % key[3:],)).fetchone()[0] == 0
    assert TI.scan_secrets(env["conn"])["turns"] == 0


def test_chip_answer_shapes(env):
    """A multi-select is joined, free text is kept, a dismissal is not a choice, the sentence form parses exactly."""
    dismissed = "[User dismissed - do not proceed, wait for next instruction]"
    write_jsonl(sess_path(env, "a"), [
        chip_result("m1", "t", {"Which lanes?": ["docs", "tests"], "Free?": "my own words, typed", "Closed?": dismissed,
                                "Blank?": "  "}, "2026-11-07T21:00:00Z"),
        chip_result("d1", "t", {"Only closed?": dismissed}, "2026-11-07T21:01:00Z"),
        chip_result("t1", "t", {'Ship "it" now?': "Yes, ship it", "Second?": "No"}, "2026-11-07T21:02:00Z", form="text"),
        chip_result("o1", "t", {"Pick?": "the small model"}, "2026-11-07T21:03:00Z", form="other"),
        chip_result("e1", "t", {"Err?": "x"}, "2026-11-07T21:04:00Z", form="text"),
    ])
    rec_err = chip_result("e2", "t", {"Err2?": "x"}, "2026-11-07T21:05:00Z", form="text")
    rec_err["message"]["content"][0]["is_error"] = True
    with open(sess_path(env, "a"), "a", encoding="utf-8") as fh:
        fh.write(json.dumps(rec_err) + "\n")
    ingest_store(env)
    got = {r[4]: r[2] for r in chip_turns(env)}
    assert got["chip:m1"] == "Q: Which lanes?\nA: docs, tests\nQ: Free?\nA: my own words, typed"
    assert "chip:d1" not in got  # every question dismissed: no turn at all
    assert got["chip:t1"] == 'Q: Ship "it" now?\nA: Yes, ship it\nQ: Second?\nA: No'
    assert got["chip:o1"] == "Q: Pick?\nA: the small model"
    assert got["chip:e1"] == "Q: Err?\nA: x"
    assert "chip:e2" not in got  # an errored tool_result is not an answer


def test_what_is_not_a_chip_is_not_a_chip(env):
    """Other tool results, a typed message that quotes the opener, and an unparseable sentence add no turn."""
    other = result("x1", "Your questions have been answered: nothing parseable here", "2026-11-07T22:00:00Z")
    other.pop("toolUseResult")
    other2 = result("x2", "ok", "2026-11-07T22:01:00Z")  # toolUseResult {"ok": True}: not a chip
    quoting = user("x3", 'Someone wrote: "Your questions have been answered: \\"Q\\"=\\"A\\"" in a file',
                   "2026-11-07T22:02:00Z")
    write_jsonl(sess_path(env, "a"), [user("u0", "start", "2026-11-07T21:59:00Z"), other, other2, quoting])
    ingest_store(env)
    assert chip_turns(env) == []


def test_a_fork_copying_a_chip_adds_its_session_not_a_second_turn(env):
    write_jsonl(sess_path(env, "a"), CHIP_RECS)
    write_jsonl(sess_path(env, "b"), CHIP_RECS)
    ingest_store(env)
    (tid, *_), = chip_turns(env)
    sessions = sorted(r[0] for r in env["conn"].execute("SELECT session_id FROM turn_sessions WHERE turn_id=?", (tid,)))
    assert sessions == ["a", "b"]


def test_a_long_question_does_not_bury_a_short_answer(env):
    """The choice is the human's word and the question is context: the chip answering 'Both, migration first' is
    found by those words even though its question is long and a longer typed turn mentions them in passing."""
    filler = [user("f%d" % n, "unrelated note number %d about the shelf and the build queue" % n,
                   "2026-11-07T1%d:00:00Z" % n) for n in range(6)]
    rival = user("v1", "migration first, then the cache check, the driver update, the lint pass and the shelf",
                 "2026-11-07T19:00:00Z")
    long_q = ("Load test result: with caching OFF the run came out clean and the reviewer says it reads well, "
              "but every run with caching ON came out as an empty page, so the caching question is unanswered. "
              "What next for the server, one job at a time, given the budget that is left?")
    write_jsonl(sess_path(env, "a"), filler + [rival, chip_result("r1", "t", {long_q: CHIP_ANSWER_WORDS},
                                                                  "2026-11-07T20:15:00Z")])
    ingest_store(env)
    hits = TI.ranked_query(env["conn"], "Both migration first")
    assert hits[0]["kind"] == TI.CHIP_KIND and hits[0]["user"].endswith("A: " + CHIP_ANSWER_WORDS)
    assert TI.chip_sides("Q: one\ntwo\nA: three\nfour\nQ: five\nA: six") == ("three\nfour\nsix", "one\ntwo\nfive")


def test_a_chip_is_not_a_heuristic_ruling(env):
    q = "From now on, always and never merge without the suite? I want this as the standing rule."
    write_jsonl(sess_path(env, "a"), [chip_result("r1", "t", {q: "Yes, approved. Go ahead, always."},
                                                  "2026-11-07T20:00:00Z")])
    ingest_store(env)
    assert len(chip_turns(env)) == 1
    assert env["conn"].execute("SELECT COUNT(*) FROM rulings").fetchone()[0] == 0
    assert TI.rule_score(chip_turns(env)[0][2])[1] == "ruling"  # the text WOULD score: only the kind keeps it out


def test_chip_kind_is_one_fact_the_default_query_reads(env, capsys):
    assert TI.CHIP_KIND in TI.RANK_KINDS and TI.RANK_KINDS[:2] == ("human", "queued")
    write_jsonl(sess_path(env, "a"), CHIP_RECS)
    base = env["base"]
    TI.main(base + ["ingest"])
    capsys.readouterr()
    TI.main(base + ["query", "migration first", "--kinds", "human,queued"])
    assert " chip sessions=" not in capsys.readouterr().out
    TI.main(base + ["query", "migration first", "--kinds", "all"])
    assert " chip sessions=" in capsys.readouterr().out
    TI.main(base + ["query", "migration first", "--all"])  # the every-word form searches every kind
    assert " chip sessions=" in capsys.readouterr().out


# ------------------------------------------------------------------------------------------ Stop hook

def hook(env, event: str, **kw: Any) -> int:
    argv = ["--db", env["db"]] + sum((["--%s" % k, str(v)] for k, v in kw.items()), [])
    return H.run(argv, stdin=io.StringIO(event))


def hook_log(env) -> str:
    path = os.path.join(os.path.dirname(env["db"]), H.LOG_NAME)
    if not os.path.isfile(path):
        return ""
    with open(path, encoding="ascii") as fh:
        return fh.read()


def test_stop_hook_ingests_the_event_transcript_and_exits_zero(env):
    write_jsonl(sess_path(env, "a"), BASE)
    env["conn"].close()
    ev = json.dumps({"session_id": "S", "transcript_path": sess_path(env, "a"), "hook_event_name": "Stop"})
    assert hook(env, ev) == 0
    env["conn"] = TI.open_db(env["db"])
    assert env["conn"].execute("SELECT COUNT(*) FROM turns").fetchone()[0] == 1
    assert "ok " in hook_log(env) and "turns_new=1" in hook_log(env)


def test_stop_hook_exits_zero_on_garbage_missing_transcript_and_locked_db(env):
    env["conn"].close()
    assert hook(env, "not json at all") == 0
    assert hook(env, json.dumps({"hook_event_name": "Stop"})) == 0
    assert hook(env, json.dumps({"transcript_path": os.path.join(env["projects"], "gone.jsonl")})) == 0
    assert hook(env, json.dumps({"transcript_path": sess_path(env, "a")})) == 0  # a .jsonl that does not exist
    assert hook_log(env).count("skip: no transcript") == 4
    assert H.run(["--no-such-flag"], stdin=io.StringIO("{}")) == 0
    # another process holds the database: the hook gives up inside its timeout, exit 0, one error line
    write_jsonl(sess_path(env, "a"), BASE)
    holder = sqlite3.connect(env["db"], isolation_level=None)
    holder.execute("BEGIN EXCLUSIVE")
    try:
        t0 = time.time()
        assert hook(env, json.dumps({"transcript_path": sess_path(env, "a")}), timeout=1) == 0
        assert time.time() - t0 < 10
    finally:
        holder.execute("ROLLBACK")
        holder.close()
    assert "error" in hook_log(env) and "locked" in hook_log(env)
    env["conn"] = TI.open_db(env["db"])


def test_stop_hook_honours_the_env_db(env, monkeypatch):
    write_jsonl(sess_path(env, "a"), BASE)
    db = str(env["tmp"] / "envdb" / "index.sqlite")
    monkeypatch.setenv(TI.ENV_DB, db)
    assert H.run([], stdin=io.StringIO(json.dumps({"transcript_path": sess_path(env, "a")}))) == 0
    conn = sqlite3.connect(db)
    assert conn.execute("SELECT COUNT(*) FROM turns").fetchone()[0] == 1
    conn.close()
    assert os.path.isfile(os.path.join(os.path.dirname(db), H.LOG_NAME))


def test_stop_hook_as_a_process_exits_zero_and_prints_nothing(env):
    """The settings entry runs it as a process; stdout must stay empty (a Stop hook's stdout is noise to the user)."""
    write_jsonl(sess_path(env, "a"), BASE)
    env["conn"].close()
    for event in ("{}", json.dumps({"transcript_path": sess_path(env, "a"), "hook_event_name": "Stop"})):
        p = subprocess.run([sys.executable, os.path.join(TOOLS, "thread_index_hook.py"), "--db", env["db"]],
                           input=event, capture_output=True, text=True, timeout=60)
        assert p.returncode == 0 and p.stdout == "" and p.stderr == "", event
    env["conn"] = TI.open_db(env["db"])
    assert env["conn"].execute("SELECT COUNT(*) FROM turns").fetchone()[0] == 1


def test_stop_hook_log_is_bounded(tmp_path, monkeypatch):
    monkeypatch.setattr(H, "LOG_CAP_BYTES", 200)
    for _ in range(20):
        H.log_line(str(tmp_path), "x" * 50)
    path = os.path.join(str(tmp_path), H.LOG_NAME)
    assert os.path.getsize(path) <= 200 + 80 and os.path.isfile(path + ".1")
    H.log_line(str(tmp_path), "y" * 5000)  # one line is bounded too
    with open(path, encoding="ascii") as fh:
        assert max(len(line) for line in fh) < 500


def test_the_stop_hook_indexes_a_chip_and_still_exits_zero(env):
    write_jsonl(sess_path(env, "a"), CHIP_RECS)
    env["conn"].close()
    ev = json.dumps({"session_id": "S", "transcript_path": sess_path(env, "a"), "hook_event_name": "Stop"})
    assert hook(env, ev) == 0
    env["conn"] = TI.open_db(env["db"])
    assert [r[2] for r in chip_turns(env)] == ["Q: %s\nA: %s" % (CHIP_Q, CHIP_ANSWER_WORDS)]
    # a chip result arriving in a LATER hook run (after the question was ingested) is picked up
    with open(sess_path(env, "a"), "a", encoding="utf-8") as fh:
        fh.write(json.dumps(chip_use("a3", "tu2", ["Next?"], "2026-11-07T20:20:00Z")) + "\n")
    assert hook(env, ev) == 0
    assert len(chip_turns(env)) == 1
    with open(sess_path(env, "a"), "a", encoding="utf-8") as fh:
        fh.write(json.dumps(chip_result("r2", "tu2", {"Next?": "the small model"}, "2026-11-07T20:21:00Z",
                                        form="text")) + "\n")
    env["conn"].close()
    assert hook(env, ev) == 0
    env["conn"] = TI.open_db(env["db"])
    assert [r[2] for r in chip_turns(env)][-1] == "Q: Next?\nA: the small model"


# ------------------------------------------------------------------------------------------ scan-secrets / rescrub

def plant_leak(conn: sqlite3.Connection, syn: str) -> None:
    """Store text an older scrub let through, bypassing scrub() (synthetic value)."""
    conn.execute("INSERT INTO turns (key, ts, kind, user_text, asst_text, tools) VALUES (?,?,?,?,?,?)",
                 ("leak", "2026-06-25T03:38:22Z", "human", "wire it", 'add "SERVICE_KEY": "%s" to env' % syn, "Bash: x"))
    conn.execute("INSERT INTO turns (key, ts, kind, user_text, asst_text) VALUES (?,?,?,?,?)",
                 ("clean", "2026-06-26T03:38:22Z", "human", "a clean turn about tools/x.py", "fine"))
    tid = conn.execute("SELECT id FROM turns WHERE key='leak'").fetchone()[0]
    conn.execute("INSERT INTO rulings VALUES (?,?,?,?,?,?)", (tid, "ruling", 3, "heuristic", "X-Service-Key: %s" % syn,
                                                              "must"))
    conn.execute("INSERT INTO sessions VALUES (?,?,?,?,?)", ("S", "token %s" % syn, "", "", "f"))
    conn.commit()


def test_scan_secrets_counts_rows_never_values(env, capsys):
    plant_leak(env["conn"], SYN)
    assert TI.scan_secrets(env["conn"]) == {"turns": 1, "rulings": 1, "sessions": 1}
    assert TI.main(env["base"] + ["scan-secrets"]) == 2
    got = capsys.readouterr().out
    assert SYN not in got and '"turns": 1' in got


def test_rescrub_backs_up_then_cleans_every_table_and_the_fts(env):
    conn = env["conn"]
    plant_leak(conn, SYN)
    db = env["db"]
    assert conn.execute("SELECT COUNT(*) FROM turns_fts WHERE turns_fts MATCH ?", ('"%s"' % SYN,)).fetchone()[0] == 1
    res = TI.rescrub(conn, db)
    assert res["changed"] == {"turns": 1, "rulings": 1, "sessions": 1}
    assert res["residue"] == {"turns": 0, "rulings": 0, "sessions": 0}
    # the value is gone from the rows AND from the search index; the clean row is untouched
    for table, col in (("turns", "asst_text"), ("rulings", "title"), ("sessions", "title")):
        assert all(SYN not in (v or "") for (v,) in conn.execute("SELECT %s FROM %s" % (col, table)))
    assert conn.execute("SELECT COUNT(*) FROM turns_fts WHERE turns_fts MATCH ?", ('"%s"' % SYN,)).fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM turns_fts WHERE turns_fts MATCH '\"hidden\"'").fetchone()[0] == 1
    assert conn.execute("SELECT asst_text FROM turns WHERE key='clean'").fetchone()[0] == "fine"
    # the backup is a consistent sqlite copy beside the db, holding the pre-rescrub text
    assert res["backup"].startswith(db + ".bak-") and os.path.isfile(res["backup"])
    bk = sqlite3.connect(res["backup"])
    assert SYN in bk.execute("SELECT asst_text FROM turns WHERE key='leak'").fetchone()[0]
    bk.close()
    # a second backup in the same second is refused rather than overwritten; a rerun changes nothing
    with pytest.raises(FileExistsError):
        TI.backup_db(db, datetime.datetime.strptime(res["backup"][-15:], "%Y%m%dT%H%M%S"))
    res2 = TI.rescrub(conn, db, backup=lambda d: "nobackup")
    assert res2["changed"] == {"turns": 0, "rulings": 0, "sessions": 0}


def test_rescrub_cli_exit_codes_and_no_value_printed(env, capsys):
    plant_leak(env["conn"], SYN)
    assert TI.main(env["base"] + ["rescrub"]) == 0
    got = capsys.readouterr().out
    assert SYN not in got and '"changed": {"turns": 1' in got and ".bak-" in got
    assert TI.main(env["base"] + ["scan-secrets"]) == 0


def test_rescrub_residue_is_a_readback_not_a_constant(env, monkeypatch):
    """residue reports what the scrub still changes AFTER the rewrite; a scrub that only half-hides shows up there."""
    conn = env["conn"]
    plant_leak(conn, SYN)
    real = TI.scrub
    # a scrub that is not idempotent (it keeps changing a hidden row): every pass finds it again
    monkeypatch.setattr(TI, "scrub", lambda t: real(t) + " leak" if "<hidden>" in real(t) else real(t))
    res = TI.rescrub(conn, env["db"], backup=lambda d: "nobackup")
    assert res["residue"] == {"turns": 1, "rulings": 1, "sessions": 1}


def test_rescrub_takes_the_backup_before_touching_a_row(env):
    """A failing backup leaves every row as it was."""
    conn = env["conn"]
    plant_leak(conn, SYN)

    def boom(_db: str) -> str:
        raise OSError("disk full")

    with pytest.raises(OSError):
        TI.rescrub(conn, env["db"], backup=boom)
    assert SYN in conn.execute("SELECT asst_text FROM turns WHERE key='leak'").fetchone()[0]


# ------------------------------------------------------------------------------------------ state page

def git(repo: str, *args: str) -> None:
    subprocess.run(["git", "-C", repo, "-c", "user.name=t", "-c", "user.email=t@example.invalid",
                    "-c", "commit.gpgsign=false"] + list(args), check=True, capture_output=True)


def make_repo_with_merge(repo: str) -> None:
    os.makedirs(repo, exist_ok=True)
    git(repo, "init", "-q", "-b", "master")
    with open(os.path.join(repo, "a.txt"), "w") as fh:
        fh.write("a")
    git(repo, "add", "a.txt")
    git(repo, "commit", "-q", "-m", "first")
    git(repo, "checkout", "-q", "-b", "feat")
    with open(os.path.join(repo, "b.txt"), "w") as fh:
        fh.write("b")
    git(repo, "add", "b.txt")
    git(repo, "commit", "-q", "-m", "feature")
    git(repo, "checkout", "-q", "master")
    git(repo, "merge", "-q", "--no-ff", "feat", "-m", "Merge feat: 2007 passed, 2 skipped")


def test_state_page_without_repos(env, capsys):
    key = "sk-" + "Z" * 24
    write_jsonl(sess_path(env, "s"), BASE + [
        user("u2", "From now on always keep the archive verified, never moved. %s" % key, "2026-10-02T10:00:00Z")])
    TI.ingest(env["conn"], [env["projects"]])
    page = TI.render_state(env["conn"], [], now=datetime.datetime(2026, 10, 3, 12, 0))
    assert page.startswith("# THREAD INDEX STATE") and page.isascii()
    assert "- turns: 2" in page and "- last ingest: " in page and "never" not in page.split("## Recent")[0]
    rulings = page.split("## Recent rulings")[1].split("## Recent merged")[0]
    assert "From now on never merge" in rulings and "From now on always keep" in rulings and key not in page
    merged = page.split("## Recent merged turns")[1]
    assert "#1 " in merged and "9f3c2d1" in merged
    assert "## Last merges" not in page
    # a week later nothing is recent
    later = TI.render_state(env["conn"], [], now=datetime.datetime(2026, 10, 20, 12, 0))
    assert later.split("## Recent rulings")[1].split("\n- ")[1].startswith("none")
    # the CLI writes STATE.md beside the database by default
    assert TI.main(env["base"] + ["state"]) == 0
    path = os.path.join(os.path.dirname(env["db"]), "STATE.md")
    assert os.path.isfile(path) and path in capsys.readouterr().out.replace("/", os.sep)
    out_path = str(env["tmp"] / "elsewhere" / "S.md")
    assert TI.main(env["base"] + ["state", "--out", out_path]) == 0
    assert os.path.isfile(out_path)


@pytest.mark.skipif(shutil.which("git") is None, reason="git is not on PATH")
def test_state_page_lists_repo_merges_and_gate_lines(env, monkeypatch):
    repo = str(env["tmp"] / "repo1")
    make_repo_with_merge(repo)
    plain = str(env["tmp"] / "notrepo")
    os.makedirs(plain)
    page = TI.render_state(env["conn"], [repo, plain], now=datetime.datetime(2026, 10, 3, 12, 0))
    assert "- repo1 (master):" in page and "2007 passed, 2 skipped" in page
    assert "- notrepo: not a git checkout" in page
    # the env variable supplies the repos when none are passed
    monkeypatch.setenv(TI.ENV_REPOS, repo)
    page = TI.render_state(env["conn"], None, now=datetime.datetime(2026, 10, 3, 12, 0))
    assert "- repo1 (master):" in page
    assert TI.main(env["base"] + ["state", "--repo", repo]) == 0
    with open(os.path.join(os.path.dirname(env["db"]), "STATE.md"), encoding="ascii") as fh:
        assert "2007 passed" in fh.read()


# ------------------------------------------------------------------------------------------ hygiene

def test_sources_are_ascii():
    for name in ("thread_index.py", "thread_index_hook.py"):
        with open(os.path.join(TOOLS, name), "rb") as fh:
            assert fh.read().isascii(), name


def test_scrub_is_idempotent_on_lines_joined_after_scrubbing():
    """Tool lines are scrubbed one by one, then joined; re-scrubbing the joined text must change nothing,
    or scan-secrets reports a freshly built index as dirty."""
    lines = [TI.scrub("curl http://localhost:8080/?TOKEN="), TI.scrub("Bash: run the tests"),
             TI.scrub("X-Api-Token: " + "q" * 20)]
    joined = "\n".join(lines)
    assert TI.scrub(joined) == joined
    assert "Bash: run the tests" in joined


def test_scrub_hides_the_shapes_an_independent_review_found_missing():
    pw = "hunter" + "2secret"
    cases = [
        "curl -u admin:" + pw + " http://localhost",
        "git clone https://bob:" + pw + "@code.example/o/r.git",
        "mysqldump --password " + pw,
        "tool --passwd=" + pw,
        "export DB" + "PASS=" + pw,
        "-----BEGIN RSA PRIVATE KEY-----\nMIIE" + "x" * 40 + "\n-----END RSA PRIVATE KEY-----",
        "key AI" + "za" + "B" * 35,
        "token np" + "m_" + "c" * 36,
        "token gl" + "pat-" + "d" * 20,
        "id AS" + "IA" + "E" * 16,
    ]
    for text in cases:
        out = TI.scrub(text)
        assert "<hidden>" in out, text
        assert pw not in out and "x" * 40 not in out, text
    assert TI.scrub("git push -u origin main") == "git push -u origin main"
    assert TI.scrub("see https://code.example/o/r.git") == "see https://code.example/o/r.git"
