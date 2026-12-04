"""Named Claude Code profiles: one config home (CLAUDE_CONFIG_DIR) each.

If you hold more than one Claude subscription (a personal and a work seat,
say), the pools are NOT interchangeable: each has its own login, sessions and
rate-limit window. Which one pays for a job should be a choice, not whatever
``~/.claude`` happens to be logged into.

Configuration (environment of the MCP server):

    FORGE_PROFILE_<NAME>=<config dir>    a profile; e.g. FORGE_PROFILE_WORK=~/.claude-work
    FORGE_EMAIL_<NAME>=<address>         optional: the login that profile must hold
    FORGE_DEFAULT_PROFILE=<name>         the profile used when a dispatch names none

The profile ``default`` always exists and means the CLI's own default home,
unless FORGE_PROFILE_DEFAULT points it somewhere else.

Three rules, each learned from a failure that looked healthy:

1. An unknown name is REFUSED, never defaulted. A typo that fell back to the
   default would spend the wrong subscription and look fine in the record.
2. A profile must be a SUBSCRIPTION login. ``claude auth status`` reporting an
   API key means per-token billing; the job is refused rather than quietly
   charging the wrong thing. There is no API-key mode in this forge.
3. A home can be logged in, healthy, and hold the WRONG account (a browser that
   auto-approves an already signed-in session does this). Pin the address
   with FORGE_EMAIL_<NAME> and a mismatch is refused.

The one soft edge: when ``claude auth status`` cannot be run or does not
answer JSON, the profile is allowed and the detail says "not verified". A
guard that refused every job whenever the check was slow would be switched
off, and then nothing is checked at all. The hard refusals are for answers
actually received.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from typing import Callable, Dict, List, Optional, Tuple

PROFILE_ENV_PREFIX = "FORGE_PROFILE_"
EMAIL_ENV_PREFIX = "FORGE_EMAIL_"
DEFAULT_PROFILE_ENV = "FORGE_DEFAULT_PROFILE"
BUILTIN_DEFAULT = "default"

#: The only auth method that spends a subscription. Anything else (an API
#: key) bills per token.
SUBSCRIPTION_AUTH_METHOD = "claude.ai"

_NAME = re.compile(r"^[a-z0-9][a-z0-9_\-]*$")

Runner = Callable[[List[str], Dict[str, str], int], Tuple[int, str]]


def _norm(name: Optional[str]) -> str:
    """Lower-case and strip; '' and '   ' mean the same thing (no name given)."""
    return str(name or "").strip().lower()


def profiles() -> Dict[str, Optional[str]]:
    """Every configured profile -> its config dir (None = the CLI's default home)."""
    table: Dict[str, Optional[str]] = {BUILTIN_DEFAULT: None}
    for key, value in os.environ.items():
        if not key.upper().startswith(PROFILE_ENV_PREFIX):
            continue
        name = _norm(key[len(PROFILE_ENV_PREFIX):])
        if not _NAME.match(name):
            continue
        value = value.strip()
        table[name] = os.path.abspath(os.path.expanduser(value)) if value else None
    return table


def default_profile() -> str:
    """The profile a dispatch uses when it names none."""
    return _norm(os.environ.get(DEFAULT_PROFILE_ENV)) or BUILTIN_DEFAULT


def pinned_email(name: str) -> str:
    """The address FORGE_EMAIL_<NAME> pins for this profile, or ''."""
    return os.environ.get(EMAIL_ENV_PREFIX + name.upper(), "").strip()


def login_hint(config_dir: Optional[str], email: str = "") -> str:
    """The shell line that logs a profile in, for the platform this runs on."""
    login = "claude auth login" + (" --email %s" % email if email else "")
    if not config_dir:
        return login
    if sys.platform == "win32":
        return '$env:CLAUDE_CONFIG_DIR="%s"; %s' % (config_dir, login)
    return 'CLAUDE_CONFIG_DIR="%s" %s' % (config_dir, login)


def resolve_profile(name: Optional[str]) -> Tuple[str, Optional[str], Optional[str]]:
    """(profile name, config dir or None, error or None).

    A None config dir is SUCCESS (the CLI's default home); tell success from
    failure by the error, never by the truthiness of the path.
    """
    wanted = _norm(name) or default_profile()
    table = profiles()
    if wanted not in table:
        return wanted, None, (
            "unknown profile %r -- this forge knows %s. Refusing rather than "
            "guessing: an unrecognised name must never fall back to the "
            "default, because that spends the wrong subscription silently. "
            "Add one with %s%s=<config dir>."
            % (name, ", ".join(sorted(table)), PROFILE_ENV_PREFIX,
               wanted.upper() or "NAME"))
    config_dir = table[wanted]
    if config_dir and not os.path.isdir(config_dir):
        return wanted, None, (
            "profile %r has no config home at %s yet. Create it by logging in "
            "once for that profile:\n    %s"
            % (wanted, config_dir, login_hint(config_dir, pinned_email(wanted))))
    return wanted, config_dir, None


def _default_runner(cmd: List[str], env: Dict[str, str], timeout: int) -> Tuple[int, str]:
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=env,
                          stdin=subprocess.DEVNULL)
    return proc.returncode, proc.stdout or ""


def find_claude() -> Optional[List[str]]:
    """A runnable ``claude`` for the status check (on Windows the npm shim is claude.cmd)."""
    found = shutil.which("claude") or shutil.which("claude.cmd")
    return [found] if found else None


def verify_profile(name: Optional[str], cli_base: Optional[List[str]] = None,
                   timeout: int = 45, runner: Optional[Runner] = None) -> Tuple[bool, str]:
    """Is this profile logged in, on a subscription, as the pinned account?

    Returns (ok, detail). Never raises. See the module docstring for the one
    deliberate soft edge.
    """
    profile, config_dir, err = resolve_profile(name)
    if err:
        return False, err
    env = os.environ.copy()
    if config_dir:
        env["CLAUDE_CONFIG_DIR"] = config_dir
    cmd = list(cli_base or []) or (find_claude() or [])
    if not cmd:
        return True, "claude CLI not found on PATH; profile not verified"
    run = runner or _default_runner
    try:
        _code, raw = run(cmd + ["auth", "status"], env, timeout)
    except (OSError, subprocess.SubprocessError) as exc:
        return True, "could not run 'claude auth status' (%s); not verified" % exc
    try:
        status = json.loads((raw or "").strip())
    except ValueError:
        return True, "'claude auth status' did not return JSON; not verified"
    if not isinstance(status, dict):
        return True, "'claude auth status' returned no object; not verified"

    expected = pinned_email(profile)
    if not status.get("loggedIn"):
        return False, ("profile %r is NOT LOGGED IN. Log it in:\n    %s"
                       % (profile, login_hint(config_dir, expected)))
    method = str(status.get("authMethod") or "")
    if method != SUBSCRIPTION_AUTH_METHOD:
        return False, (
            "profile %r is authenticated by %r, NOT a subscription login. That "
            "bills per token, not the subscription this profile exists to "
            "spend -- refusing rather than quietly charging the wrong thing. "
            "Unset ANTHROPIC_API_KEY for the server and log in:\n    %s"
            % (profile, method or "(unknown)", login_hint(config_dir, expected)))
    actual = str(status.get("email") or "")
    if expected and actual and actual.lower() != expected.lower():
        return False, (
            "profile %r holds the WRONG LOGIN: expected %s, found %s. Log it "
            "out and back in as the right account:\n    %s"
            % (profile, expected, actual, login_hint(config_dir, expected)))
    if not expected:
        return True, ("%s is on a subscription login as %s; which account it "
                      "must hold is not pinned (set %s%s to pin it)"
                      % (profile, actual or "(no email reported)",
                         EMAIL_ENV_PREFIX, profile.upper()))
    return True, "verified %s as %s (%s)" % (profile, actual or "(no email reported)", method)


def describe() -> List[Dict[str, object]]:
    """The roster for forge_profiles: name, home, whether the home exists, pin, default."""
    out: List[Dict[str, object]] = []
    dflt = default_profile()
    for name, config_dir in sorted(profiles().items()):
        out.append({
            "name": name,
            "config_dir": config_dir or "(CLI default home)",
            "home_exists": True if config_dir is None else os.path.isdir(config_dir),
            "email_pinned": bool(pinned_email(name)),
            "default": name == dflt,
        })
    return out
