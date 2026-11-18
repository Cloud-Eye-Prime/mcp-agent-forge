"""The ledger, the stream parser, the output view, argv building and the subprocess runner."""
from __future__ import annotations

import asyncio
import json
import sys

import pytest

from forge_mcp import ledger as L
from forge_mcp import runner as R


def _result_event(**kw):
    ev = {"type": "result", "subtype": "success", "result": "the answer", "total_cost_usd": 0.5,
          "num_turns": 3, "duration_ms": 900,
          "usage": {"input_tokens": 100, "output_tokens": 40, "cache_read_input_tokens": 7}}
    ev.update(kw)
    return json.dumps(ev)


def _assistant(mid, text, usage):
    return json.dumps({"type": "assistant", "message": {"id": mid, "model": "m-1", "content": [
        {"type": "text", "text": text}], "usage": usage}})


# --------------------------------------------------------------------------- parser


def test_the_parser_keeps_tokens_cost_and_the_reported_model():
    stream = "\n".join([json.dumps({"type": "system", "subtype": "init", "model": "claude-x"}),
                        _assistant("m1", "hi", {"input_tokens": 1}), _result_event()])
    p = L.parse_stream_json(stream)
    assert p["model"] == "claude-x"
    assert p["usage"] == {"input_tokens": 100, "output_tokens": 40, "cache_read_input_tokens": 7}
    assert (p["cost_usd"], p["num_turns"], p["text"]) == (0.5, 3, "the answer")
    assert p["has_result"]


def test_a_missing_usage_key_reads_as_absent_not_zero():
    p = L.parse_stream_json(_result_event(usage={"input_tokens": 5}))
    assert p["usage"] == {"input_tokens": 5}


def test_assistant_usage_is_summed_once_per_message_not_per_event():
    lines = [_assistant("m1", "a", {"input_tokens": 10, "output_tokens": 1}),
             _assistant("m1", "b", {"input_tokens": 10, "output_tokens": 2}),
             _assistant("m2", "c", {"input_tokens": 4, "output_tokens": 1})]
    p = L.parse_stream_json("\n".join(lines))
    assert not p["has_result"]
    assert p["assistant_usage"] == {"input_tokens": 14, "output_tokens": 3}
    assert p["last_assistant_text"] == "c"


# --------------------------------------------------------------------------- ledger


def test_a_row_survives_a_restart_and_bad_lines_are_skipped(tmp_path):
    path = str(tmp_path / "l.jsonl")
    assert L.record_spend({"job_id": "j1", "status": "completed", "cost_usd": 1.0,
                           "usage": {"input_tokens": 3}}, path)
    with open(path, "a", encoding="utf-8") as fh:
        fh.write("{not json\n[1,2]\n")
    rows, skipped = L.read_ledger(path=path)
    assert [r["job_id"] for r in rows] == ["j1"] and skipped == 2
    assert rows[0]["input_tokens"] == 3


def test_a_missing_ledger_is_empty_and_a_bad_path_never_raises(tmp_path):
    assert L.read_ledger(path=str(tmp_path / "none.jsonl")) == ([], 0)
    assert L.record_spend({"job_id": "x"}, str(tmp_path)) is False  # a directory, not a file


def test_the_ledger_path_follows_the_state_dir_and_its_override(monkeypatch, tmp_path):
    monkeypatch.setenv("FORGE_STATE_DIR", str(tmp_path / "s"))
    assert L.ledger_path().endswith("ledger.jsonl") and "s" in L.ledger_path()
    monkeypatch.setenv("FORGE_LEDGER_PATH", str(tmp_path / "custom.jsonl"))
    assert L.ledger_path().endswith("custom.jsonl")


def test_an_ab_can_be_read_from_the_summary():
    rows = [{"model": "a", "cost_usd": 1.0, "output_tokens": 100, "stop_reason": "end_turn"},
            {"model": "a", "cost_usd": 3.0, "output_tokens": 300, "stop_reason": "refusal"},
            {"model": "b", "cost_usd": None, "status": "failed"},
            {"model": None, "status": "timeout", "timed_out": True}]
    g = L.summarise_ledger(rows)
    assert g["a"]["runs"] == 2 and g["a"]["cost_usd"] == 4.0 and g["a"]["avg_cost_usd"] == 2.0
    assert g["a"]["output_tokens"] == 400 and g["a"]["refusal_rate"] == 0.5
    assert g["b"]["priced_runs"] == 0 and g["b"]["avg_cost_usd"] is None and g["b"]["errors"] == 1
    assert g["(unset)"]["timeouts"] == 1


def test_a_timed_out_job_leaves_a_terminal_row_with_partial_usage(tmp_path):
    log = tmp_path / "j.log"
    log.write_text("\n".join([_assistant("m1", "half", {"input_tokens": 9, "output_tokens": 2})]))
    path = str(tmp_path / "l.jsonl")
    job = {"job_id": "j", "agent": "claude_code", "status": "timeout", "timed_out": True,
           "log_path": str(log)}
    assert L.finalize_job_ledger(job, path=path)
    assert not L.finalize_job_ledger(job, path=path)  # writes once
    rows, _ = L.read_ledger(path=path)
    assert len(rows) == 1
    row = rows[0]
    assert (row["status"], row["stop_reason"], row["usage_source"]) == ("timeout", "timeout",
                                                                        "assistant_partial")
    assert row["input_tokens"] == 9 and row["cost_usd"] is None
    assert job["last_assistant_text"] == "half"


def test_the_full_log_wins_over_a_cut_stdout_and_stdout_is_the_fallback(tmp_path):
    path = str(tmp_path / "l.jsonl")
    log = tmp_path / "j.log"
    log.write_text(_result_event(total_cost_usd=2.5))
    job = {"job_id": "a", "agent": "claude_code", "status": "completed", "log_path": str(log)}
    L.finalize_job_ledger(job, raw_stdout=_result_event(total_cost_usd=0.1), path=path)
    job2 = {"job_id": "b", "agent": "claude_code", "status": "completed",
            "log_path": str(tmp_path / "missing.log")}
    L.finalize_job_ledger(job2, raw_stdout=_result_event(total_cost_usd=0.1), path=path)
    rows, _ = L.read_ledger(path=path)
    assert [r["cost_usd"] for r in rows] == [2.5, 0.1]


def test_an_oversized_log_is_read_from_its_tail(tmp_path):
    log = tmp_path / "big.log"
    log.write_text(("x" * 100 + "\n") * 50 + _result_event())
    text = L.read_stream_log(str(log), max_bytes=400)
    assert len(text.encode()) <= 400
    assert L.parse_stream_json(text)["has_result"]


def test_the_finished_view_returns_the_answer_not_the_stream():
    job = {"output": "x" * 5000, "result_text": "short answer", "last_assistant_text": "other"}
    view = L.finished_output_view(job, 2000, 80000)
    assert view["output"] == "short answer" and view["output_source"] == "result"
    assert view["last_assistant_text"] == "other" and view["raw_output_length"] == 5000
    view = L.finished_output_view({"output": "y" * 50}, 10, 80000)
    assert view["output"] == "y" * 10 and view["output_truncated"] and "raw=True" in view["note"]
    assert L._cap_tail("abc", 0) == "c"


# --------------------------------------------------------------------------- argv


def test_one_shot_by_default_and_session_flags_are_exclusive():
    args = R.build_claude_args(["claude"], "p")
    assert "--no-session-persistence" in args and "--session-id" not in args
    args = R.build_claude_args(["claude"], "p", session_id="s")
    assert args[args.index("--session-id") + 1] == "s" and "--no-session-persistence" not in args
    args = R.build_claude_args(["claude"], "p", session_id="s", resume_session_id="r")
    assert args[args.index("--resume") + 1] == "r" and "--session-id" not in args


def test_model_effort_tools_and_budget_reach_the_command_line():
    args = R.build_claude_args(["claude"], "p", model="opus", effort="High",
                               allowed_tools=["Read", "Grep"], max_budget_usd=2.0,
                               append_system_prompt="be brief")
    assert args[args.index("--model") + 1].startswith("claude-opus-")
    assert args[args.index("--effort") + 1] == "high"
    assert args.count("--allowedTools") == 2 and "--dangerously-skip-permissions" not in args
    assert args[args.index("--max-budget-usd") + 1] == "2.0"
    assert args[args.index("--append-system-prompt") + 1] == "be brief"
    assert "--model" not in R.build_claude_args(["claude"], "p")
    with pytest.raises(ValueError):
        R.build_claude_args(["claude"], "p", effort="turbo")


def test_the_bg_wait_ceiling_follows_the_job_timeout():
    assert R.bg_wait_ceiling_ms(300) == 600 * 1000
    assert R.bg_wait_ceiling_ms(3600) == 3480 * 1000
    env = R.agent_env(1800, {"X_TEST": "1"})
    assert env[R.BG_WAIT_ENV] == str(1680 * 1000) and env["X_TEST"] == "1"
    assert "CLAUDECODE" not in env


def test_the_timeout_help_is_built_from_the_bounds():
    text = R.timeout_help()
    assert str(R.MAX_TIMEOUT) in text and str(R.MAX_TIMEOUT_MULTI_TURN) in text


def test_truncation_keeps_the_last_line():
    text = "a" * 200 + "\n" + '{"type":"result"}'
    out = R._truncate_keep_last_line(text, cap=100)
    assert out.endswith('{"type":"result"}') and len(out) <= 100 + 30


# --------------------------------------------------------------------------- the runner


def _py(code):
    return [sys.executable, "-c", code]


def test_run_agent_streams_to_the_log_and_reports_success(tmp_path):
    log = tmp_path / "logs" / "a.log"
    res = asyncio.run(R.run_agent(_py("print('one'); print('two')"), cwd=str(tmp_path), timeout=30,
                                  log_path=str(log)))
    assert res["success"] and res["stdout"].splitlines() == ["one", "two"]
    assert log.read_text().splitlines() == ["one", "two"]


def test_a_timeout_preserves_the_partial_work(tmp_path):
    log = tmp_path / "t.log"
    code = "import time,sys; print('partial', flush=True); time.sleep(30)"
    res = asyncio.run(R.run_agent(_py(code), timeout=2, log_path=str(log)))
    assert res["timed_out"] and not res["success"]
    assert "partial" in res["stdout"] and "partial" in log.read_text()
    assert "TIMEOUT" in res["stderr"]


def test_an_oversized_line_is_dropped_not_fatal(monkeypatch):
    monkeypatch.setattr(R, "STREAM_READER_LIMIT", 1024)
    res = asyncio.run(R.run_agent(_py("print('x' * 5000); print('after')"), timeout=30))
    assert res["success"] and "after" in res["stdout"]
    assert "oversized line dropped" in res["stdout"]


def test_a_missing_command_is_reported():
    res = asyncio.run(R.run_agent(["definitely-not-a-real-binary-xyz"], timeout=5))
    assert not res["success"] and ("not found" in res["stderr"] or "error" in res["stderr"])


def test_detect_cli_skips_missing_and_returns_the_first_that_answers():
    found = asyncio.run(R.detect_cli([["no-such-cli-xyz"], [sys.executable]], "--version"))
    assert found == [sys.executable]
    assert asyncio.run(R.detect_cli([["no-such-cli-xyz"]])) is None


def test_cli_candidates_honour_the_pin(monkeypatch):
    monkeypatch.setenv("FORGE_CLAUDE_BIN", "/opt/bin/claude")
    assert R.claude_candidates() == [["/opt/bin/claude"]]
    monkeypatch.delenv("FORGE_CLAUDE_BIN")
    assert R.claude_candidates()[-1] == ["claude"]


# --------------------------------------------------------------------------- Windows npm shims

def _shim(tmp_path, target_rel, with_node=False):
    """A minimal npm-style .cmd shim naming ``target_rel`` (backslash form), and its target file."""
    shim = tmp_path / "tool.cmd"
    shim.write_text('@ECHO off\r\n"%_prog%"  "%dp0%' + chr(92) + target_rel + '" %*\r\n')
    target = tmp_path.joinpath(*target_rel.split(chr(92)))
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("")
    if with_node:
        (tmp_path / "node.exe").write_text("")
    return str(shim), str(target)


def test_a_shim_naming_an_exe_runs_the_exe_directly(tmp_path):
    shim, target = _shim(tmp_path, chr(92).join(["node_modules", "@scope", "pkg", "bin", "tool.exe"]))
    assert R.unshim(shim) == [target]


def test_a_shim_naming_a_script_runs_it_with_node(tmp_path):
    shim, target = _shim(tmp_path, chr(92).join(["node_modules", "pkg", "bin", "tool"]), with_node=True)
    assert R.unshim(shim) == [str(tmp_path / "node.exe"), target]


def test_a_resolved_shim_never_goes_through_the_shell(tmp_path, monkeypatch):
    monkeypatch.setattr(R, "IS_WINDOWS", True)
    shim, target = _shim(tmp_path, chr(92).join(["node_modules", "pkg", "tool.exe"]))
    argv, shell, refusal = R.resolve_argv([shim, "-p", "line one\nline two & echo pwned"])
    assert argv == [target, "-p", "line one\nline two & echo pwned"]
    assert shell is False and refusal is None


def test_an_unresolvable_shim_refuses_cmd_syntax_and_line_breaks(tmp_path, monkeypatch):
    monkeypatch.setattr(R, "IS_WINDOWS", True)
    shim = tmp_path / "odd.cmd"
    shim.write_text("@echo off\r\nsomething else %*\r\n")
    for bad in ("two\nlines", "a & b", "100%", 'say "hi"', "x | y"):
        _argv, _shell, refusal = R.resolve_argv([str(shim), "-p", bad])
        assert refusal and "cmd" in refusal, bad
    argv, shell, refusal = R.resolve_argv([str(shim), "--version"])
    assert shell is True and refusal is None
    res = asyncio.run(R.run_agent([str(shim), "-p", "a & b"], timeout=5))
    assert not res["success"] and "refusing" in res["stderr"]


def test_non_shims_pass_through_untouched():
    assert R.resolve_argv(["python", "-c", "x"]) == (["python", "-c", "x"], False, None)
