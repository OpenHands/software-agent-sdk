"""Reap a spawned process tree on Windows with a kill-on-close Job Object."""

from __future__ import annotations

import ctypes
import functools
import sys
from ctypes import wintypes
from typing import ClassVar

from openhands.sdk.logger import get_logger


logger = get_logger(__name__)

_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
_JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9
_PROCESS_TERMINATE = 0x0001
_PROCESS_SET_QUOTA = 0x0100


class _BasicLimitInformation(ctypes.Structure):
    _fields_: ClassVar = [
        ("PerProcessUserTimeLimit", wintypes.LARGE_INTEGER),
        ("PerJobUserTimeLimit", wintypes.LARGE_INTEGER),
        ("LimitFlags", wintypes.DWORD),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", wintypes.DWORD),
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", wintypes.DWORD),
        ("SchedulingClass", wintypes.DWORD),
    ]


class _IoCounters(ctypes.Structure):
    _fields_: ClassVar = [
        ("ReadOperationCount", ctypes.c_ulonglong),
        ("WriteOperationCount", ctypes.c_ulonglong),
        ("OtherOperationCount", ctypes.c_ulonglong),
        ("ReadTransferCount", ctypes.c_ulonglong),
        ("WriteTransferCount", ctypes.c_ulonglong),
        ("OtherTransferCount", ctypes.c_ulonglong),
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


@functools.cache
def _kernel32() -> ctypes.CDLL:
    if sys.platform != "win32":
        raise OSError("Job Objects are Windows-only")
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateJobObjectW.restype = wintypes.HANDLE
    kernel32.CreateJobObjectW.argtypes = [wintypes.LPVOID, wintypes.LPCWSTR]
    kernel32.SetInformationJobObject.restype = wintypes.BOOL
    kernel32.SetInformationJobObject.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        wintypes.LPVOID,
        wintypes.DWORD,
    ]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.AssignProcessToJobObject.restype = wintypes.BOOL
    kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    return kernel32


def _checked(result: int | None, call: str) -> int:
    if not result:
        error = ctypes.get_last_error() if sys.platform == "win32" else 0
        raise OSError(error, f"{call} failed")
    return result


class ProcessTreeGuard:
    """Hold a process and its descendants in a Job Object that kills them on close."""

    __slots__ = ("_handle",)

    def __init__(self, handle: int) -> None:
        self._handle = handle

    @classmethod
    def for_process(cls, pid: int | None) -> ProcessTreeGuard | None:
        """Put pid in a kill-on-close job; None off Windows or on failure."""
        if sys.platform != "win32" or pid is None:
            return None
        try:
            kernel32 = _kernel32()
            job = _checked(kernel32.CreateJobObjectW(None, None), "CreateJobObjectW")
        except OSError as e:
            logger.debug("No job object for ACP pid %s: %s", pid, e)
            return None
        try:
            info = _ExtendedLimitInformation()
            info.BasicLimitInformation.LimitFlags = _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            _checked(
                kernel32.SetInformationJobObject(
                    job,
                    _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
                    ctypes.byref(info),
                    ctypes.sizeof(info),
                ),
                "SetInformationJobObject",
            )
            process = _checked(
                kernel32.OpenProcess(
                    _PROCESS_SET_QUOTA | _PROCESS_TERMINATE, False, pid
                ),
                "OpenProcess",
            )
            try:
                _checked(
                    kernel32.AssignProcessToJobObject(job, process),
                    "AssignProcessToJobObject",
                )
            finally:
                kernel32.CloseHandle(process)
        except OSError as e:
            kernel32.CloseHandle(job)
            logger.debug("No job object for ACP pid %s: %s", pid, e)
            return None
        return cls(job)

    def close(self) -> None:
        """Close the job, terminating every process still in it."""
        handle, self._handle = self._handle, 0
        if handle:
            _checked(_kernel32().CloseHandle(handle), "CloseHandle")
