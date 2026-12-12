"""Win32 plumbing for the PowerShell terminal backend.

Two things the backend needs that ``subprocess`` does not provide on
Windows:

* **Console Ctrl+C delivery** — ``GenerateConsoleCtrlEvent`` only reaches
  processes attached to the *caller's* console, and ``CTRL_C_EVENT`` can
  only be broadcast, never targeted at a process group.  The shell runs on
  its own hidden console (``CREATE_NO_WINDOW``), so a short-lived helper
  process attaches to that console, ignores the event itself and broadcasts
  ``CTRL_C_EVENT`` there.  Only the shell and its descendants share that
  console, which makes this the Windows equivalent of ``killpg(SIGINT)``.
* **Process termination** without spawning a PowerShell/WMI query.

Everything here degrades gracefully: on failure the functions return
``False``/empty and the caller falls back to coarser behaviour.
"""

# Win32-only ctypes/subprocess attributes are missing from the non-Windows stubs.
# pyright: reportAttributeAccessIssue=false

from __future__ import annotations

import base64
import ctypes
import subprocess
import sys
from ctypes import wintypes

from openhands.sdk.logger import get_logger


logger = get_logger(__name__)

IS_WINDOWS = sys.platform == "win32"

# PowerShell is already required by the terminal backend. Unlike sys.executable,
# it remains an interpreter when the server is a PyInstaller executable.
CTRL_C_HELPER_SOURCE = """
$ErrorActionPreference = 'Stop'
Add-Type -TypeDefinition @'
using System;
using System.Runtime.InteropServices;
public static class ConsoleControl {
    [DllImport("kernel32.dll")]
    public static extern bool FreeConsole();
    [DllImport("kernel32.dll")]
    public static extern bool AttachConsole(uint pid);
    [DllImport("kernel32.dll")]
    public static extern bool SetConsoleCtrlHandler(IntPtr handler, bool ignore);
    [DllImport("kernel32.dll")]
    public static extern bool GenerateConsoleCtrlEvent(uint signal, uint group);
}
'@
[ConsoleControl]::FreeConsole() | Out-Null
if (-not [ConsoleControl]::AttachConsole($targetPid)) { exit 2 }
try {
    if (-not [ConsoleControl]::SetConsoleCtrlHandler([IntPtr]::Zero, $true)) {
        exit 3
    }
    if (-not [ConsoleControl]::GenerateConsoleCtrlEvent(0, 0)) { exit 4 }
} finally {
    [ConsoleControl]::FreeConsole() | Out-Null
}
exit 0
"""

if IS_WINDOWS:
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    _PROCESS_TERMINATE = 0x0001
    _TH32CS_SNAPPROCESS = 0x00000002
    _INVALID_HANDLE_VALUE = wintypes.HANDLE(-1).value

    class _PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [  # noqa: RUF012
            ("dwSize", wintypes.DWORD),
            ("cntUsage", wintypes.DWORD),
            ("th32ProcessID", wintypes.DWORD),
            ("th32DefaultHeapID", ctypes.POINTER(ctypes.c_ulong)),
            ("th32ModuleID", wintypes.DWORD),
            ("cntThreads", wintypes.DWORD),
            ("th32ParentProcessID", wintypes.DWORD),
            ("pcPriClassBase", ctypes.c_long),
            ("dwFlags", wintypes.DWORD),
            ("szExeFile", ctypes.c_wchar * 260),
        ]

    _kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    _kernel32.CloseHandle.restype = wintypes.BOOL
    _kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    _kernel32.OpenProcess.restype = wintypes.HANDLE
    _kernel32.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
    _kernel32.TerminateProcess.restype = wintypes.BOOL
    _kernel32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    _kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    _kernel32.Process32FirstW.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(_PROCESSENTRY32W),
    ]
    _kernel32.Process32FirstW.restype = wintypes.BOOL
    _kernel32.Process32NextW.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(_PROCESSENTRY32W),
    ]
    _kernel32.Process32NextW.restype = wintypes.BOOL


def terminate_pid(pid: int) -> bool:
    """TerminateProcess(pid).  Returns False if the process is gone or protected."""
    if not IS_WINDOWS:
        return False
    handle = _kernel32.OpenProcess(_PROCESS_TERMINATE, False, pid)
    if not handle:
        return False
    try:
        return bool(_kernel32.TerminateProcess(handle, 1))
    finally:
        _kernel32.CloseHandle(handle)


def snapshot_processes() -> list[tuple[int, int, str]]:
    """Return ``(pid, parent_pid, exe_name)`` for every process (Toolhelp32)."""
    if not IS_WINDOWS:
        return []
    snap = _kernel32.CreateToolhelp32Snapshot(_TH32CS_SNAPPROCESS, 0)
    if snap == _INVALID_HANDLE_VALUE or not snap:
        return []
    entries: list[tuple[int, int, str]] = []
    try:
        entry = _PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(_PROCESSENTRY32W)
        ok = _kernel32.Process32FirstW(snap, ctypes.byref(entry))
        while ok:
            entries.append(
                (
                    int(entry.th32ProcessID),
                    int(entry.th32ParentProcessID),
                    entry.szExeFile,
                )
            )
            ok = _kernel32.Process32NextW(snap, ctypes.byref(entry))
    finally:
        _kernel32.CloseHandle(snap)
    return entries


def descendant_pids(root_pid: int) -> list[int]:
    """Descendants of *root_pid* by parent-pid walk (fallback when no job)."""
    children: dict[int, list[int]] = {}
    for pid, ppid, _name in snapshot_processes():
        children.setdefault(ppid, []).append(pid)
    result: list[int] = []
    stack = [root_pid]
    seen = {root_pid}
    while stack:
        current = stack.pop()
        for child in children.get(current, []):
            if child not in seen:
                seen.add(child)
                result.append(child)
                stack.append(child)
    return result


def send_console_ctrl_c(
    pid: int, timeout: float = 5.0, *, shell_path: str = "powershell.exe"
) -> bool:
    """Broadcast CTRL_C_EVENT on the console that *pid* is attached to.

    Runs a tiny helper process (see :data:`CTRL_C_HELPER_SOURCE`).  Returns
    ``True`` when the event was generated.  A ``True`` result does not mean the
    target reacted: processes that were created with
    ``CREATE_NEW_PROCESS_GROUP`` or that ignore Ctrl+C will not.
    """
    if not IS_WINDOWS:
        return False
    source = f"$targetPid = {pid}\n" + CTRL_C_HELPER_SOURCE
    encoded = base64.b64encode(source.encode("utf-16le")).decode("ascii")
    startupinfo = subprocess.STARTUPINFO()
    startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    try:
        result = subprocess.run(
            [
                shell_path,
                "-NoLogo",
                "-NoProfile",
                "-NonInteractive",
                "-EncodedCommand",
                encoded,
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            timeout=timeout,
            check=False,
            startupinfo=startupinfo,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
    except (subprocess.TimeoutExpired, OSError) as exc:
        logger.debug("Ctrl+C helper failed to run: %s", exc)
        return False
    if result.returncode != 0:
        logger.debug(
            "Ctrl+C helper exited with %s: %s",
            result.returncode,
            result.stderr.decode("utf-8", "replace").strip(),
        )
        return False
    return True
