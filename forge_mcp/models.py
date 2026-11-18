"""Model aliases and the effort dial for Claude Code dispatches.

An alias is only useful if it names the CURRENT model; an alias that quietly
pointed at the previous generation would be worse than none. So the table is
small and every entry can be overridden or extended from the environment:

    FORGE_ALIAS_OPUS=claude-opus-5-5       # override a built-in alias
    FORGE_ALIAS_FAST=claude-haiku-5-5      # add a new one ("fast")

A full model id passes through untouched. No model at all means "let the CLI
choose" unless ``FORGE_DEFAULT_MODEL`` is set.
"""
from __future__ import annotations

import os
from typing import Dict, Optional

#: Built-in aliases -> model ids. Override with FORGE_ALIAS_<NAME>.
BUILTIN_ALIASES: Dict[str, str] = {
    "opus": "claude-opus-5-5",
    "sonnet": "claude-sonnet-5-5",
    "haiku": "claude-haiku-5-5",
    "fable": "claude-fable-5-1",
}

ALIAS_ENV_PREFIX = "FORGE_ALIAS_"
DEFAULT_MODEL_ENV = "FORGE_DEFAULT_MODEL"

#: What ``claude --effort`` accepts. Checked here so a bad level is refused
#: BEFORE a job starts, not by the CLI after it has.
EFFORT_LEVELS = ("low", "medium", "high", "xhigh", "max")

#: OpenCode's default model (provider/model). Override with OPENCODE_DEFAULT_MODEL.
OPENCODE_DEFAULT_MODEL = "openrouter/google/gemini-2.5-flash"


def aliases() -> Dict[str, str]:
    """The built-in table merged with FORGE_ALIAS_<NAME> overrides (names lower-cased)."""
    table = dict(BUILTIN_ALIASES)
    for key, value in os.environ.items():
        if key.upper().startswith(ALIAS_ENV_PREFIX) and value.strip():
            name = key[len(ALIAS_ENV_PREFIX):].strip().lower()
            if name:
                table[name] = value.strip()
    return table


def resolve_claude_model(model: Optional[str]) -> Optional[str]:
    """Alias -> model id; a full id passes through; None/empty -> FORGE_DEFAULT_MODEL or None.

    None means "do not pass --model": the CLI's own default applies.
    """
    name = str(model or "").strip()
    if not name:
        name = os.environ.get(DEFAULT_MODEL_ENV, "").strip()
        if not name:
            return None
    return aliases().get(name.lower(), name)


def resolve_opencode_model(model: Optional[str]) -> str:
    """OpenCode takes provider/model ids; empty -> OPENCODE_DEFAULT_MODEL (env or built-in)."""
    name = str(model or "").strip()
    if not name:
        return os.environ.get("OPENCODE_DEFAULT_MODEL", "").strip() or OPENCODE_DEFAULT_MODEL
    return name


def normalise_effort(effort: Optional[str]) -> Optional[str]:
    """None/empty -> None (CLI default). Otherwise a known level, or ValueError naming the levels."""
    if effort is None or not str(effort).strip():
        return None
    level = str(effort).strip().lower()
    if level not in EFFORT_LEVELS:
        raise ValueError("unknown effort %r -- the CLI accepts %s"
                         % (effort, ", ".join(EFFORT_LEVELS)))
    return level
