"""Everything that depends on the operating system: where the player's private files live, the local endpoint it
listens on, its one-per-user lock, how it is started detached, and how Gentle Shell and its children are run.

                      macOS and Linux                           Windows
    runtime dir       $XDG_RUNTIME_DIR or the cache, 0700       %LOCALAPPDATA%/gentle-stream/run, inherited ACL
    endpoint          Unix domain socket at player.sock         named pipe, random per player, named in that file
    lock              flock                                     msvcrt.locking on one byte far past the pid
    startup report    inherited pipe (pass_fds) and select      the player's stdout
    process tree      process group                             job object

The rest of the package calls these functions and never asks which system it runs on.
"""
from __future__ import annotations

import os
import queue
import re
import secrets
import select
import shutil
import signal
import stat
import subprocess
import sys
import threading
import time
import weakref
from multiprocessing.connection import Client, Listener
from pathlib import Path

WINDOWS = sys.platform == "win32"

PIPE_PREFIX = r"\\.\pipe\gentle-stream-"
LOCK_OFFSET = 1 << 30          # a locked byte is unreadable on Windows: keep it away from the pid
CREATE_SUSPENDED = 0x00000004  # not exported by subprocess
SCRIPT_SUFFIXES = (".mjs", ".cjs", ".js")


class RuntimeDirError(Exception):
    """The runtime dir is not private to this user."""


# ------------------------------------------------------------ private files
def runtime_dir() -> Path:
    if WINDOWS:   # one fixed place, so every shell and desktop app of this user finds the same player
        base = os.environ.get("LOCALAPPDATA")
        return (Path(base) if base else Path.home() / "AppData" / "Local") / "gentle-stream" / "run"
    if base := os.environ.get("XDG_RUNTIME_DIR"):
        return Path(base) / "gentle-stream"
    return Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "gentle-stream" / "run"


def make_private_dir(path: Path) -> None:
    if WINDOWS:
        # Without a mode: %LOCALAPPDATA% already grants only this user, SYSTEM and Administrators, by inheritance.
        # 0o700 would grant the *owner*, which is the Administrators group when an elevated terminal creates it.
        path.mkdir(parents=True, exist_ok=True)
        return
    path.mkdir(mode=0o700, parents=True, exist_ok=True)


def check_private(path: Path) -> None:
    """Refuse a runtime dir owned by someone else; tighten one that is group or world accessible."""
    st = path.lstat()
    if WINDOWS:
        if not stat.S_ISDIR(st.st_mode) or st.st_reparse_tag:   # a junction could lead anywhere
            raise RuntimeDirError(f"{path} is not a plain directory")
        return
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid():
        raise RuntimeDirError(f"{path} is not a directory owned by this user")
    if stat.S_IMODE(st.st_mode) != 0o700:
        os.chmod(path, 0o700)


def lock_exclusive(file) -> None:
    """Take the lock for as long as `file` stays open; raises BlockingIOError when another process has it."""
    if WINDOWS:
        import msvcrt

        os.lseek(file.fileno(), LOCK_OFFSET, os.SEEK_SET)
        try:
            msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
        except PermissionError:
            raise BlockingIOError("the lock is taken") from None
        finally:
            os.lseek(file.fileno(), 0, os.SEEK_SET)
        return
    import fcntl

    fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)


# ------------------------------------------------------------ endpoint
def listen(endpoint: Path, key: bytes) -> Listener:
    """Listen for clients. The caller holds the lock, so an endpoint that already exists is a crashed player's."""
    if WINDOWS:
        address = PIPE_PREFIX + secrets.token_hex(16)
        listener = Listener(address, family="AF_PIPE", authkey=key)
        endpoint.write_text(address, encoding="ascii")
        return listener
    if endpoint.is_socket() or endpoint.exists():
        endpoint.unlink()
    return Listener(str(endpoint), family="AF_UNIX", authkey=key)


def close_listener(listener: Listener, endpoint: Path) -> None:
    listener.close()   # also removes a socket file
    if not WINDOWS:
        return
    try:
        endpoint.unlink(missing_ok=True)
    except PermissionError:
        pass   # a client is reading it; the pipe it names is gone, which is what counts


def connect(endpoint: Path, key: bytes):
    """Raises FileNotFoundError or ConnectionRefusedError when nobody listens."""
    if not WINDOWS:
        return Client(str(endpoint), family="AF_UNIX", authkey=key)
    address = endpoint.read_text(encoding="ascii", errors="replace")
    if not address.startswith(PIPE_PREFIX):
        raise FileNotFoundError(f"{endpoint} names no pipe")
    try:
        return Client(address, family="AF_PIPE", authkey=key)
    except BrokenPipeError:   # it stopped while we were connecting
        raise ConnectionRefusedError("the player stopped") from None


# ------------------------------------------------------------ the background player
def on_stop_signals(stop) -> None:
    """Call `stop()` when the system asks the player to end; a closing terminal never ends it."""
    asked = (signal.SIGTERM, signal.SIGINT, signal.SIGBREAK) if WINDOWS else (signal.SIGTERM, signal.SIGINT)
    for sig in asked:
        signal.signal(sig, lambda *_: stop())
    if not WINDOWS:
        signal.signal(signal.SIGHUP, signal.SIG_IGN)


def start_player(log_path: Path, deadline: float) -> bytes:
    """Start `gentle-stream daemon` detached from this terminal and return the line it reports.

    Raises TimeoutError when it reports nothing in time and EOFError when it ends without a report.
    """
    if WINDOWS:
        return _start_player_windows(log_path, deadline)
    r, w = os.pipe()
    try:
        with open(log_path, "ab") as log:
            proc = subprocess.Popen([sys.executable, "-m", "gentle_stream", "daemon", "--ready-fd", str(w)],
                                    pass_fds=(w,), start_new_session=True, cwd="/", stdin=subprocess.DEVNULL,
                                    stdout=log, stderr=log)
    finally:
        os.close(w)
    threading.Thread(target=proc.wait, daemon=True).start()   # reap it if it ends while we still run
    try:
        line = b""
        while not line.endswith(b"\n"):
            left = deadline - time.monotonic()
            if left <= 0 or not select.select([r], [], [], left)[0]:
                raise TimeoutError
            chunk = os.read(r, 4096)
            if not chunk:
                raise EOFError
            line += chunk
        return line
    finally:
        os.close(r)


def _start_player_windows(log_path: Path, deadline: float) -> bytes:
    """The player reports on its stdout, the one pipe that also reaches it through a virtual environment's
    python.exe (a launcher that starts the real interpreter).

    CREATE_NO_WINDOW rather than DETACHED_PROCESS: the player gets a hidden console of its own, which that real
    interpreter inherits, so no window appears and closing the terminal does not reach it.
    """
    # -P: never import from the working dir
    command = [sys.executable, "-P", "-m", "gentle_stream", "daemon", "--ready-fd", "1"]
    flags = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP

    def popen(creationflags: int, log) -> subprocess.Popen:
        return subprocess.Popen(command, creationflags=creationflags, cwd=Path.home(), stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=log)

    with open(log_path, "ab") as log:
        try:   # some terminals and editors end every process of their job when they close
            proc = popen(flags | subprocess.CREATE_BREAKAWAY_FROM_JOB, log)
        except PermissionError:   # the job does not let its processes leave
            proc = popen(flags, log)

    lines: queue.Queue[bytes] = queue.Queue()

    def read_report() -> None:   # these pipes cannot be polled with a timeout
        with proc.stdout:
            lines.put(proc.stdout.readline())

    threading.Thread(target=read_report, daemon=True).start()
    try:
        line = lines.get(timeout=max(0.0, deadline - time.monotonic()))
    except queue.Empty:
        raise TimeoutError from None
    if not line.endswith(b"\n"):
        raise EOFError
    return line


# ------------------------------------------------------------ Gentle Shell
def program_argv(binary: str) -> list[str]:
    """The arguments that start `binary`; raises FileNotFoundError when it is not there.

    Windows installs gentle-shell as a `.cmd` launcher. Running it would hand our arguments, the listener's own
    words among them, to cmd.exe, which interprets `&`, `|`, `%` and quotes inside them. The launcher only picks a
    Node.js and a script, so they are read from it and started directly, on every call: an upgrade changes them.
    """
    if not WINDOWS:
        return [binary]
    path = _find_program(binary)
    if path.suffix.lower() in (".cmd", ".bat"):
        return _node_argv(path)
    return [str(path)]


def _find_program(binary: str) -> Path:
    """Like `shutil.which`, which would also run a program that happens to lie in the working directory."""
    if os.path.dirname(binary):
        candidates = [binary]
    else:
        candidates = [os.path.join(d, binary) for d in os.environ.get("PATH", "").split(os.pathsep)
                      if os.path.isabs(d)]
    for candidate in candidates:
        if found := shutil.which(candidate):
            return Path(found).absolute()
    raise FileNotFoundError(binary)


def _node_argv(launcher: Path) -> list[str]:
    """[node.exe, script] of a Node.js `.cmd` launcher: Gentle Shell's bundle, npm's or pnpm's."""
    folder = f"{launcher.parent}{os.sep}"
    variables = {"%~dp0": folder, "%dp0%": folder}
    current = launcher.parent.parent / "current"   # the bundle names its active version there
    if current.is_file():
        version = current.read_text(encoding="utf-8").partition("\n")[0].strip()
        if re.fullmatch(r"[\w.+-]+", version) and version.strip("."):
            variables["%GENTLE_SHELL_CURRENT%"] = version

    def expand(token: str) -> str:
        for name, value in variables.items():
            token = token.replace(name, value)
        return token

    for line in launcher.read_text(encoding="utf-8", errors="replace").splitlines():
        if "%*" not in line:
            continue
        tokens = [os.path.normpath(expand(t)) for t in re.findall(r'"([^"]*)"', line)]
        files = [t for t in tokens if os.path.isfile(t)]
        script = next((t for t in files if t.lower().endswith(SCRIPT_SUFFIXES)), None)
        if script is None:
            continue
        node = next((t for t in files if os.path.basename(t).lower() == "node.exe"), None)
        beside = launcher.parent / "node.exe"
        if node is None:
            node = str(beside if beside.is_file() else _find_program("node.exe"))
        return [node, script]
    raise OSError(f"{launcher} is not a launcher gentle-stream understands")


class ProcessTree(subprocess.Popen):
    """A child process that can be ended together with everything it started."""

    def __init__(self, argv: list[str], **kw):
        if not WINDOWS:
            super().__init__(argv, start_new_session=True, **kw)
            return
        self._job = _Job()
        # suspended until it is in the job, so nothing it starts can be missed
        super().__init__(argv, creationflags=subprocess.CREATE_NO_WINDOW | CREATE_SUSPENDED, **kw)
        try:
            self._job.adopt(int(self._handle))
        except OSError:
            self.kill()
            raise

    def kill_tree(self) -> None:
        if WINDOWS:
            self._job.terminate()
            return
        try:
            os.killpg(self.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass


class _Job:
    """A Windows job object. Closing it ends nothing: a service that Gentle Shell leaves running on purpose
    survives a normal call; only `terminate` takes the whole tree down."""

    def __init__(self):
        import ctypes
        from ctypes import wintypes

        self._ctypes = ctypes
        self._kernel32 = k = ctypes.WinDLL("kernel32", use_last_error=True)
        k.CreateJobObjectW.argtypes, k.CreateJobObjectW.restype = [wintypes.LPVOID, wintypes.LPCWSTR], wintypes.HANDLE
        k.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        k.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
        k.CloseHandle.argtypes = [wintypes.HANDLE]
        self._resume = ctypes.WinDLL("ntdll").NtResumeProcess
        self._resume.argtypes = [wintypes.HANDLE]
        self._handle = k.CreateJobObjectW(None, None)
        if not self._handle:
            raise ctypes.WinError(ctypes.get_last_error())
        weakref.finalize(self, k.CloseHandle, self._handle)

    def adopt(self, process: int) -> None:
        """Take in a suspended process and let it run."""
        if not self._kernel32.AssignProcessToJobObject(self._handle, process):
            raise self._ctypes.WinError(self._ctypes.get_last_error())
        if self._resume(process) < 0:
            raise OSError("the process could not be resumed")

    def terminate(self) -> None:
        self._kernel32.TerminateJobObject(self._handle, 1)


# ------------------------------------------------------------ output
def use_utf8_output() -> None:
    """Redirected output is UTF-8 on every system: programs read `ctl --json`, and titles use any language.
    Windows would encode it with the legacy code page and fail on what that lacks."""
    if not WINDOWS:
        return
    for stream in (sys.stdout, sys.stderr):
        if stream is not None and hasattr(stream, "reconfigure") and not stream.isatty():
            stream.reconfigure(encoding="utf-8")
