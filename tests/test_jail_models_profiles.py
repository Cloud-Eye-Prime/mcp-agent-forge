"""The work jail, model aliases and effort, and named profiles."""
from __future__ import annotations

import json
import os

import pytest

from forge_mcp import jail, models, profiles

# --------------------------------------------------------------------------- jail


def test_no_roots_configured_refuses_everything(monkeypatch, forge_env):
    monkeypatch.delenv("FORGE_WORK_ROOTS")
    with pytest.raises(ValueError, match="no work roots configured"):
        jail.jail_work_dir(str(forge_env["proj"]))


def test_a_directory_inside_a_root_is_accepted_and_made_absolute(forge_env):
    assert jail.jail_work_dir(str(forge_env["proj"])) == os.path.abspath(str(forge_env["proj"]))
    assert jail.jail_work_dir(str(forge_env["work"])) == os.path.abspath(str(forge_env["work"]))


def test_outside_the_roots_is_refused_and_the_roots_are_named(forge_env):
    with pytest.raises(ValueError, match="outside the work jail"):
        jail.jail_work_dir(str(forge_env["tmp"]))


def test_a_sibling_with_a_shared_prefix_is_outside(forge_env):
    sibling = forge_env["tmp"] / "work-evil"
    sibling.mkdir()
    with pytest.raises(ValueError, match="outside"):
        jail.jail_work_dir(str(sibling))


def test_a_missing_directory_inside_a_root_is_refused(forge_env):
    with pytest.raises(ValueError, match="not found"):
        jail.jail_work_dir(str(forge_env["work"] / "nope"))


def test_a_symlink_out_of_the_jail_is_refused(forge_env):
    outside = forge_env["tmp"] / "outside"
    outside.mkdir()
    link = forge_env["work"] / "link"
    try:
        os.symlink(str(outside), str(link), target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks not permitted here")
    with pytest.raises(ValueError, match="outside"):
        jail.jail_work_dir(str(link))


def test_several_roots_split_on_the_path_separator(monkeypatch, forge_env):
    other = forge_env["tmp"] / "other"
    other.mkdir()
    monkeypatch.setenv("FORGE_WORK_ROOTS", os.pathsep.join([str(forge_env["work"]), str(other)]))
    assert len(jail.work_roots()) == 2
    assert jail.jail_work_dir(str(other))


# --------------------------------------------------------------------------- models


def test_aliases_name_current_models_and_full_ids_pass_through():
    assert models.resolve_claude_model("opus").startswith("claude-opus-")
    assert models.resolve_claude_model(" Sonnet ").startswith("claude-sonnet-")
    assert models.resolve_claude_model("claude-some-model-9") == "claude-some-model-9"


def test_no_model_means_the_cli_default_unless_configured(monkeypatch):
    assert models.resolve_claude_model(None) is None
    monkeypatch.setenv("FORGE_DEFAULT_MODEL", "haiku")
    assert models.resolve_claude_model("") == models.BUILTIN_ALIASES["haiku"]


def test_aliases_are_overridable_and_extensible_from_env(monkeypatch):
    monkeypatch.setenv("FORGE_ALIAS_OPUS", "claude-opus-next")
    monkeypatch.setenv("FORGE_ALIAS_FAST", "claude-haiku-x")
    assert models.resolve_claude_model("opus") == "claude-opus-next"
    assert models.resolve_claude_model("fast") == "claude-haiku-x"


def test_effort_levels_are_checked_before_dispatch():
    for level in models.EFFORT_LEVELS:
        assert models.normalise_effort(level.upper() + " ") == level
    assert models.normalise_effort("") is None
    with pytest.raises(ValueError, match="low, medium, high, xhigh, max"):
        models.normalise_effort("extreme")


def test_opencode_model_default_and_passthrough(monkeypatch):
    assert models.resolve_opencode_model("") == models.OPENCODE_DEFAULT_MODEL
    assert models.resolve_opencode_model("prov/model") == "prov/model"
    monkeypatch.setenv("OPENCODE_DEFAULT_MODEL", "a/b")
    assert models.resolve_opencode_model(None) == "a/b"


# --------------------------------------------------------------------------- profiles


def test_the_default_profile_is_the_cli_home():
    assert profiles.resolve_profile(None) == ("default", None, None)
    assert profiles.resolve_profile("  ") == ("default", None, None)


def test_profiles_come_from_env_and_names_are_normalised(monkeypatch, tmp_path):
    home = tmp_path / "work-home"
    home.mkdir()
    monkeypatch.setenv("FORGE_PROFILE_WORK", str(home))
    assert profiles.resolve_profile(" WORK ") == ("work", os.path.abspath(str(home)), None)


def test_an_unknown_profile_is_refused_never_defaulted():
    name, config_dir, err = profiles.resolve_profile("wrok")
    assert config_dir is None and err
    assert "unknown profile" in err and "default" in err and "never fall back" in err


def test_a_profile_without_a_home_yet_says_how_to_create_it(monkeypatch, tmp_path):
    monkeypatch.setenv("FORGE_PROFILE_LATER", str(tmp_path / "missing"))
    _name, _dir, err = profiles.resolve_profile("later")
    assert err and "CLAUDE_CONFIG_DIR" in err and "claude auth login" in err


def test_the_default_profile_name_is_configurable(monkeypatch, tmp_path):
    home = tmp_path / "h"
    home.mkdir()
    monkeypatch.setenv("FORGE_PROFILE_TEAM", str(home))
    monkeypatch.setenv("FORGE_DEFAULT_PROFILE", "team")
    assert profiles.resolve_profile(None)[0] == "team"
    assert [r["name"] for r in profiles.describe() if r["default"]] == ["team"]


def _runner(status):
    def run(cmd, env, timeout):
        assert cmd[-2:] == ["auth", "status"]
        return 0, json.dumps(status) if isinstance(status, dict) else status
    return run


def test_a_subscription_login_is_allowed_and_says_it_is_unpinned():
    ok, detail = profiles.verify_profile(None, ["claude"], runner=_runner(
        {"loggedIn": True, "authMethod": "claude.ai", "email": "a@example.com"}))
    assert ok and "not pinned" in detail


def test_an_api_key_login_is_refused():
    ok, detail = profiles.verify_profile(None, ["claude"], runner=_runner(
        {"loggedIn": True, "authMethod": "api_key", "apiKeySource": "ANTHROPIC_API_KEY"}))
    assert not ok and "NOT a subscription login" in detail


def test_not_logged_in_is_refused():
    ok, detail = profiles.verify_profile(None, ["claude"], runner=_runner({"loggedIn": False}))
    assert not ok and "NOT LOGGED IN" in detail


def test_the_wrong_account_is_refused_and_case_is_ignored(monkeypatch):
    monkeypatch.setenv("FORGE_EMAIL_DEFAULT", "Right@Example.com")
    ok, detail = profiles.verify_profile(None, ["claude"], runner=_runner(
        {"loggedIn": True, "authMethod": "claude.ai", "email": "wrong@example.com"}))
    assert not ok and "WRONG LOGIN" in detail
    ok, detail = profiles.verify_profile(None, ["claude"], runner=_runner(
        {"loggedIn": True, "authMethod": "claude.ai", "email": "right@example.com"}))
    assert ok and detail.startswith("verified")


def test_an_unknown_profile_is_refused_before_any_subprocess():
    def never(*a):
        raise AssertionError("must not run")
    ok, detail = profiles.verify_profile("ghost", ["claude"], runner=never)
    assert not ok and "unknown profile" in detail


def test_the_soft_edge_is_only_for_answers_not_received():
    ok, detail = profiles.verify_profile(None, ["claude"], runner=_runner("garbled"))
    assert ok and "not verified" in detail

    def raises(*a):
        raise OSError("no such file")
    ok, detail = profiles.verify_profile(None, ["claude"], runner=raises)
    assert ok and "not verified" in detail


def test_the_profile_home_reaches_the_status_check(monkeypatch, tmp_path):
    home = tmp_path / "h2"
    home.mkdir()
    monkeypatch.setenv("FORGE_PROFILE_SECOND", str(home))
    seen = {}

    def run(cmd, env, timeout):
        seen["dir"] = env.get("CLAUDE_CONFIG_DIR")
        return 0, json.dumps({"loggedIn": True, "authMethod": "claude.ai"})
    assert profiles.verify_profile("second", ["claude"], runner=run)[0]
    assert seen["dir"] == os.path.abspath(str(home))


def test_the_auth_status_check_closes_stdin(monkeypatch):
    import subprocess
    from forge_mcp import profiles
    seen = {}

    class P:
        returncode, stdout = 0, "{}"

    monkeypatch.setattr(profiles.subprocess, "run",
                        lambda cmd, **kw: seen.update(kw) or P())
    profiles._default_runner(["claude", "auth", "status"], {}, 5)
    assert seen["stdin"] is subprocess.DEVNULL
