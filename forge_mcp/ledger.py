"""The cost ledger, the stream parser, and the finished-output view.

The ledger is one JSON object per line, appended and never rewritten: an
append-only file survives a crash mid-write with at most one bad line, where a
rewritten JSON array does not. The in-memory job registry dies with the
server; the ledger does not, which is also what makes ``forge_resume`` work
after a restart.

Every job writes exactly ONE row, once its status is terminal (completed,
failed, timeout, cancelled). A row written before the status is decided reads
"running" forever, and a timed-out job that leaves no row makes cost reports
undercount.

Location: ``FORGE_LEDGER_PATH``, else ``<state dir>/ledger.jsonl`` where the
state dir is ``FORGE_STATE_DIR`` or ``~/.mcp-agent-forge``.
"""
from __future__ import annotations

import json
import os
import sys
import time
from typing import Any, Dict, List, Optional, Tuple

#: Ledger keys copied from a job dict as they are.
_COPIED = ("job_id", "session_id", "resumed_from", "working_directory", "label",
           "agent", "profile", "effort", "mode", "status", "stop_reason", "cost_usd",
           "num_turns", "duration_ms", "usage_source", "base_label", "turn",
           "allowed_tools", "max_budget_usd", "append_system_prompt")
USAGE_KEYS = ("input_tokens", "output_tokens", "cache_read_input_tokens",
              "cache_creation_input_tokens")
GROUP_KEYS = ("model", "profile", "effort", "mode", "stop_reason", "label", "agent", "status")

#: Natural limit on the end-of-job log parse: it runs on the server's event
#: loop, so an unbounded log would stall every other call while it parses.
STREAM_LOG_PARSE_MAX = 32 * 1024 * 1024


def state_dir() -> str:
    """Where the forge keeps its ledger and job logs."""
    return os.path.abspath(os.path.expanduser(
        os.environ.get("FORGE_STATE_DIR", "").strip() or os.path.join("~", ".mcp-agent-forge")))


def ledger_path() -> str:
    """The ledger file (read at call time, so tests and operators can point it elsewhere)."""
    return os.path.abspath(os.path.expanduser(
        os.environ.get("FORGE_LEDGER_PATH", "").strip() or os.path.join(state_dir(), "ledger.jsonl")))


def record_spend(job: Dict[str, Any], path: Optional[str] = None) -> bool:
    """Append one finished job's row. Never raises; returns whether it was written.

    A ledger write that could break a dispatch would be a tracker that costs
    more than it measures.
    """
    try:
        usage = job.get("usage") or {}
        row: Dict[str, Any] = {"ts": time.time()}
        for key in _COPIED:
            row[key] = job.get(key)
        row["model"] = job.get("model_reported") or job.get("model_resolved") or job.get("model")
        row["model_requested"] = job.get("model_resolved") or job.get("model")
        row["elapsed_s"] = job.get("elapsed_seconds")
        row["timed_out"] = bool(job.get("timed_out"))
        for key in USAGE_KEYS:
            row[key] = usage.get(key)
        target = path or ledger_path()
        os.makedirs(os.path.dirname(target), exist_ok=True)
        with open(target, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(row) + "\n")
        return True
    except (OSError, TypeError, ValueError) as exc:
        # stderr, never stdout: stdout is the MCP stdio channel.
        print("[forge] ledger write failed: %s" % exc, file=sys.stderr, flush=True)
        return False


def read_ledger(limit: Optional[int] = None, path: Optional[str] = None) -> Tuple[List[Dict[str, Any]], int]:
    """(rows oldest first, malformed lines skipped). A missing ledger is ([], 0).

    A malformed line is skipped and counted, never fatal: a ledger that
    refuses to be read because of one bad line is a ledger nobody uses.
    """
    rows: List[Dict[str, Any]] = []
    skipped = 0
    try:
        with open(path or ledger_path(), "r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                except ValueError:
                    skipped += 1
                    continue
                if isinstance(row, dict):
                    rows.append(row)
                else:
                    skipped += 1
    except OSError:
        return [], 0
    if limit:
        rows = rows[-int(limit):]
    return rows, skipped


def summarise_ledger(rows: List[Dict[str, Any]], group_by: str = "model") -> Dict[str, Dict[str, Any]]:
    """Totals per group plus the refusal rate.

    Tokens, not just dollars: two models at the same per-token price differ in
    cost only by how many tokens they use, so the counts are the finding and
    the dollars the summary. Refusals sit beside cost because a declined run
    still costs wall-clock.
    """
    groups: Dict[str, Dict[str, Any]] = {}
    for row in rows:
        key = str(row.get(group_by) or "(unset)")
        g = groups.setdefault(key, {
            "runs": 0, "cost_usd": 0.0, "input_tokens": 0, "output_tokens": 0,
            "cache_read_input_tokens": 0, "refusals": 0, "errors": 0,
            "timeouts": 0, "duration_ms": 0, "priced_runs": 0})
        g["runs"] += 1
        cost = row.get("cost_usd")
        if isinstance(cost, (int, float)) and not isinstance(cost, bool):
            g["cost_usd"] += float(cost)
            g["priced_runs"] += 1
        for tk in ("input_tokens", "output_tokens", "cache_read_input_tokens"):
            val = row.get(tk)
            if isinstance(val, (int, float)) and not isinstance(val, bool):
                g[tk] += int(val)
        dur = row.get("duration_ms")
        if isinstance(dur, (int, float)) and not isinstance(dur, bool):
            g["duration_ms"] += int(dur)
        if str(row.get("stop_reason") or "").lower() == "refusal":
            g["refusals"] += 1
        if row.get("status") == "failed" or row.get("is_error"):
            g["errors"] += 1
        if row.get("status") == "timeout" or row.get("timed_out"):
            g["timeouts"] += 1
    for g in groups.values():
        g["cost_usd"] = round(g["cost_usd"], 6)
        g["avg_cost_usd"] = round(g["cost_usd"] / g["priced_runs"], 6) if g["priced_runs"] else None
        g["refusal_rate"] = round(g["refusals"] / float(g["runs"]), 3) if g["runs"] else None
    return groups


def parse_stream_json(raw_output: str) -> Dict[str, Any]:
    """Parse Claude Code ``--output-format stream-json`` (one JSON event per line).

    Event types: system (init: session and model), assistant (turns), user
    (tool results), result (cost, turns, stop reason, final text).

    For a stream with no result event (a timeout or a kill), usage is summed
    from the assistant events, keyed per message id (last wins): the CLI
    repeats one message's usage on each of its content blocks, so summing per
    EVENT would count a message several times. Input and cache counts then
    match the result event's; output_tokens is a lower bound.
    """
    text_parts: List[str] = []
    cost_usd = None
    usage: Dict[str, Any] = {}
    duration_ms = None
    num_turns = None
    stop_reason = None
    is_error = False
    tools_used: List[str] = []
    event_count = 0
    final_text: Optional[str] = None
    has_result = False
    model: Optional[str] = None
    msg_usage: Dict[str, Dict[str, Any]] = {}
    msg_texts: Dict[str, List[str]] = {}
    last_text_mid: Optional[str] = None

    for line in raw_output.strip().splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            event = json.loads(line)
            event_count += 1
        except ValueError:
            text_parts.append(line)
            continue
        if not isinstance(event, dict):
            continue
        etype = event.get("type", "")
        if etype == "system" and isinstance(event.get("model"), str) and not model:
            model = event["model"]
        elif etype == "assistant":
            msg = event.get("message") or {}
            if not isinstance(msg, dict):
                continue
            mid = str(msg.get("id") or "event-%d" % event_count)
            if isinstance(msg.get("usage"), dict):
                msg_usage[mid] = msg["usage"]
            if isinstance(msg.get("model"), str) and not model:
                model = msg["model"]
            for block in msg.get("content") or []:
                if not isinstance(block, dict):
                    continue
                if block.get("type") == "text":
                    text = block.get("text", "")
                    text_parts.append(text)
                    if text:
                        msg_texts.setdefault(mid, []).append(text)
                        last_text_mid = mid
                elif block.get("type") == "tool_use":
                    tools_used.append(block.get("name", "unknown"))
        elif etype == "result":
            has_result = True
            cost_usd = event.get("total_cost_usd", event.get("cost_usd"))
            num_turns = event.get("num_turns")
            duration_ms = event.get("duration_ms")
            raw_usage = event.get("usage")
            if isinstance(raw_usage, dict):
                # A missing key reads as absent, never as zero.
                for key in USAGE_KEYS:
                    if key in raw_usage:
                        usage[key] = raw_usage[key]
            stop_reason = event.get("stop_reason") or event.get("subtype") or "unknown"
            is_error = bool(event.get("is_error", False))
            result_text = event.get("result", "")
            if result_text and isinstance(result_text, str):
                # The result text is the canonical final answer; re-joining
                # the assistant blocks would double it.
                final_text = result_text

    assistant_usage: Dict[str, int] = {}
    for one in msg_usage.values():
        for key in USAGE_KEYS:
            val = one.get(key)
            if isinstance(val, int) and not isinstance(val, bool):
                assistant_usage[key] = assistant_usage.get(key, 0) + val

    return {
        "text": (final_text if final_text is not None else "\n".join(text_parts)).strip(),
        "cost_usd": cost_usd,
        "num_turns": num_turns,
        "stop_reason": stop_reason,
        "is_error": is_error,
        "tools_used": tools_used,
        "event_count": event_count,
        "usage": usage,
        "duration_ms": duration_ms,
        "has_result": has_result,
        "assistant_usage": assistant_usage,
        "model": model,
        "result_text": final_text,
        "last_assistant_text": ("\n".join(msg_texts[last_text_mid]).strip()
                                if last_text_mid is not None else None),
    }


def read_stream_log(log_path: Optional[str], max_bytes: int = STREAM_LOG_PARSE_MAX) -> str:
    """A job's streamed work-log (its LAST max_bytes), or "" when there is none.

    The log, not the returned stdout, is the source for a finished job's
    accounting: stdout is cut at the output cap, which can drop most of a long
    stream's events. Above max_bytes only the tail is read; it holds the
    result event and the last message.
    """
    if not log_path:
        return ""
    try:
        size = os.path.getsize(log_path)
        with open(log_path, "rb") as fh:
            if size > max_bytes:
                fh.seek(size - max_bytes)
                data = fh.read().split(b"\n", 1)[-1]  # drop the cut line
            else:
                data = fh.read()
    except OSError:
        return ""
    return data.decode("utf-8", errors="replace")


def finalize_job_ledger(job: Dict[str, Any], raw_stdout: str = "", path: Optional[str] = None) -> bool:
    """Write the ONE terminal ledger row for a job. Never raises; a second call is a no-op.

    For a Claude Code job the full log is parsed: a finished stream takes the
    result event's usage and cost (usage_source "result"); a stream that never
    ended records what its assistant events hold (usage_source
    "assistant_partial", cost None -- the CLI reports cost only at the end).
    A timeout's stop_reason is "timeout".
    """
    if job.get("ledger_written"):
        return False
    try:
        if job.get("agent") == "claude_code":
            stream = read_stream_log(job.get("log_path")) or raw_stdout or ""
            parsed = parse_stream_json(stream) if stream.strip() else {}
            has_result = bool(parsed.get("has_result"))
            if has_result:
                job["usage"] = parsed.get("usage") or {}
                job["usage_source"] = "result"
                job["cost_usd"] = parsed.get("cost_usd")
                job["num_turns"] = parsed.get("num_turns")
                job["duration_ms"] = parsed.get("duration_ms")
            elif parsed.get("assistant_usage"):
                job["usage"] = dict(parsed["assistant_usage"])
                job["usage_source"] = "assistant_partial"
            else:
                job["usage_source"] = None
            if parsed:
                job["result_text"] = parsed.get("result_text")
                job["last_assistant_text"] = parsed.get("last_assistant_text")
                if parsed.get("model"):
                    job["model_reported"] = parsed["model"]
            status = job.get("status")
            if status == "timeout" or job.get("timed_out"):
                job["stop_reason"] = "timeout"
            elif has_result:
                job["stop_reason"] = parsed.get("stop_reason")
            elif status in ("failed", "cancelled"):
                job["stop_reason"] = status
        elif job.get("status") == "timeout" or job.get("timed_out"):
            job["stop_reason"] = "timeout"
        elif job.get("status") in ("failed", "cancelled"):
            job["stop_reason"] = job.get("status")
    except (ValueError, TypeError, AttributeError, KeyError) as exc:
        # The row is still written: a ledger gap is worse than a row without usage.
        print("[forge] ledger finalize parse failed: %s" % exc, file=sys.stderr, flush=True)
    record_spend(job, path)
    job["ledger_written"] = True
    return True


def _cap_tail(text: str, tail_chars: int) -> str:
    """The last ``tail_chars`` characters; never the whole text by accident (s[-0:] is all of s)."""
    return (text or "")[-max(1, int(tail_chars)):]


def finished_output_view(job: Dict[str, Any], tail_chars: int, max_output: int) -> Dict[str, Any]:
    """What forge_status returns for a finished job by default.

    ``output`` is the final answer (the stream's result text; for a stream
    that never ended, the last assistant message; for a plain-text agent, the
    output tail), capped at tail_chars -- not tens of thousands of characters
    of raw stream into the caller's context. ``raw=True`` on forge_status
    returns the full output instead.
    """
    output = job.get("output") or ""
    result_text = job.get("result_text")
    last_text = job.get("last_assistant_text")
    if result_text:
        best, source = result_text, "result"
    elif last_text:
        best, source = last_text, "last_assistant"
    else:
        best, source = output, "output_tail"
    cap = max(1, int(tail_chars))
    view: Dict[str, Any] = {
        "output": _cap_tail(best, cap),
        "output_source": source,
        "output_truncated": len(best) > cap,
        "raw_output_length": len(output),
    }
    if last_text and source == "result" and last_text.strip() != result_text.strip():
        view["last_assistant_text"] = _cap_tail(last_text, cap)
    if view["output_truncated"]:
        view["note"] = ("capped at tail_chars=%d; raise tail_chars, pass raw=True for the "
                        "full output (up to %d chars), or read log_path." % (cap, max_output))
    return view
