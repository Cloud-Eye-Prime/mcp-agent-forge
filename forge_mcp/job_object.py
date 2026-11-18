"""Windows Job Object for a dispatched agent's process tree.

WHY. A builder agent backgrounds a test run (pytest and its xdist workers,
say); the job ends, the agent's own process exits, and the tests live on as
orphans eating CPU and RAM. A Job Object fixes that at the OS level: every
child the agent starts inherits membership, so when the job ends the whole
tree is terminated at once.

Shape:
  * JobObject.open(pid) -- create a job, set KILL_ON_JOB_CLOSE, assign pid.
    Returns None (a no-op) off Windows, or when any step fails. A broken
    guard must never stop work from starting.
  * JobObject.reap(log_path) -- at job end: list what is still alive in the
    job, measure each (MB), write one line per survivor to the job's log,
    TERMINATE the job, close the handle. Returns [(pid, mb), ...].
  * KILL_ON_JOB_CLOSE also covers a server crash: the OS closes the handle
    and kills the tree.

The Win32 calls sit behind a tiny class (_Win32) so tests drive the logic
with a fake. The CLI's background-task wait ceiling is untouched: the agent
still gets to wait for its background work; the job object only ends what
is left after the agent is done.
"""
from __future__ import annotations

import ctypes
import logging
import platform
from typing import Any, List, Optional, Tuple

log = logging.getLogger("forge.job_object")

IS_WINDOWS = platform.system() == "Windows"

JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000
JOB_OBJECT_EXTENDED_LIMIT_INFORMATION_CLASS = 9
JOB_OBJECT_BASIC_PROCESS_ID_LIST_CLASS = 3
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
PROCESS_SET_QUOTA = 0x0100
PROCESS_TERMINATE = 0x0001
_MB = 1024 * 1024
_MAX_PIDS = 4096


class _Win32:
    """The handful of kernel32 calls the job needs. Raises OSError on failure."""

    def __init__(self) -> None:
        self._k = ctypes.WinDLL("kernel32", use_last_error=True)
        k = self._k
        k.CreateJobObjectW.restype = ctypes.c_void_p
        k.CreateJobObjectW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p]
        k.OpenProcess.restype = ctypes.c_void_p
        k.OpenProcess.argtypes = [ctypes.c_ulong, ctypes.c_int, ctypes.c_ulong]
        k.AssignProcessToJobObject.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        k.SetInformationJobObject.argtypes = [
            ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p, ctypes.c_ulong]
        k.QueryInformationJobObject.argtypes = [
            ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p, ctypes.c_ulong,
            ctypes.c_void_p]
        k.TerminateJobObject.argtypes = [ctypes.c_void_p, ctypes.c_uint]
        k.CloseHandle.argtypes = [ctypes.c_void_p]
        k.K32GetProcessMemoryInfo.argtypes = [
            ctypes.c_void_p, ctypes.c_void_p, ctypes.c_ulong]

    def create_job(self) -> int:
        h = self._k.CreateJobObjectW(None, None)
        if not h:
            raise OSError("CreateJobObject failed (%d)" % ctypes.get_last_error())
        return h

    def set_kill_on_close(self, job: int) -> None:
        class _Basic(ctypes.Structure):
            _fields_ = [("PerProcessUserTimeLimit", ctypes.c_longlong),
                        ("PerJobUserTimeLimit", ctypes.c_longlong),
                        ("LimitFlags", ctypes.c_ulong),
                        ("MinimumWorkingSetSize", ctypes.c_size_t),
                        ("MaximumWorkingSetSize", ctypes.c_size_t),
                        ("ActiveProcessLimit", ctypes.c_ulong),
                        ("Affinity", ctypes.c_size_t),
                        ("PriorityClass", ctypes.c_ulong),
                        ("SchedulingClass", ctypes.c_ulong)]

        class _Io(ctypes.Structure):
            _fields_ = [(n, ctypes.c_ulonglong) for n in (
                "ReadOps", "WriteOps", "OtherOps", "ReadBytes", "WriteBytes",
                "OtherBytes")]

        class _Ext(ctypes.Structure):
            _fields_ = [("Basic", _Basic), ("Io", _Io),
                        ("ProcessMemoryLimit", ctypes.c_size_t),
                        ("JobMemoryLimit", ctypes.c_size_t),
                        ("PeakProcessMemoryUsed", ctypes.c_size_t),
                        ("PeakJobMemoryUsed", ctypes.c_size_t)]

        info = _Ext()
        info.Basic.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not self._k.SetInformationJobObject(
                job, JOB_OBJECT_EXTENDED_LIMIT_INFORMATION_CLASS,
                ctypes.byref(info), ctypes.sizeof(info)):
            raise OSError("SetInformationJobObject failed (%d)"
                          % ctypes.get_last_error())

    def assign(self, job: int, pid: int) -> None:
        proc = self._k.OpenProcess(
            PROCESS_SET_QUOTA | PROCESS_TERMINATE, 0, pid)
        if not proc:
            raise OSError("OpenProcess(%d) failed (%d)"
                          % (pid, ctypes.get_last_error()))
        try:
            if not self._k.AssignProcessToJobObject(job, proc):
                raise OSError("AssignProcessToJobObject failed (%d)"
                              % ctypes.get_last_error())
        finally:
            self._k.CloseHandle(proc)

    def pids(self, job: int) -> List[int]:
        class _List(ctypes.Structure):
            _fields_ = [("Assigned", ctypes.c_ulong),
                        ("InList", ctypes.c_ulong),
                        ("Ids", ctypes.c_size_t * _MAX_PIDS)]

        buf = _List()
        if not self._k.QueryInformationJobObject(
                job, JOB_OBJECT_BASIC_PROCESS_ID_LIST_CLASS,
                ctypes.byref(buf), ctypes.sizeof(buf), None):
            raise OSError("QueryInformationJobObject failed (%d)"
                          % ctypes.get_last_error())
        return [int(buf.Ids[i]) for i in range(buf.InList)]

    def rss_mb(self, pid: int) -> Optional[float]:
        """Working set in MB, or None if the process cannot be read."""
        class _Counters(ctypes.Structure):
            _fields_ = [("cb", ctypes.c_ulong),
                        ("PageFaultCount", ctypes.c_ulong),
                        ("PeakWorkingSetSize", ctypes.c_size_t),
                        ("WorkingSetSize", ctypes.c_size_t),
                        ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                        ("QuotaPagedPoolUsage", ctypes.c_size_t),
                        ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                        ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                        ("PagefileUsage", ctypes.c_size_t),
                        ("PeakPagefileUsage", ctypes.c_size_t)]

        proc = self._k.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, 0, pid)
        if not proc:
            return None
        try:
            c = _Counters()
            c.cb = ctypes.sizeof(c)
            if not self._k.K32GetProcessMemoryInfo(
                    proc, ctypes.byref(c), c.cb):
                return None
            return c.WorkingSetSize / _MB
        finally:
            self._k.CloseHandle(proc)

    def terminate(self, job: int) -> None:
        if not self._k.TerminateJobObject(job, 1):
            raise OSError("TerminateJobObject failed (%d)"
                          % ctypes.get_last_error())

    def close(self, job: int) -> None:
        self._k.CloseHandle(job)


def _append_log(log_path: Optional[str], text: str) -> None:
    """Append one line to the job's log; never raises."""
    if not log_path:
        return
    try:
        with open(log_path, "a", encoding="utf-8", errors="replace") as fh:
            fh.write(text + "\n")
    except OSError as exc:
        log.warning("job_object: could not write %s: %s", log_path, exc)


class JobObject:
    """One job object holding one forge job's process tree."""

    def __init__(self, api: Any, handle: int, root_pid: int) -> None:
        self._api = api
        self._handle: Optional[int] = handle
        self.root_pid = root_pid

    @classmethod
    def open(cls, pid: int, log_path: Optional[str] = None,
             api: Any = None) -> "Optional[JobObject]":
        """Create a job, arm KILL_ON_JOB_CLOSE, put `pid` in it.

        None when not on Windows (api is None and not Windows) or when any
        Win32 step fails: the job then runs unguarded, as before, and the
        reason is logged.
        """
        if api is None:
            if not IS_WINDOWS:
                return None
            try:
                api = _Win32()
            except (OSError, AttributeError) as exc:
                log.warning("job_object: win32 unavailable: %s", exc)
                return None
        handle: Optional[int] = None
        try:
            handle = api.create_job()
            api.set_kill_on_close(handle)
            api.assign(handle, pid)
        except OSError as exc:
            log.warning("job_object: not armed for pid %s: %s", pid, exc)
            _append_log(log_path, "[job-object] not armed for pid %s: %s"
                        % (pid, exc))
            if handle is not None:
                try:
                    api.close(handle)
                except OSError:
                    pass
            return None
        return cls(api, handle, pid)

    def reap(self, log_path: Optional[str] = None) -> List[Tuple[int, Optional[float]]]:
        """End of job: log and kill every process still in the job.

        Returns [(pid, mb_or_None), ...] for the survivors (the agent's own
        root process counts when it is still alive). Idempotent: a second
        call returns []. Never raises.
        """
        if self._handle is None:
            return []
        handle, self._handle = self._handle, None
        survivors: List[Tuple[int, Optional[float]]] = []
        try:
            try:
                for pid in self._api.pids(handle):
                    survivors.append((pid, self._api.rss_mb(pid)))
            except OSError as exc:
                log.warning("job_object: could not list job: %s", exc)
                _append_log(log_path, "[job-object] could not list job: %s" % exc)
            if survivors:
                total = sum(mb for _, mb in survivors if mb is not None)
                _append_log(log_path, "[job-object] killing %d leftover "
                            "process(es), %.0f MB: %s" % (
                                len(survivors), total, ", ".join(
                                    "pid %d (%s)" % (p, "%.0f MB" % mb
                                                     if mb is not None else "? MB")
                                    for p, mb in survivors)))
            else:
                _append_log(log_path, "[job-object] job ended clean: no "
                            "leftover processes")
            try:
                self._api.terminate(handle)
            except OSError as exc:
                log.warning("job_object: terminate failed: %s", exc)
                _append_log(log_path, "[job-object] terminate failed: %s" % exc)
        finally:
            try:
                self._api.close(handle)
            except OSError as exc:
                log.warning("job_object: close failed: %s", exc)
        return survivors

