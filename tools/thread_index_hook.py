"""thread_index_hook.py -- a Claude Code Stop hook that keeps the thread index fresh after every turn.

Claude Code runs it after every assistant turn with a JSON object on stdin ({"transcript_path": ..., "session_id": ...,
"hook_event_name": "Stop", ...}). It ingests THAT transcript's new bytes (thread_index.ingest with files=[path], so the
run is O(new bytes), about a second) and exits 0 -- ALWAYS: a hook that fails must never block a turn. Anything that
goes wrong is one ASCII line in hook.log beside the database (bounded) and still exit 0. The database is opened with a
short busy timeout: when a long ingest holds it, the hook gives up quietly and the next run catches up.

Settings entry (~/.claude/settings.json), with your own path to this file:

    {
      "hooks": {
        "Stop": [
          {"hooks": [{"type": "command",
                      "command": "python /path/to/mcp-agent-forge/tools/thread_index_hook.py",
                      "timeout": 20}]}
        ]
      }
    }

    python tools/thread_index_hook.py [--db PATH] [--timeout S] [--budget S]   (stdin: the hook JSON)

The database is --db, else env THREAD_INDEX_DB, else ~/.thread-index/index.sqlite (the same rule as thread_index.py).
"""
from __future__ import annotations

import argparse
import datetime
import json
import os
import sys
import tempfile
import time
from typing import Any, Dict, List, Optional

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

LOG_CAP_BYTES = 256 * 1024
LOG_NAME = "hook.log"


def read_event(stream: Any) -> Dict[str, Any]:
    """The hook JSON, or {} for anything that is not a JSON object."""
    try:
        raw = stream.read()
        obj = json.loads(raw) if raw and raw.strip() else {}
    except (ValueError, OSError):
        return {}
    return obj if isinstance(obj, dict) else {}


def transcript_of(event: Dict[str, Any]) -> Optional[str]:
    """The transcript path named by the event, when it is an existing .jsonl file; else None."""
    path = event.get("transcript_path")
    if not isinstance(path, str) or not path.endswith(".jsonl") or not os.path.isfile(path):
        return None
    return os.path.abspath(path)


def log_line(log_dir: str, msg: str) -> None:
    """Append one ASCII line to <log_dir>/hook.log; rotate the file to hook.log.1 when it grows past LOG_CAP_BYTES."""
    try:
        path = os.path.join(log_dir, LOG_NAME)
        os.makedirs(log_dir, exist_ok=True)
        if os.path.isfile(path) and os.path.getsize(path) > LOG_CAP_BYTES:
            os.replace(path, path + ".1")
        line = "%s %s\n" % (datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"), msg[:400])
        with open(path, "a", encoding="ascii", errors="replace") as fh:
            fh.write(line.encode("ascii", "replace").decode("ascii"))
    except OSError:
        pass


def run(argv: Optional[List[str]] = None, stdin: Any = None) -> int:
    """Always returns 0. The exit code is the contract; the log line is the diagnosis."""
    ap = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    ap.add_argument("--db", default=None, help="index database (default: $THREAD_INDEX_DB or ~/.thread-index/)")
    ap.add_argument("--timeout", type=float, default=5.0, help="sqlite busy timeout, seconds")
    ap.add_argument("--budget", type=float, default=10.0, help="ingest budget, seconds")
    try:
        a = ap.parse_args(argv)
    except SystemExit:
        return 0
    t0 = time.time()
    db = a.db or os.environ.get("THREAD_INDEX_DB") or ""
    log_dir = os.path.dirname(os.path.abspath(db)) if db else tempfile.gettempdir()
    try:
        import thread_index as TI
        db = db or TI.default_db()
        log_dir = os.path.dirname(os.path.abspath(db))
        event = read_event(stdin if stdin is not None else sys.stdin)
        path = transcript_of(event)
        if path is None:
            log_line(log_dir, "skip: no transcript in event (%s)" % ",".join(sorted(str(k) for k in event)[:8]))
            return 0
        conn = TI.open_db(db, timeout=a.timeout)
        try:
            st = TI.ingest(conn, [], a.budget, log=lambda m: log_line(log_dir, "ingest: " + m), files=[path])
        finally:
            conn.close()
        log_line(log_dir, "ok %.1fs turns_new=%d bytes=%d %s" % (time.time() - t0, st.get("turns_new", 0),
                                                                 st.get("bytes", 0), os.path.basename(path)))
    except Exception as exc:  # noqa: BLE001  the contract is exit 0; the reason goes to the log
        log_line(log_dir, "error %.1fs %s: %s" % (time.time() - t0, type(exc).__name__, str(exc)[:200]))
    return 0


if __name__ == "__main__":
    sys.exit(run())
