"""The repo must stay free of personal and machine-specific data.

A rule kept in a sentence recurs; a rule kept in a test stops. This walks every
file git tracks (plus untracked, non-ignored files) and fails on:

  * private words (names, handles, hosts, device labels, private projects),
    held here ONLY as truncated SHA-256 digests -- writing the list down would
    publish it. Every alphanumeric run of every file is lower-cased and a
    window of each listed length slides over it;
  * home-directory paths, the Windows per-user app-data folder, key prefixes,
    tailnet-range addresses, UUIDs and 32+ character hex runs (plain patterns);
  * the public author name anywhere but its allowed places (see PLAN_V3.md).

To add a word: append hashlib.sha256(word.lower().encode()).hexdigest()[:16]
to PRIVATE_DIGESTS and its length to the lengths it implies.
"""
from __future__ import annotations

import hashlib
import os
import re
import subprocess

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

PRIVATE_DIGESTS = frozenset({
    "0d05845a31cfa013", "24d68d2ed7fd903b", "2c0c5951da8a7572", "34d1dbd204d2c103",
    "3ae755cc6122a54c", "40a8db52d8f58ab1", "7939438fd1154342", "8b1d3295e938e9d8",
    "9a027ae008acbd18", "a1c8cbf0fac78698", "a5b7c6ca92d4ea18", "a9c43be948c5cabd",
    "bb6679bd15b7f000", "c7f29979a81800a4", "d351626512a10d80",
})
PRIVATE_LENGTHS = (3, 5, 6, 7, 8, 9, 12)

BS = chr(92)
GENERIC = [
    ("home path", re.compile(r"(?i)\b[a-z]:(?:%s{1,2}|/)users(?:%s{1,2}|/)" % (BS * 2, BS * 2))),
    ("home path", re.compile(r"(?<![\w.])/(?:Users|home)/(?!you\b|user\b|me\b)[A-Za-z][\w.\-]*/")),
    ("app-data folder", re.compile("(?i)" + "app" + "data")),
    ("key prefix", re.compile(r"\bsk-(?:ant|or)\b")),
    ("tailnet address", re.compile(r"\b100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.\d{1,3}\.\d{1,3}\b")),
    ("tailnet name", re.compile(r"(?i)\.ts\.net\b")),
    ("uuid", re.compile(r"(?i)\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b")),
    ("32+ hex run", re.compile(r"(?<![0-9A-Za-z])[0-9a-fA-F]{32,}(?![0-9A-Za-z])")),
]
AUTHOR = "cloud" + "-eye"
#: file -> a substring that must be on any line naming the author (LICENSE, README credit/URL, metadata).
AUTHOR_OK = {"LICENSE": "Copyright", "README.md": "github.com/", "pyproject.toml": ""}
SELF = "tests/test_scrub.py"
_RUN = re.compile(r"[a-z0-9]+")


def _digest(word: str) -> str:
    return hashlib.sha256(word.encode("utf-8")).hexdigest()[:16]


def private_word_in(line: str) -> bool:
    """True when any window of a listed length, inside an alphanumeric run, hashes to a listed digest."""
    for run in _RUN.findall(line.lower()):
        for n in PRIVATE_LENGTHS:
            for i in range(0, len(run) - n + 1):
                if _digest(run[i:i + n]) in PRIVATE_DIGESTS:
                    return True
    return False


def _files():
    try:
        out = subprocess.run(["git", "ls-files", "--cached", "--others", "--exclude-standard"],
                             cwd=ROOT, capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.SubprocessError):
        pytest.skip("git not available")
    if out.returncode != 0:
        pytest.skip("not a git checkout")
    return [f for f in out.stdout.splitlines() if f]


def _hits(rel: str):
    try:
        with open(os.path.join(ROOT, rel), encoding="utf-8", errors="replace") as fh:
            lines = fh.read().splitlines()
    except OSError:
        return []
    found = []
    for n, line in enumerate(lines, 1):
        if private_word_in(line):
            found.append("%s:%d: a private word" % (rel, n))
        if rel != SELF:
            for name, pat in GENERIC:
                if pat.search(line):
                    found.append("%s:%d: %s" % (rel, n, name))
        if AUTHOR in line.lower():
            need = AUTHOR_OK.get(rel)
            if need is None or need not in line:
                found.append("%s:%d: author name outside its allowed places" % (rel, n))
    return found


def test_no_personal_or_machine_data_in_the_repo():
    hits = [h for rel in _files() for h in _hits(rel)]
    assert not hits, "scrub failures:\n" + "\n".join(hits)


def test_the_digest_list_is_well_formed():
    assert all(re.fullmatch(r"[0-9a-f]{16}", d) for d in PRIVATE_DIGESTS)
    assert not private_word_in("an ordinary sentence about agents, jobs and ledgers")


def test_the_generic_patterns_catch_what_they_should():
    def hit(text):
        return [name for name, pat in GENERIC if pat.search(text)]
    assert "home path" in hit("C:" + BS + "Users" + BS + "someone" + BS + "x")
    assert "home path" in hit("C:" + BS * 2 + "Users" + BS * 2 + "someone")
    assert "home path" in hit("see /home/someone/projects")
    assert hit("see /home/you/projects") == []
    assert "uuid" in hit("id " + "-".join(["a" * 8, "b" * 4, "c" * 4, "d" * 4, "e" * 12]))
    assert "32+ hex run" in hit("x " + "ab" * 16 + " y")
    assert "tailnet address" in hit("host 100.%d.1.2" % 74)
    assert hit("version 100.0.1.2") == []
