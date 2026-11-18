"""Resource admission guard: the pure rule, the probes, the fallback, the wiring."""
from __future__ import annotations

import asyncio
import logging

import pytest

from forge_mcp import admission as A
from forge_mcp import jobs

OK = (8000, 6000, 20.0)


@pytest.fixture(autouse=True)
def defaults(monkeypatch):
    """Pin the thresholds to the documented defaults, whatever the test machine's env says."""
    for name, value in (("MIN_RAM_FREE_MB", 3000), ("MIN_COMMIT_FREE_MB", 2000),
                        ("MAX_CPU_PCT", 85.0), ("BATTERY_MIN_PCT", 30)):
        monkeypatch.setattr(A, name, value)


def test_healthy_machine_is_admitted():
    assert A.admission_check(*OK) == (True, "")


@pytest.mark.parametrize("bad, good, word", [
    ((2999, 6000, 20.0), (3000, 6000, 20.0), "RAM"),
    ((8000, 1999, 20.0), (8000, 2000, 20.0), "commit"),
    ((8000, 6000, 85.1), (8000, 6000, 85.0), "CPU"),
])
def test_each_limit_is_under_or_over_never_at(bad, good, word):
    ok, reason = A.admission_check(*bad)
    assert not ok and word in reason
    assert A.admission_check(*good)[0]


def test_every_failing_reading_is_named():
    ok, reason = A.admission_check(100, 100, 99.0, True, 5)
    assert not ok
    for word in ("RAM", "commit", "CPU", "on battery"):
        assert word in reason


def test_a_missing_reading_is_skipped_not_failed():
    assert A.admission_check(None, 6000, 20.0)[0]
    assert not A.admission_check(None, 100, 20.0)[0]
    assert A.admission_check(None, None, None) == (True, "unmeasured")


def test_battery_refuses_only_when_discharging_and_low():
    assert not A.admission_check(*OK, on_battery=True, battery_pct=29)[0]
    assert A.admission_check(*OK, on_battery=True, battery_pct=30)[0]
    assert A.admission_check(*OK, on_battery=False, battery_pct=5)[0]
    assert A.admission_check(*OK, on_battery=None, battery_pct=5)[0]


def test_thresholds_come_from_the_environment(monkeypatch):
    monkeypatch.setenv("FORGE_MIN_RAM_FREE_MB", "512")
    monkeypatch.setenv("FORGE_MAX_CPU_PCT", "not-a-number")
    assert A._env_num("FORGE_MIN_RAM_FREE_MB", 3000) == 512
    assert A._env_num("FORGE_MAX_CPU_PCT", 85.0, 0, 100) == 85.0
    monkeypatch.setenv("FORGE_BATTERY_MIN_PCT", "150")
    assert A._env_num("FORGE_BATTERY_MIN_PCT", 30, 0, 100) == 30


def test_cpu_average_math():
    assert A.cpu_pct_between((100, 1000), (150, 1100)) == pytest.approx(50.0)
    assert A.cpu_pct_between((100, 1000), (100, 1000)) is None


def test_linux_probes_read_proc_and_sys(tmp_path):
    meminfo = tmp_path / "meminfo"
    meminfo.write_text("MemTotal: 16000000 kB\nMemAvailable: 4096000 kB\n")
    assert A._read_memory_linux(str(meminfo)) == (4000.0, None)
    stat = tmp_path / "stat"
    stat.write_text("cpu  100 0 100 700 100 0 0 0 0 0\ncpu0 1 2 3 4\n")
    assert A._read_cpu_linux(str(stat)) == (800, 1000)
    supply = tmp_path / "ps"
    assert A._read_battery_linux(str(supply)) == (False, None)
    bat = supply / "BAT0"
    bat.mkdir(parents=True)
    (bat / "status").write_text("Discharging\n")
    (bat / "capacity").write_text("17\n")
    assert A._read_battery_linux(str(supply)) == (True, 17)
    (bat / "status").write_text("Charging\n")
    assert A._read_battery_linux(str(supply)) == (False, 17)


def _readings(**kw):
    base = {"ram_free_mb": 8000, "commit_free_mb": 6000, "cpu_pct": 20.0, "cpu_span_s": 300.0,
            "on_battery": False, "battery_pct": 90}
    base.update(kw)
    return base


def test_admit_refuses_without_override_and_admits_with_it(monkeypatch):
    monkeypatch.setattr(A, "read_resources", lambda: _readings(ram_free_mb=100))
    gate = A.admit()
    assert not gate["ok"] and "RAM" in gate["reason"]
    gate = A.admit(override=True)
    assert gate["ok"] and gate["overridden"]


def test_override_on_a_healthy_machine_is_not_reported_as_one(monkeypatch):
    monkeypatch.setattr(A, "read_resources", lambda: _readings())
    gate = A.admit(override=True)
    assert gate["ok"] and not gate["overridden"]


def test_a_short_cpu_span_is_unmeasured_and_said_so(monkeypatch):
    monkeypatch.setattr(A, "read_resources", lambda: _readings(cpu_pct=None, cpu_span_s=5.0))
    gate = A.admit()
    assert gate["ok"]
    assert "cpu_pct" in gate["unmeasured"]
    assert "not enforced" in gate["cpu_note"]


def test_a_broken_probe_does_not_raise(monkeypatch, caplog):
    def boom():
        raise OSError("no probe")
    monkeypatch.setattr(A, "read_memory_mb", boom)
    monkeypatch.setattr(A, "read_cpu_times", boom)
    monkeypatch.setattr(A, "read_battery", boom)
    with caplog.at_level(logging.WARNING, logger="forge.admission"):
        readings = A.read_resources()
    assert readings["ram_free_mb"] is None and readings["cpu_pct"] is None
    assert "probe failed" in caplog.text


def test_the_live_probe_runs_on_this_machine():
    gate = A.admit()
    assert set(gate) >= {"ok", "readings", "thresholds", "unmeasured"}


def test_a_refused_dispatch_spawns_nothing(monkeypatch, forge_env):
    monkeypatch.setattr(A, "read_resources", lambda: _readings(on_battery=True, battery_pct=3))
    req = jobs.DispatchRequest(prompt="do it", cwd=str(forge_env["proj"]), agent="copilot")
    result = asyncio.run(jobs.dispatch(req))
    assert result["status"] == "refused_admission"
    assert "plug in the charger" in result["message"]
    assert jobs.JOBS == {}
