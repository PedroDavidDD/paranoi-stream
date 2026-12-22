"""Looking at and ending processes by pid, on every system (`os.kill(pid, 0)` is Ctrl+C on Windows)."""
import os
import signal
import sys
import time

WINDOWS = sys.platform == "win32"


def _windows_alive(pid):
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32")
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    handle = kernel32.OpenProcess(0x00100000, False, pid)    # SYNCHRONIZE
    if not handle:
        return False
    try:
        return kernel32.WaitForSingleObject(handle, 0) == 0x102   # WAIT_TIMEOUT: it has not ended
    finally:
        kernel32.CloseHandle(handle)


def alive(pid):
    if WINDOWS:
        return _windows_alive(pid)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def kill(pid, timeout=5.0):
    """End it at once, with no chance to clean up, and wait until it is gone."""
    try:
        os.kill(pid, signal.SIGTERM if WINDOWS else signal.SIGKILL)   # SIGTERM is TerminateProcess on Windows
    except ProcessLookupError:
        return
    except PermissionError:
        if not WINDOWS:   # there it means that the process is already ending
            raise
    deadline = time.monotonic() + timeout
    while alive(pid):
        if time.monotonic() > deadline:
            raise AssertionError(f"process {pid} did not end")
        time.sleep(0.01)
