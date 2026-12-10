"""A Windows Job Object that kills every process it holds when closed."""

from __future__ import annotations

import ctypes
import functools
import sys
from ctypes import wintypes
from typing import ClassVar

from openhands.sdk.logger import get_logger


logger = get_logger(__name__)

_JOB_OBJECT_BASIC_PROCESS_ID_LIST = 3
_JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9
_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000
_PROCESS_TERMINATE = 0x0001
_PROCESS_SET_QUOTA = 0x0100
_MAX_JOB_PIDS = 1024


class _IoCounters(ctypes.Structure):
    _fields_: ClassVar = [
        ("ReadOperationCount", ctypes.c_ulonglong),
        ("WriteOperationCount", ctypes.c_ulonglong),
        ("OtherOperationCount", ctypes.c_ulonglong),
        ("ReadTransferCount", ctypes.c_ulonglong),
        ("WriteTransferCount", ctypes.c_ulonglong),
        ("OtherTransferCount", ctypes.c_ulonglong),
    ]


class _BasicLimitInformation(ctypes.Structure):
    _fields_: ClassVar = [
        ("PerProcessUserTimeLimit", ctypes.c_longlong),
        ("PerJobUserTimeLimit", ctypes.c_longlong),
        ("LimitFlags", wintypes.DWORD),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", wintypes.DWORD),
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", wintypes.DWORD),
        ("SchedulingClass", wintypes.DWORD),
    ]


class _ExtendedLimitInformation(ctypes.Structure):
    _fields_: ClassVar = [
        ("BasicLimitInformation", _BasicLimitInformation),
        ("IoInfo", _IoCounters),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


class _BasicProcessIdList(ctypes.Structure):
    _fields_: ClassVar = [
        ("NumberOfAssignedProcesses", wintypes.DWORD),
        ("NumberOfProcessIdsInList", wintypes.DWORD),
        ("ProcessIdList", ctypes.c_size_t * _MAX_JOB_PIDS),
    ]


@functools.cache
def _kernel32() -> ctypes.CDLL:
    if sys.platform != "win32":
        raise OSError("Job Objects are Windows-only")
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
    kernel32.CreateJobObjectW.restype = wintypes.HANDLE
    kernel32.SetInformationJobObject.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
    ]
    kernel32.SetInformationJobObject.restype = wintypes.BOOL
    kernel32.QueryInformationJobObject.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
    ]
    kernel32.QueryInformationJobObject.restype = wintypes.BOOL
    kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    kernel32.AssignProcessToJobObject.restype = wintypes.BOOL
    kernel32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
    kernel32.TerminateJobObject.restype = wintypes.BOOL
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    return kernel32


def _last_error() -> int:
    return ctypes.get_last_error() if sys.platform == "win32" else 0


class WindowsJob:
    """A kill-on-close Job Object; inactive off Windows or when Win32 refuses it."""

    def __init__(self) -> None:
        self._handle: int | None = None
        if sys.platform != "win32":
            return
        kernel32 = _kernel32()
        handle = kernel32.CreateJobObjectW(None, None)
        if not handle:
            logger.warning("CreateJobObject failed: %s", _last_error())
            return
        info = _ExtendedLimitInformation()
        info.BasicLimitInformation.LimitFlags = _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not kernel32.SetInformationJobObject(
            handle,
            _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
            ctypes.byref(info),
            ctypes.sizeof(info),
        ):
            logger.warning("SetInformationJobObject failed: %s", _last_error())
            kernel32.CloseHandle(handle)
            return
        self._handle = handle

    @property
    def active(self) -> bool:
        return self._handle is not None

    def assign(self, process_handle: int) -> bool:
        """Put a process, and every process it starts from now on, in the job."""
        if self._handle is None:
            return False
        if not _kernel32().AssignProcessToJobObject(self._handle, process_handle):
            logger.warning("AssignProcessToJobObject failed: %s", _last_error())
            return False
        return True

    def assign_pid(self, pid: int) -> bool:
        """Like ``assign``, for a process known only by its pid."""
        if self._handle is None:
            return False
        kernel32 = _kernel32()
        process = kernel32.OpenProcess(
            _PROCESS_SET_QUOTA | _PROCESS_TERMINATE, False, pid
        )
        if not process:
            logger.warning("OpenProcess(%s) failed: %s", pid, _last_error())
            return False
        try:
            return self.assign(process)
        finally:
            kernel32.CloseHandle(process)

    def pids(self) -> list[int] | None:
        """Return every pid currently in the job, or ``None`` if unavailable."""
        if self._handle is None:
            return None
        info = _BasicProcessIdList()
        if not _kernel32().QueryInformationJobObject(
            self._handle,
            _JOB_OBJECT_BASIC_PROCESS_ID_LIST,
            ctypes.byref(info),
            ctypes.sizeof(info),
            None,
        ):
            return None
        return [
            int(info.ProcessIdList[i]) for i in range(info.NumberOfProcessIdsInList)
        ]

    def terminate(self) -> bool:
        """Kill every process in the job at once."""
        if self._handle is None:
            return False
        return bool(_kernel32().TerminateJobObject(self._handle, 1))

    def close(self) -> None:
        """Close the job, which kills every process still in it."""
        handle, self._handle = self._handle, None
        if handle is not None:
            _kernel32().CloseHandle(handle)

    def __del__(self) -> None:
        try:
            self.close()
        except Exception:
            pass
