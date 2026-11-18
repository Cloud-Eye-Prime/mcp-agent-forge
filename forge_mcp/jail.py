"""The work jail: the directories a dispatched agent may be aimed at.

A coding agent runs with real filesystem access. If the working directory is
validated only for non-emptiness, any caller can aim an agent at any path on
the machine. The jail is an ALLOWLIST of roots. It is deliberately coarse: it
does not model intent, only blast radius. A task that needs a path outside
these roots is a task a human should be looking at.

Configure with ``FORGE_WORK_ROOTS`` (``os.pathsep``-separated: ``:`` on Linux
and macOS, ``;`` on Windows). There is NO default: with the variable unset,
every dispatch is refused with a message that says how to set it. A default
that guessed (the home directory, the server's cwd) would quietly hand every
agent a key to the whole machine.
"""
from __future__ import annotations

import os
from typing import List

ENV_VAR = "FORGE_WORK_ROOTS"


def work_roots() -> List[str]:
    """The configured roots, absolute and case-normalised. Empty when unset."""
    raw = os.environ.get(ENV_VAR, "").strip()
    out: List[str] = []
    for root in raw.split(os.pathsep) if raw else []:
        root = root.strip()
        if root:
            out.append(os.path.normcase(os.path.abspath(os.path.expanduser(root))))
    return out


def jail_work_dir(value: str) -> str:
    """Resolve ``value`` and require it to be an existing directory inside a root.

    Returns the absolute path. Raises ValueError naming the roots, so a
    refusal teaches rather than merely blocks. Symlinks are resolved BEFORE
    the check (os.path.realpath): an allowed path that points outside the
    roots is exactly the bypass this exists to stop.
    """
    if not value or value.isspace():
        raise ValueError("working directory cannot be empty")
    roots = work_roots()
    if not roots:
        raise ValueError(
            "no work roots configured: set %s to the directories agents may "
            "work in (separated by %r), e.g. %s=~/projects. Refusing rather "
            "than guessing, because an agent aimed outside them can change "
            "anything on this machine." % (ENV_VAR, os.pathsep, ENV_VAR))
    absolute = os.path.abspath(os.path.expanduser(value))
    resolved = os.path.normcase(os.path.realpath(absolute))
    for root in roots:
        real_root = os.path.normcase(os.path.realpath(root))
        if resolved == real_root or resolved.startswith(real_root.rstrip(os.sep) + os.sep):
            if not os.path.isdir(absolute):
                raise ValueError("working directory not found: %s" % absolute)
            return absolute
    raise ValueError(
        "working directory %r is outside the work jail. Allowed roots: %s. "
        "Widen %s only if you intend it." % (value, ", ".join(roots), ENV_VAR))
