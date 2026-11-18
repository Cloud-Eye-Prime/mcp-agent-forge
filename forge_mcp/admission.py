"""Resource admission guard for local agent spawns.

A coding agent plus the test runs it starts can take gigabytes of RAM and
every core. Starting one more on a machine that is already out of memory
loses work mid-job; starting one on a laptop at 5% battery can end in a hard
power-off. So a new job is refused while:

  * free RAM is under FORGE_MIN_RAM_FREE_MB (default 3000), or
  * free commit headroom is under FORGE_MIN_COMMIT_FREE_MB (default 2000;
    Windows only, where commit is the limit allocations actually hit), or
  * CPU averaged over about 5 minutes is over FORGE_MAX_CPU_PCT (default 85), or
  * the machine is ON BATTERY with charge under FORGE_BATTERY_MIN_PCT (default 30).

On AC, or with no battery (a desktop), the battery check passes. Every call
may pass ``admission_override=True``; the result then says it was overridden.

Probes: Windows via ctypes (no subprocess), Linux via /proc and /sys. On other
platforms the readings are None. A probe that breaks must never block work:
a missing reading is admitted and reported as unmeasured, and logged.

Three pieces, all stdlib:
  * admission_check -- a pure decision over the readings;
  * read_resources  -- the cheap live probe;
  * admit           -- the two joined, with the override and the
                       'unmeasured' report callers need.
"""
from __future__ import annotations

import ctypes
import glob
import logging
import os
import sys
import threading
import time
from collections import deque
from typing import Any, Deque, Dict, Optional, Tuple

log = logging.getLogger("forge.admission")


def _env_num(name: str, default: float, lo: float = 0.0, hi: float = float("inf")) -> float:
    """A number from the environment; a missing or bad value falls back to the default."""
    try:
        value = float(os.environ.get(name, ""))
    except ValueError:
        return default
    return value if lo <= value <= hi else default


# THE thresholds -- the only place they are written down.
MIN_RAM_FREE_MB = _env_num("FORGE_MIN_RAM_FREE_MB", 3000)
MIN_COMMIT_FREE_MB = _env_num("FORGE_MIN_COMMIT_FREE_MB", 2000)
MAX_CPU_PCT = _env_num("FORGE_MAX_CPU_PCT", 85.0, 0, 100)
BATTERY_MIN_PCT = _env_num("FORGE_BATTERY_MIN_PCT", 30, 0, 100)
CPU_WINDOW_S = 300.0          # "about 5 minutes"
CPU_SAMPLE_EVERY_S = 10.0     # background sampler period
MIN_CPU_SPAN_S = 60.0         # a CPU reading over a shorter span is 'unmeasured'

IS_WINDOWS = sys.platform == "win32"
IS_LINUX = sys.platform.startswith("linux")
_MB = 1024 * 1024


def admission_check(
    ram_free_mb: Optional[float],
    commit_free_mb: Optional[float],
    cpu_pct: Optional[float],
    on_battery: Optional[bool] = None,
    battery_pct: Optional[float] = None,
) -> Tuple[bool, str]:
    """Decide whether a new local spawn may start.

    A reading of None means "could not be measured" and is skipped, never
    treated as a failure. Returns (ok, reason); reason is empty when ok and
    something was measured, 'unmeasured' when nothing was. Limits are
    'under' / 'over', never 'at'.
    """
    if (ram_free_mb is None and commit_free_mb is None and cpu_pct is None
            and on_battery is None and battery_pct is None):
        return True, "unmeasured"
    problems = []
    if ram_free_mb is not None and ram_free_mb < MIN_RAM_FREE_MB:
        problems.append("free RAM %.0f MB is under %.0f MB" % (ram_free_mb, MIN_RAM_FREE_MB))
    if commit_free_mb is not None and commit_free_mb < MIN_COMMIT_FREE_MB:
        problems.append("free commit %.0f MB is under %.0f MB"
                        % (commit_free_mb, MIN_COMMIT_FREE_MB))
    if cpu_pct is not None and cpu_pct > MAX_CPU_PCT:
        problems.append("CPU %.1f%% (5 min avg) is over %.0f%%" % (cpu_pct, MAX_CPU_PCT))
    if on_battery is True and battery_pct is not None and battery_pct < BATTERY_MIN_PCT:
        problems.append("on battery at %.0f%%: plug in the charger (refuses under %.0f%%)"
                        % (battery_pct, BATTERY_MIN_PCT))
    if problems:
        return False, "; ".join(problems)
    return True, ""


# --------------------------------------------------------------------------- Windows probes

class _MemStatusEx(ctypes.Structure):
    _fields_ = [
        ("dwLength", ctypes.c_ulong),
        ("dwMemoryLoad", ctypes.c_ulong),
        ("ullTotalPhys", ctypes.c_ulonglong),
        ("ullAvailPhys", ctypes.c_ulonglong),
        ("ullTotalPageFile", ctypes.c_ulonglong),
        ("ullAvailPageFile", ctypes.c_ulonglong),
        ("ullTotalVirtual", ctypes.c_ulonglong),
        ("ullAvailVirtual", ctypes.c_ulonglong),
        ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
    ]


class _FileTime(ctypes.Structure):
    _fields_ = [("lo", ctypes.c_ulong), ("hi", ctypes.c_ulong)]


class _PowerStatus(ctypes.Structure):
    _fields_ = [
        ("ACLineStatus", ctypes.c_ubyte),
        ("BatteryFlag", ctypes.c_ubyte),
        ("BatteryLifePercent", ctypes.c_ubyte),
        ("SystemStatusFlag", ctypes.c_ubyte),
        ("BatteryLifeTime", ctypes.c_ulong),
        ("BatteryFullLifeTime", ctypes.c_ulong),
    ]


def _ft(ft: "_FileTime") -> int:
    return (ft.hi << 32) | ft.lo


def _kernel32() -> Any:
    return ctypes.windll.kernel32  # type: ignore[attr-defined]


def _read_memory_windows() -> Tuple[Optional[float], Optional[float]]:
    """(free RAM, free commit) in MB via GlobalMemoryStatusEx.

    ullAvailPageFile is the commit limit minus the commit charge: the
    headroom before allocations start failing.
    """
    st = _MemStatusEx()
    st.dwLength = ctypes.sizeof(_MemStatusEx)
    if not _kernel32().GlobalMemoryStatusEx(ctypes.byref(st)):
        raise OSError("GlobalMemoryStatusEx failed")
    return st.ullAvailPhys / _MB, st.ullAvailPageFile / _MB


def _read_cpu_windows() -> Tuple[int, int]:
    """Cumulative (idle, total) ticks via GetSystemTimes (kernel time includes idle)."""
    idle, kern, user = _FileTime(), _FileTime(), _FileTime()
    if not _kernel32().GetSystemTimes(ctypes.byref(idle), ctypes.byref(kern), ctypes.byref(user)):
        raise OSError("GetSystemTimes failed")
    return _ft(idle), _ft(kern) + _ft(user)


def _read_battery_windows() -> Tuple[Optional[bool], Optional[int]]:
    """(on_battery, percent) via GetSystemPowerStatus.

    on_battery is False on AC or with no battery (BatteryFlag 128), True when
    discharging, None when the line status is unknown (255).
    """
    st = _PowerStatus()
    if not _kernel32().GetSystemPowerStatus(ctypes.byref(st)):
        raise OSError("GetSystemPowerStatus failed")
    pct = st.BatteryLifePercent if st.BatteryLifePercent <= 100 else None
    if st.BatteryFlag == 128:
        return False, None
    if st.ACLineStatus == 1:
        return False, pct
    if st.ACLineStatus == 0:
        return True, pct
    return None, pct


# --------------------------------------------------------------------------- Linux probes

def _read_memory_linux(meminfo: str = "/proc/meminfo") -> Tuple[Optional[float], Optional[float]]:
    """(MemAvailable MB, None). Commit is not reported on Linux: unless
    vm.overcommit_memory is 2 the kernel does not refuse on CommitLimit, so a
    commit reading would refuse jobs that would run fine."""
    with open(meminfo, encoding="ascii", errors="replace") as fh:
        for line in fh:
            if line.startswith("MemAvailable:"):
                return int(line.split()[1]) / 1024.0, None
    raise OSError("MemAvailable not in %s" % meminfo)


def _read_cpu_linux(stat: str = "/proc/stat") -> Tuple[int, int]:
    """Cumulative (idle, total) jiffies from the aggregate cpu line (idle + iowait count as idle)."""
    with open(stat, encoding="ascii", errors="replace") as fh:
        first = fh.readline().split()
    if not first or first[0] != "cpu":
        raise OSError("no aggregate cpu line in %s" % stat)
    vals = [int(v) for v in first[1:]]
    idle = vals[3] + (vals[4] if len(vals) > 4 else 0)
    return idle, sum(vals[:8])


def _read_battery_linux(root: str = "/sys/class/power_supply") -> Tuple[Optional[bool], Optional[int]]:
    """(on_battery, percent) from the first BAT* supply; (False, None) when there is none."""
    bats = sorted(glob.glob(os.path.join(root, "BAT*")))
    if not bats:
        return False, None
    with open(os.path.join(bats[0], "status"), encoding="ascii", errors="replace") as fh:
        status = fh.read().strip().lower()
    pct: Optional[int] = None
    try:
        with open(os.path.join(bats[0], "capacity"), encoding="ascii", errors="replace") as fh:
            pct = int(fh.read().strip())
    except (OSError, ValueError):
        pct = None
    if status == "discharging":
        return True, pct
    if status in ("charging", "full", "not charging"):
        return False, pct
    return None, pct


# --------------------------------------------------------------------------- dispatchers

def read_memory_mb() -> Tuple[Optional[float], Optional[float]]:
    """(free RAM MB, free commit MB). Raises OSError where there is no probe."""
    if IS_WINDOWS:
        return _read_memory_windows()
    if IS_LINUX:
        return _read_memory_linux()
    raise OSError("no memory probe on %s" % sys.platform)


def read_cpu_times() -> Tuple[int, int]:
    """Cumulative (idle, total) ticks. Raises OSError where there is no probe."""
    if IS_WINDOWS:
        return _read_cpu_windows()
    if IS_LINUX:
        return _read_cpu_linux()
    raise OSError("no cpu probe on %s" % sys.platform)


def read_battery() -> Tuple[Optional[bool], Optional[int]]:
    """(on_battery, percent). Raises OSError where there is no probe."""
    if IS_WINDOWS:
        return _read_battery_windows()
    if IS_LINUX:
        return _read_battery_linux()
    raise OSError("no battery probe on %s" % sys.platform)


def cpu_pct_between(old: Tuple[int, int], new: Tuple[int, int]) -> Optional[float]:
    """Busy percentage between two (idle, total) samples; None if no ticks passed."""
    d_total = new[1] - old[1]
    if d_total <= 0:
        return None
    d_idle = new[0] - old[0]
    return max(0.0, min(100.0, 100.0 * (1.0 - d_idle / d_total)))


class CpuAverager:
    """Rolling CPU average over ~CPU_WINDOW_S, kept in-process.

    Cumulative counters make the average a single subtraction: the busy
    share between the oldest retained sample and now.
    """

    def __init__(self) -> None:
        self._samples: Deque[Tuple[float, Tuple[int, int]]] = deque()
        self._lock = threading.Lock()
        self._thread: Optional[threading.Thread] = None

    def sample(self) -> Tuple[float, Tuple[int, int]]:
        """Record one sample (raises OSError if the counters are unreadable)."""
        now = time.monotonic()
        entry = (now, read_cpu_times())
        with self._lock:
            self._samples.append(entry)
            # Keep one sample at or beyond the window edge, drop the rest.
            while len(self._samples) > 2 and now - self._samples[1][0] >= CPU_WINDOW_S:
                self._samples.popleft()
        return entry

    def start_background(self) -> None:
        """Begin a daemon sampler so the window fills between dispatches."""
        if self._thread is not None:
            return
        self._thread = threading.Thread(target=self._loop, name="forge-admission-cpu", daemon=True)
        self._thread.start()

    def _loop(self) -> None:
        while True:
            try:
                self.sample()
            except OSError as exc:
                log.warning("admission: cpu sampler stopped: %s", exc)
                return
            time.sleep(CPU_SAMPLE_EVERY_S)

    def average(self) -> Tuple[Optional[float], float]:
        """(CPU percent, sampled span in seconds) over the retained window. Never blocks."""
        now_entry = self.sample()
        with self._lock:
            oldest = self._samples[0]
        return cpu_pct_between(oldest[1], now_entry[1]), now_entry[0] - oldest[0]


_CPU = CpuAverager()


def read_resources() -> Dict[str, Optional[float]]:
    """Live readings: ram_free_mb, commit_free_mb, cpu_pct, cpu_span_s, on_battery, battery_pct.

    cpu_pct is None while the sampled span is under MIN_CPU_SPAN_S: a fresh
    process has a moment of history, which is not a 5-minute average. Each
    reading fails independently, so one broken probe does not hide the rest.
    """
    out: Dict[str, Optional[float]] = {
        "ram_free_mb": None, "commit_free_mb": None, "cpu_pct": None,
        "cpu_span_s": None, "on_battery": None, "battery_pct": None}
    try:
        ram, commit = read_memory_mb()
        out["ram_free_mb"] = None if ram is None else round(ram)
        out["commit_free_mb"] = None if commit is None else round(commit)
    except (OSError, AttributeError, ValueError) as exc:
        log.warning("admission: memory probe failed: %s", exc)
    try:
        _CPU.start_background()
        cpu, span = _CPU.average()
        out["cpu_span_s"] = round(span, 1)
        if cpu is not None and span >= MIN_CPU_SPAN_S:
            out["cpu_pct"] = round(cpu, 1)
    except (OSError, AttributeError, ValueError) as exc:
        log.warning("admission: cpu probe failed: %s", exc)
    try:
        out["on_battery"], out["battery_pct"] = read_battery()
    except (OSError, AttributeError, ValueError) as exc:
        log.warning("admission: battery probe failed: %s", exc)
    return out


def admit(override: bool = False) -> Dict[str, Any]:
    """Probe and decide. The caller refuses the spawn when ['ok'] is False.

    Keys: ok, overridden, measured, unmeasured, cpu_note, reason, readings,
    thresholds. With override=True the readings are still taken and
    reported, and ok is True even when the check failed (overridden says so).
    """
    readings = read_resources()
    ok, reason = admission_check(
        readings["ram_free_mb"], readings["commit_free_mb"], readings["cpu_pct"],
        readings.get("on_battery"), readings.get("battery_pct"))
    unmeasured = [k for k in ("ram_free_mb", "cpu_pct") if readings[k] is None]
    if IS_WINDOWS and readings["commit_free_mb"] is None:
        unmeasured.append("commit_free_mb")
    if readings.get("on_battery") is None:
        unmeasured.append("on_battery")
    cpu_note = ""
    span = readings.get("cpu_span_s")
    if readings["cpu_pct"] is None and span is not None and span < MIN_CPU_SPAN_S:
        cpu_note = ("CPU not enforced yet: sampled span %.0f s is under %.0f s (server "
                    "just started); RAM and battery still enforced" % (span, MIN_CPU_SPAN_S))
    if unmeasured:
        log.info("admission: unmeasured readings: %s", ", ".join(unmeasured))
    return {
        "ok": ok or override,
        "overridden": bool(override and not ok),
        "measured": not unmeasured,
        "unmeasured": unmeasured,
        "cpu_note": cpu_note,
        "reason": reason,
        "readings": readings,
        "thresholds": {
            "min_ram_free_mb": MIN_RAM_FREE_MB,
            "min_commit_free_mb": MIN_COMMIT_FREE_MB,
            "max_cpu_pct": MAX_CPU_PCT,
            "battery_min_pct": BATTERY_MIN_PCT,
        },
    }


def summary(gate: Dict[str, Any]) -> Dict[str, Any]:
    """The part of an admission result worth echoing on a started job."""
    return {key: gate.get(key) for key in ("overridden", "measured", "unmeasured", "cpu_note", "readings")}


def refusal(gate: Dict[str, Any], agent: str) -> Dict[str, Any]:
    """The result for a spawn the guard refused. Nothing was started or queued."""
    r = gate["readings"]
    return {
        "success": False,
        "status": "refused_admission",
        "agent": agent,
        "error": "not started: %s" % gate["reason"],
        "readings": r,
        "thresholds": gate["thresholds"],
        "message": (
            "Resource admission guard refused this start (ram_free_mb=%s, commit_free_mb=%s, "
            "cpu_pct_5min=%s, on_battery=%s, battery_pct=%s). Wait, free memory, plug in the "
            "charger, or re-send with admission_override=True." % (
                r.get("ram_free_mb"), r.get("commit_free_mb"), r.get("cpu_pct"),
                r.get("on_battery"), r.get("battery_pct"))),
    }
