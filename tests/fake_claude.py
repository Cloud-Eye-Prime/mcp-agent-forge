"""A stand-in for the ``claude`` CLI, driven by environment variables. Used by the tests only.

  claude --version            -> prints a version, exit 0
  claude auth status          -> prints FAKE_AUTH_JSON (default: a subscription login)
  claude --print ...          -> reads the task from stdin, appends argv and task to
                                 FAKE_ARGV_FILE (one JSON line), then emits
                                 stream-json: system init, one assistant message, a result.
                                 FAKE_SLEEP=<s> sleeps before the result (to force a timeout);
                                 FAKE_NO_RESULT=1 never emits the result event.
"""
import json
import os
import sys
import time


def main() -> int:
    args = sys.argv[1:]
    if args[:1] == ["--version"]:
        print("9.9.9 (Fake Claude)")
        return 0
    if args[:2] == ["auth", "status"]:
        print(os.environ.get("FAKE_AUTH_JSON") or json.dumps(
            {"loggedIn": True, "authMethod": "claude.ai", "email": "user@example.com"}))
        return 0
    prompt = sys.stdin.read()
    argv_file = os.environ.get("FAKE_ARGV_FILE")
    if argv_file:
        with open(argv_file, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"argv": args, "config_dir": os.environ.get("CLAUDE_CONFIG_DIR"),
                                 "cwd": os.getcwd(), "prompt": prompt}) + "\n")
    model = args[args.index("--model") + 1] if "--model" in args else "fake-default-model"
    events = [
        {"type": "system", "subtype": "init", "model": model, "session_id": "s1"},
        {"type": "assistant", "message": {"id": "m1", "model": model, "content": [
            {"type": "text", "text": "working on it"},
            {"type": "tool_use", "name": "Read", "input": {"file_path": "x.py"}}],
            "usage": {"input_tokens": 10, "output_tokens": 3, "cache_read_input_tokens": 5}}},
    ]
    for ev in events:
        print(json.dumps(ev), flush=True)
    time.sleep(float(os.environ.get("FAKE_SLEEP", "0") or 0))
    if os.environ.get("FAKE_NO_RESULT"):
        return 0
    print(json.dumps({"type": "result", "subtype": "success", "result": "DONE: final answer",
                      "total_cost_usd": 0.0123, "num_turns": 2, "duration_ms": 1500,
                      "usage": {"input_tokens": 10, "output_tokens": 7,
                                "cache_read_input_tokens": 5}}), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
