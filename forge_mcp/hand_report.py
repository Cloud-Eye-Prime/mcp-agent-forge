"""Read a hand's work from its BRANCH, not from what it says about itself.

A "hand" is any agent you delegated to: a dispatched forge job, a cloud
coding session, a teammate's bot. Its own summary of its work is a claim. A
status flag ("idle, waiting for input") gets glossed into a judgement
("completed its work") on the way up a chain of agents; at depth one that is
a wrong sentence, at depth two it arrives as fact.

The fix is not a better-worded instruction. This makes reading the branch
the EASIEST thing to do.

WHAT IT RETURNS is evidence, never opinion: does the branch exist, how many
commits ahead, the diffstat, and whether a test summary ("N passed")
actually appears in the commit messages. "commits_ahead: 0" and
"test_evidence: none" cannot be glossed into "it went well".

WHAT IT DOES NOT DO: it proves work EXISTS, not that the work is RIGHT. +412
lines and "147 passed" is a real artefact; whether the change is correct
still needs a reviewer.

THE REFUSAL THAT MATTERS: when it cannot look -- no gh, not authenticated,
network down -- it says so and FAILS. "Could not look" must never be
reported as "nothing there", because those two produce opposite decisions
and only one of them is safe.

Usage:
  python -m forge_mcp.hand_report feature/my-branch
  python -m forge_mcp.hand_report my-branch --repo <owner>/<repo>
  python -m forge_mcp.hand_report my-branch --base main --json

Exit codes: 0 the branch exists and was read; 1 the branch does not exist;
2 the report could not be produced (this is NOT "no work").

Requires the GitHub CLI (gh), authenticated.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from typing import Dict, List, Optional, Tuple

#: A pytest-style summary in a commit message. A non-empty "N passed" line is
#: evidence that tests ran; an exit code is not. Ask a hand to quote it back.
_PASSED = re.compile(r"\b(\d+)\s+passed\b", re.I)
_FAILED = re.compile(r"\b(\d+)\s+(?:failed|error)", re.I)


#: What may be interpolated into a gh api path: owner/name, and a branch name
#: without "..", spaces, query or fragment characters.
_SLUG = re.compile(r"^[\w.-]+/[\w.-]+$")
_BRANCH = re.compile(r"^[\w][\w./-]*$")
_USERINFO = re.compile(r"(://)[^/@\s]+@")


def _redact(url: str) -> str:
    """A remote URL without any user:password@ part."""
    return _USERINFO.sub(lambda m: m.group(1) + "<hidden>@", url)


class CannotLook(RuntimeError):
    """The report could not be produced. Distinct from "the branch has
    nothing in it" -- conflating those is the whole defect."""


def git_command(args: List[str]) -> List[str]:
    """A read-only git invocation that cannot leave a daemon behind.

    A repo with core.fsmonitor=true makes git start a monitor daemon that
    inherits the captured pipes. subprocess.run's timeout then kills git but
    communicate() waits for an EOF the daemon never sends, and the caller
    hangs far past its timeout. Forcing the setting off, closing stdin and
    skipping optional locks means a status check never starts or waits on one.
    """
    return ["git", "-c", "core.fsmonitor=false"] + list(args)


def git_env() -> dict:
    return {**os.environ, "GIT_OPTIONAL_LOCKS": "0"}


def _gh(args: List[str], timeout: int = 90) -> Tuple[int, str, str]:
    try:
        proc = subprocess.run(["gh"] + args, capture_output=True, text=True,
                              timeout=timeout, stdin=subprocess.DEVNULL)
    except FileNotFoundError:
        raise CannotLook("the GitHub CLI (gh) is not installed or not on PATH")
    except (OSError, subprocess.SubprocessError) as exc:
        raise CannotLook("could not run gh: %s" % exc)
    return proc.returncode, proc.stdout or "", proc.stderr or ""


def resolve_repo(explicit: Optional[str] = None,
                 cwd: Optional[str] = None) -> str:
    """owner/name for the report. Explicit wins; otherwise the cwd's
    origin remote. Refuses rather than guessing a default -- reporting on
    the wrong repository is worse than reporting nothing."""
    if explicit:
        slug = explicit.strip()
        if not _SLUG.match(slug):
            raise CannotLook("repo must be owner/name, got %r" % slug)
        return slug
    try:
        proc = subprocess.run(git_command(["remote", "get-url", "origin"]),
                              capture_output=True, text=True, timeout=60,
                              cwd=cwd or os.getcwd(), stdin=subprocess.DEVNULL,
                              env=git_env())
    except (OSError, subprocess.SubprocessError) as exc:
        raise CannotLook("could not read the git remote: %s" % exc)
    if proc.returncode != 0:
        raise CannotLook(
            "no 'origin' remote here and no --repo given; name the "
            "repository explicitly rather than letting this guess one")
    url = (proc.stdout or "").strip()
    m = re.search(r"github\.com[:/]+([^/]+/[^/]+?)(?:\.git)?/?$", url)
    if not m:
        raise CannotLook("origin is not a github remote: %s" % _redact(url))
    return m.group(1)


def test_evidence(messages: List[str]) -> Dict[str, object]:
    """Does a test summary actually appear in the commits?

    Counts commits carrying a summary rather than returning a bare bool:
    "2 of 5 commits carry one" is a different fact from "yes", and the
    difference is what tells you whether the hand kept gating as it went.
    """
    with_pass, with_fail, quotes = 0, 0, []
    for msg in messages:
        text = msg or ""
        m = _PASSED.search(text)
        if m:
            with_pass += 1
            if len(quotes) < 5:
                quotes.append(m.group(0))
        if _FAILED.search(text):
            with_fail += 1
    return {
        "commits_with_pass_summary": with_pass,
        "commits_mentioning_failures": with_fail,
        "quotes": quotes,
        "any": with_pass > 0,
    }


def branch_report(branch: str, repo: Optional[str] = None,
                  base: Optional[str] = None,
                  cwd: Optional[str] = None) -> Dict[str, object]:
    """Everything checkable about one hand's branch. Raises CannotLook
    when it could not look -- never returns an empty report to mean that."""
    slug = resolve_repo(repo, cwd=cwd)
    name = (branch or "").strip()
    if not name:
        raise CannotLook("no branch given")
    if not _BRANCH.match(name) or ".." in name:
        raise CannotLook("not a plain branch name: %r" % name)

    # DOES THE REPOSITORY EXIST? GitHub answers 404 for "no such repo" AND
    # for "no such branch", and collapsing them is the exact confusion this
    # tool exists to prevent: a typo'd repo would report "nothing was
    # pushed", which reads as a finding about the hand rather than about
    # the question.
    code, out, err = _gh(["api", "repos/%s" % slug, "--jq", ".full_name"])
    if code != 0:
        blob = (err + out).lower()
        if "not found" in blob or "404" in blob:
            raise CannotLook(
                "no repository %r (or no access to it) -- this says nothing "
                "about whether the hand did any work" % slug)
        if "authentication" in blob or "gh auth login" in blob:
            raise CannotLook("gh is not authenticated")
        raise CannotLook("gh could not read the repository: %s"
                         % (err.strip() or out.strip())[:200])

    code, out, err = _gh(["api", "repos/%s/branches/%s" % (slug, name)])
    if code != 0:
        blob = (err + out).lower()
        if "not found" in blob or "404" in blob:
            return {
                "repo": slug, "branch": name, "exists": False,
                "verdict": ("the branch does not exist -- nothing was "
                            "pushed under this name"),
            }
        if "authentication" in blob or "gh auth login" in blob:
            raise CannotLook("gh is not authenticated (%s)"
                             % err.strip().splitlines()[:1])
        raise CannotLook("gh could not read the branch: %s"
                         % (err.strip() or out.strip())[:200])
    try:
        head = json.loads(out)
    except ValueError:
        raise CannotLook("gh returned a branch payload that is not JSON")

    commit = (head.get("commit") or {}).get("commit") or {}
    report: Dict[str, object] = {
        "repo": slug,
        "branch": name,
        "exists": True,
        "head_sha": ((head.get("commit") or {}).get("sha") or "")[:12],
        "last_commit_at": ((commit.get("committer") or {}).get("date")),
        "last_commit_subject": (commit.get("message") or "").splitlines()[:1],
    }

    default = base
    if not default:
        code, out, err = _gh(["api", "repos/%s" % slug,
                              "--jq", ".default_branch"])
        default = (out or "").strip() or "main"
    report["base"] = default

    code, out, err = _gh(["api",
                          "repos/%s/compare/%s...%s" % (slug, default, name)])
    if code != 0:
        report["compare_error"] = (err.strip() or out.strip())[:200]
        report["verdict"] = ("the branch exists but could not be compared "
                             "to %s -- treat the rest as unknown" % default)
        return report
    try:
        cmp_data = json.loads(out)
    except ValueError:
        raise CannotLook("gh returned a compare payload that is not JSON")

    commits = cmp_data.get("commits") or []
    messages = [((c.get("commit") or {}).get("message") or "")
                for c in commits]
    files = cmp_data.get("files") or []
    report["commits_ahead"] = cmp_data.get("ahead_by", len(commits))
    report["commits_behind"] = cmp_data.get("behind_by")
    report["files_changed"] = len(files)
    report["additions"] = sum(int(f.get("additions") or 0) for f in files)
    report["deletions"] = sum(int(f.get("deletions") or 0) for f in files)
    report["commit_subjects"] = [m.splitlines()[0] if m else "" for m in messages]
    report["test_evidence"] = test_evidence(messages)

    ahead = report["commits_ahead"] or 0
    if ahead == 0:
        report["verdict"] = ("the branch exists but is NOT AHEAD of %s -- "
                             "no work was committed to it" % default)
    elif not report["test_evidence"]["any"]:
        report["verdict"] = ("%d commit(s), %d file(s), +%d/-%d -- but NO "
                             "test summary appears in any commit message"
                             % (ahead, report["files_changed"],
                                report["additions"], report["deletions"]))
    else:
        report["verdict"] = ("%d commit(s), %d file(s), +%d/-%d, test "
                             "summary in %d of them"
                             % (ahead, report["files_changed"],
                                report["additions"], report["deletions"],
                                report["test_evidence"]
                                ["commits_with_pass_summary"]))
    return report


def render(report: Dict[str, object]) -> str:
    lines = ["%s  %s" % (report.get("repo"), report.get("branch"))]
    if not report.get("exists"):
        lines.append("  exists         : NO")
        lines.append("  verdict        : %s" % report.get("verdict"))
        return "\n".join(lines)
    lines.append("  exists         : yes  (head %s)" % report.get("head_sha"))
    lines.append("  last commit    : %s" % (report.get("last_commit_at") or "?"))
    if "commits_ahead" in report:
        lines.append("  commits ahead  : %s  (behind %s)"
                     % (report.get("commits_ahead"),
                        report.get("commits_behind")))
        lines.append("  diffstat       : %s file(s), +%s / -%s"
                     % (report.get("files_changed"), report.get("additions"),
                        report.get("deletions")))
        ev = report.get("test_evidence") or {}
        lines.append("  test evidence  : %s%s"
                     % ("none" if not ev.get("any")
                        else "%d commit(s): %s" % (
                            ev.get("commits_with_pass_summary"),
                            ", ".join(ev.get("quotes") or [])),
                        "" if not ev.get("commits_mentioning_failures")
                        else "  [%d mention failures]"
                             % ev.get("commits_mentioning_failures")))
        for subject in (report.get("commit_subjects") or [])[:8]:
            lines.append("    - %s" % subject[:88])
    lines.append("  VERDICT        : %s" % report.get("verdict"))
    return "\n".join(lines)


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("branch", help="the branch a hand pushed its work to")
    ap.add_argument("--repo", default=None,
                    help="owner/name (default: this checkout's origin)")
    ap.add_argument("--base", default=None,
                    help="compare against this branch (default: the repo's)")
    ap.add_argument("--json", action="store_true", help="machine-readable")
    args = ap.parse_args(argv)

    try:
        report = branch_report(args.branch, repo=args.repo, base=args.base)
    except CannotLook as exc:
        # NOT exit 1. "Could not look" and "nothing there" produce opposite
        # decisions, and only one of them is safe to act on.
        sys.stderr.write("COULD NOT LOOK: %s\n"
                         "This is not a report that the hand did nothing.\n"
                         % exc)
        return 2

    print(json.dumps(report, indent=1) if args.json else render(report))
    return 0 if report.get("exists") else 1


if __name__ == "__main__":
    sys.exit(main())
