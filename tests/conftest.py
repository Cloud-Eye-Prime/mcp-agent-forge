"""Shared fixtures: every test gets its own state dir, ledger, work root and a clean env."""
from __future__ import annotations

import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

FAKE_CLAUDE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fake_claude.py")

_CLEARED = ("FORGE_WORK_ROOTS", "FORGE_DEFAULT_PROFILE", "FORGE_DEFAULT_MODEL", "FORGE_CLAUDE_BIN",
            "FORGE_LEDGER_PATH", "ANTHROPIC_API_KEY", "CLAUDECODE",
            "CLAUDE_CODE_PRINT_BG_WAIT_CEILING_MS", "FORGE_COPILOT_BIN", "FORGE_OPENCODE_BIN")


@pytest.fixture(autouse=True)
def forge_env(tmp_path, monkeypatch):
    """Isolate every test from the real machine: no real ledger, profiles or roots."""
    for key in list(os.environ):
        if key.upper().startswith(("FORGE_PROFILE_", "FORGE_EMAIL_", "FORGE_ALIAS_")) or key in _CLEARED:
            monkeypatch.delenv(key, raising=False)
    state = tmp_path / "state"
    work = tmp_path / "work"
    (work / "proj").mkdir(parents=True)
    monkeypatch.setenv("FORGE_STATE_DIR", str(state))
    monkeypatch.setenv("FORGE_WORK_ROOTS", str(work))
    from forge_mcp import jobs
    jobs.JOBS.clear()
    yield {"tmp": tmp_path, "state": state, "work": work, "proj": work / "proj"}
    jobs.JOBS.clear()


@pytest.fixture()
def healthy(monkeypatch):
    """Admission always passes (the real probe reads this machine)."""
    from forge_mcp import admission
    gate = {"ok": True, "overridden": False, "measured": True, "unmeasured": [], "cpu_note": "",
            "reason": "", "readings": {}, "thresholds": {}}
    monkeypatch.setattr(admission, "admit", lambda override=False: dict(gate))
    return gate


@pytest.fixture()
def fake_claude(monkeypatch, tmp_path):
    """Route claude_code dispatches to tests/fake_claude.py; returns the argv log path."""
    from forge_mcp import runner
    argv_file = tmp_path / "argv.jsonl"
    monkeypatch.setenv("FAKE_ARGV_FILE", str(argv_file))

    async def detect(candidates, probe_flag="--version"):
        return [sys.executable, FAKE_CLAUDE]

    monkeypatch.setattr(runner, "detect_cli", detect)
    return argv_file
