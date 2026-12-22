"""Mostly the Windows side of `platform_ipc`; test_daemon and test_bridge run the shared behaviour on every system."""
import os
import subprocess
import sys
import textwrap

import pytest

from gentle_stream import platform_ipc

from .processes import WINDOWS, alive, kill
from .test_daemon import runtime, wait_for  # noqa: F401  (runtime is a fixture)

windows_only = pytest.mark.skipif(not WINDOWS, reason="Windows only")


# ------------------------------------------------------------ the player's files, pipe and lock
@windows_only
def test_the_runtime_dir_is_under_local_app_data(monkeypatch, tmp_path):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setenv("XDG_RUNTIME_DIR", "C:/elsewhere")      # one player per user, whatever the shell exports
    assert platform_ipc.runtime_dir() == tmp_path / "gentle-stream" / "run"


@windows_only
def test_a_junction_is_refused_as_runtime_dir(tmp_path):
    import _winapi

    (tmp_path / "target").mkdir()
    _winapi.CreateJunction(str(tmp_path / "target"), str(tmp_path / "run"))
    with pytest.raises(platform_ipc.RuntimeDirError):
        platform_ipc.check_private(tmp_path / "run")
    platform_ipc.check_private(tmp_path / "target")


@windows_only
def test_the_pipe_name_is_random_and_disappears_with_the_player(runtime):
    from gentle_stream import client

    names = []
    for _ in range(2):
        player = client.ensure()
        names.append((runtime / "player.sock").read_text())
        assert names[-1].removeprefix("\\\\.\\pipe\\") in os.listdir(r"\\.\pipe")
        player.close()
        wait_for(lambda: not (runtime / "player.sock").exists())
        assert names[-1].removeprefix("\\\\.\\pipe\\") not in os.listdir(r"\\.\pipe")
    assert names[0] != names[1] and all(len(n) == len(platform_ipc.PIPE_PREFIX) + 32 for n in names)


@windows_only
@pytest.mark.parametrize("content", ["", "nonsense", platform_ipc.PIPE_PREFIX + "0" * 32])
def test_a_stale_pipe_name_is_replaced(runtime, content):
    from gentle_stream import client

    runtime.mkdir(parents=True)
    (runtime / "authkey").write_bytes(b"k" * 32)
    (runtime / "player.sock").write_text(content)
    with pytest.raises(client.NoPlayer):
        client.connect()
    assert client.ensure().playing


def test_the_lock_excludes_other_holders_and_leaves_the_pid_readable(tmp_path):
    path = tmp_path / "player.lock"
    path.write_text("1234")
    with open(path, "r+") as first, open(path, "r+") as second:
        platform_ipc.lock_exclusive(first)
        with pytest.raises(BlockingIOError):
            platform_ipc.lock_exclusive(second)
        assert path.read_text() == "1234" == first.read()
    with open(path, "r+") as third:
        platform_ipc.lock_exclusive(third)       # closing the file released it


@windows_only
def test_the_player_outlives_the_process_that_started_it_and_holds_none_of_its_output(runtime):
    from gentle_stream import client

    # capture_output waits for every holder of the pipes, so an inherited one would hang until the timeout
    result = subprocess.run([sys.executable, "-m", "gentle_stream", "ctl", "start", "--json"], timeout=40,
                            capture_output=True, encoding="utf-8")
    assert result.returncode == 0, result.stderr
    assert '"running": true' in result.stdout
    player = client.connect()
    assert player.playing and player.pid == int((runtime / "player.lock").read_text())
    player.close()


@windows_only
def test_a_player_that_dies_while_starting_is_reported(runtime, monkeypatch):
    from gentle_stream import client

    monkeypatch.setenv("GENTLE_STREAM_AUDIO_FACTORY", "tests.test_platform_ipc:die")
    with pytest.raises(client.PlayerError, match="stopped while starting"):
        client.ensure()


def die(**kw):
    os._exit(3)


# ------------------------------------------------------------ gentle-shell launchers
NPM_SHIM = """\
@ECHO off
GOTO start
:find_dp0
SET dp0=%~dp0
EXIT /b
:start
SETLOCAL
CALL :find_dp0
IF EXIST "%dp0%\\node.exe" (
  SET "_prog=%dp0%\\node.exe"
) ELSE (
  SET "_prog=node"
)
endLocal & goto #_undefined_# 2>NUL || title %COMSPEC% & "%_prog%"  "%dp0%\\pkg\\gentle-shell.mjs" %*
"""


def bundle(root, version="1.0.0"):
    """The layout and launcher the Gentle Shell installer writes."""
    node = root / "runtime" / "node" / "node.exe"
    node.parent.mkdir(parents=True)
    node.touch()
    for v in ("1.0.0", "2.0.0"):
        script = root / "versions" / v / "bin" / "gentle-shell.mjs"
        script.parent.mkdir(parents=True)
        script.touch()
    (root / "current").write_text(version + "\n")
    launcher = root / "bin" / "gentle-shell.cmd"
    launcher.parent.mkdir()
    launcher.write_text(textwrap.dedent("""\
        @echo off
        if not exist "%~dp0..\\versions\\%GENTLE_SHELL_CURRENT%\\bin\\gentle-shell.mjs" goto missing
        "%~dp0..\\runtime\\node\\node.exe" "%~dp0..\\versions\\%GENTLE_SHELL_CURRENT%\\bin\\gentle-shell.mjs" %*
        """))
    return launcher, node


@windows_only
def test_the_bundle_launcher_is_read_on_every_call_so_upgrades_apply(tmp_path, monkeypatch):
    launcher, node = bundle(tmp_path)
    script = tmp_path / "versions" / "1.0.0" / "bin" / "gentle-shell.mjs"
    assert platform_ipc.program_argv(str(launcher)) == [str(node), str(script)]
    (tmp_path / "current").write_text("2.0.0\n")
    monkeypatch.setenv("PATH", str(launcher.parent))
    argv = platform_ipc.program_argv("gentle-shell")           # and it is found by name
    assert argv[1] == str(tmp_path / "versions" / "2.0.0" / "bin" / "gentle-shell.mjs")


@windows_only
@pytest.mark.parametrize("version", ["..", "..\\..\\evil", "", "a b", "9.9.9"])
def test_a_bad_current_version_is_an_error(tmp_path, version):
    launcher, _ = bundle(tmp_path, version)
    with pytest.raises(OSError):
        platform_ipc.program_argv(str(launcher))


@windows_only
def test_an_npm_shim_is_understood(tmp_path):
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "gentle-shell.mjs").touch()
    (tmp_path / "node.exe").touch()
    (tmp_path / "gentle-shell").touch()                        # npm's shim for sh, never the one to run
    (tmp_path / "gentle-shell.cmd").write_text(NPM_SHIM)
    assert platform_ipc.program_argv(str(tmp_path / "gentle-shell")) == [
        str(tmp_path / "node.exe"), str(tmp_path / "pkg" / "gentle-shell.mjs")]


@windows_only
def test_a_batch_file_that_starts_no_node_script_is_refused(tmp_path):
    from gentle_stream.bridge import GentleShell, InterpretError
    from gentle_stream.style import Style

    (tmp_path / "gentle-shell.cmd").write_text("@echo off\necho pwned > pwned.txt\n")
    with pytest.raises(InterpretError, match="cannot run"):
        GentleShell(binary=str(tmp_path / "gentle-shell.cmd")).interpret("x", Style())


@windows_only
def test_the_working_directory_is_not_searched(tmp_path, monkeypatch):
    bundle(tmp_path)
    monkeypatch.chdir(tmp_path / "bin")
    monkeypatch.setenv("PATH", ".")
    with pytest.raises(FileNotFoundError):
        platform_ipc.program_argv("gentle-shell")


@windows_only
def test_a_normal_end_leaves_a_detached_service_running(tmp_path):
    code = textwrap.dedent("""\
        import subprocess, sys
        p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        print(p.pid)
        """)
    base = getattr(sys, "_base_executable", sys.executable)    # not the venv launcher, which ends its child
    proc = platform_ipc.ProcessTree([base, "-c", code], stdout=subprocess.PIPE, text=True)
    service = int(proc.communicate(timeout=20)[0])
    del proc
    try:
        assert alive(service)
    finally:
        kill(service)


# ------------------------------------------------------------ output
@windows_only
def test_redirected_output_is_utf8():
    code = "from gentle_stream.platform_ipc import use_utf8_output; use_utf8_output(); print('夜 ↑')"
    env = {k: v for k, v in os.environ.items() if k not in ("PYTHONUTF8", "PYTHONIOENCODING")}
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, env=env, timeout=30).stdout
    assert out.decode("utf-8").strip() == "夜 ↑"
