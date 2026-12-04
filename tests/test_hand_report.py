"""The branch reader, and the one distinction it exists to protect:

    "the hand did nothing"   -- a finding about the hand
    "I could not look"       -- a finding about the QUESTION

They lead to opposite decisions; only one is safe to act on. No network: every gh call is stubbed.
"""
from __future__ import annotations

import json

import pytest

from forge_mcp import hand_report as H

REPO = "owner/repo"
REPO_OK = ("repos/owner/repo --jq", (0, "owner/repo\n", ""))
DEFAULT_MAIN = ("repos/owner/repo --jq .default_branch", (0, "main\n", ""))
NOT_FOUND = (1, "", "gh: Not Found (HTTP 404)")


@pytest.fixture()
def gh(monkeypatch):
    """Install a routing table: the first route whose needle is in the gh args answers."""
    def install(routes):
        def fake(args, timeout=90):
            endpoint = " ".join(args)
            for needle, response in routes:
                if needle in endpoint:
                    return response
            raise AssertionError("no stub for: %s" % endpoint)
        monkeypatch.setattr(H, "_gh", fake)
    return install


def _with_commits(gh, messages, files=None):
    head = json.dumps({"commit": {"sha": "a" * 40, "commit": {
        "message": messages[0] if messages else "", "committer": {"date": "2026-01-01T00:00:00Z"}}}})
    compare = json.dumps({"ahead_by": len(messages), "behind_by": 0,
                          "commits": [{"commit": {"message": m}} for m in messages],
                          "files": files if files is not None else [{"additions": 400, "deletions": 12}]})
    gh([REPO_OK, ("branches/", (0, head, "")), DEFAULT_MAIN, ("compare/", (0, compare, ""))])


def test_a_missing_repository_refuses_rather_than_reporting_no_work(gh):
    gh([("repos/owner/repo --jq", NOT_FOUND)])
    with pytest.raises(H.CannotLook, match="says nothing about whether the hand did any work"):
        H.branch_report("b", repo=REPO)


def test_a_missing_branch_in_a_real_repo_is_a_finding_not_a_refusal(gh):
    gh([REPO_OK, ("branches/", NOT_FOUND)])
    report = H.branch_report("ghost", repo=REPO)
    assert report["exists"] is False
    assert "nothing was pushed" in report["verdict"]


def test_an_unauthenticated_gh_refuses(gh):
    gh([("repos/owner/repo --jq", (1, "", "To get started with GitHub CLI, please run: gh auth login"))])
    with pytest.raises(H.CannotLook, match="not authenticated"):
        H.branch_report("b", repo=REPO)


def test_a_missing_gh_binary_refuses(monkeypatch):
    def boom(*a, **k):
        raise FileNotFoundError("gh")
    monkeypatch.setattr(H.subprocess, "run", boom)
    with pytest.raises(H.CannotLook, match="not installed"):
        H.branch_report("b", repo=REPO)


def test_malformed_json_refuses_rather_than_reporting_an_empty_branch(gh):
    gh([REPO_OK, ("branches/", (0, "not json", ""))])
    with pytest.raises(H.CannotLook):
        H.branch_report("b", repo=REPO)


def test_a_branch_with_no_commits_ahead_says_so_plainly(gh):
    _with_commits(gh, [], files=[])
    report = H.branch_report("idle", repo=REPO)
    assert report["commits_ahead"] == 0
    assert "NOT AHEAD" in report["verdict"]


def test_work_without_a_test_summary_is_called_out(gh):
    _with_commits(gh, ["feat: add the thing", "fix: tidy up"])
    report = H.branch_report("b", repo=REPO)
    assert report["commits_ahead"] == 2
    assert report["test_evidence"]["any"] is False
    assert "NO test summary" in report["verdict"]


def test_a_quoted_test_summary_is_found_and_counted(gh):
    _with_commits(gh, ["feat: thing [147 passed]", "docs: note", "fix: another [12 passed]"])
    ev = H.branch_report("b", repo=REPO)["test_evidence"]
    assert ev["commits_with_pass_summary"] == 2
    assert "147 passed" in ev["quotes"]


def test_failures_are_flagged_separately_and_the_diffstat_is_summed(gh):
    _with_commits(gh, ["wip: 3 failed, 10 passed"], files=[{"additions": 10, "deletions": 1},
                                                           {"additions": 5, "deletions": 2}])
    report = H.branch_report("b", repo=REPO)
    assert report["test_evidence"]["commits_mentioning_failures"] == 1
    assert (report["files_changed"], report["additions"], report["deletions"]) == (2, 15, 3)
    assert "VERDICT" in H.render(report)


class _Proc:
    def __init__(self, code, out):
        self.returncode, self.stdout, self.stderr = code, out, ""


def test_the_repo_is_never_guessed(monkeypatch):
    assert H.resolve_repo("a/b") == "a/b"
    monkeypatch.setattr(H.subprocess, "run", lambda *a, **k: _Proc(1, ""))
    with pytest.raises(H.CannotLook):
        H.resolve_repo(None)
    monkeypatch.setattr(H.subprocess, "run", lambda *a, **k: _Proc(0, "https://gitlab.example/a/b.git"))
    with pytest.raises(H.CannotLook):
        H.resolve_repo(None)
    monkeypatch.setattr(H.subprocess, "run", lambda *a, **k: _Proc(0, "git@github.com:octo/widgets.git\n"))
    assert H.resolve_repo(None) == "octo/widgets"


def test_the_cli_exit_code_separates_could_not_look_from_no_branch(gh, capsys):
    gh([("repos/owner/repo --jq", NOT_FOUND)])
    assert H.main(["b", "--repo", REPO]) == 2
    assert "COULD NOT LOOK" in capsys.readouterr().err
    gh([REPO_OK, ("branches/", NOT_FOUND)])
    assert H.main(["b", "--repo", REPO]) == 1


def test_repo_and_branch_are_validated_before_reaching_gh(gh):
    gh([])  # any gh call would fail the test
    with pytest.raises(H.CannotLook, match="owner/name"):
        H.branch_report("b", repo="a/b/../../user")
    with pytest.raises(H.CannotLook, match="plain branch"):
        H.branch_report("x/../../../user", repo=REPO)
    with pytest.raises(H.CannotLook, match="plain branch"):
        H.branch_report("-x", repo=REPO)


def test_a_non_github_remote_is_reported_without_its_credentials(monkeypatch):
    monkeypatch.setattr(H.subprocess, "run",
                        lambda *a, **k: _Proc(0, "https://someone:hunter2@git.example/o/r.git"))
    with pytest.raises(H.CannotLook) as err:
        H.resolve_repo(None)
    assert "hunter2" not in str(err.value) and "<hidden>@" in str(err.value)


def test_git_checks_never_start_a_monitor_daemon_or_read_stdin(monkeypatch):
    seen = {}

    def fake(cmd, **kw):
        seen["cmd"], seen["kw"] = cmd, kw
        return _Proc(0, "git@github.com:octo/widgets.git\n")
    monkeypatch.setattr(H.subprocess, "run", fake)
    H.resolve_repo(None)
    assert seen["cmd"][:3] == ["git", "-c", "core.fsmonitor=false"]
    assert seen["kw"]["stdin"] is H.subprocess.DEVNULL
    assert seen["kw"]["env"]["GIT_OPTIONAL_LOCKS"] == "0"
