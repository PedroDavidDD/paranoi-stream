"""The background player: one process per user that owns Engine + Player + the audio output, so the music keeps
playing after the TUI leaves.

It is started automatically (`gentle-stream daemon`, spawned by `client.ensure`) and never by hand. It listens on a
Unix domain socket in a private runtime dir (`$XDG_RUNTIME_DIR/gentle-stream`, default
`$XDG_CACHE_HOME/gentle-stream/run`, mode 0700) through `multiprocessing.connection`, authenticated with a random
key kept in a 0600 file. On Windows it is a named pipe and the dir is `%LOCALAPPDATA%/gentle-stream/run` (see
`platform_ipc`). Messages are JSON (never pickle), one request and one response per call:

    {"cmd": "state", "bands": 48}   -> {"ok": true, "state": {...}}   (spectrum included when bands > 0)
    {"cmd": "play" | "pause" | "toggle" | "next"}
    {"cmd": "set_volume", "volume": 0.5}
    {"cmd": "set_style", "style": {...Style.to_dict()...}}
    {"cmd": "stop"}                  -> {"ok": true}, then the process exits and every connection sees EOF
    anything else                    -> {"ok": false, "error": "..."}

An exclusive lock on `player.lock` (which holds the pid) keeps one player per user; the lock holder replaces a socket left
by a crashed player. Startup is reported to the spawner as one JSON line on `--ready-fd`: `{"ready": true}`,
`{"running": true}` (another player holds the lock) or `{"error": "...", "audio": bool}`.
"""
from __future__ import annotations

import argparse
import importlib
import json
import os
import secrets
import sys
import threading
from dataclasses import dataclass
from multiprocessing.connection import Listener
from pathlib import Path

from . import platform_ipc
from .platform_ipc import RuntimeDirError, check_private, runtime_dir

AUDIO_FACTORY_ENV = "GENTLE_STREAM_AUDIO_FACTORY"   # testing seam: "module:attr" replaces the output stream
MAX_BANDS = 512


@dataclass(frozen=True)
class Paths:
    dir: Path

    @property
    def sock(self) -> Path:
        return self.dir / "player.sock"

    @property
    def key(self) -> Path:
        return self.dir / "authkey"

    @property
    def lock(self) -> Path:
        return self.dir / "player.lock"

    @property
    def log(self) -> Path:
        return self.dir / "player.log"


def prepare() -> Paths:
    """The runtime dir, created private if missing."""
    path = runtime_dir()
    platform_ipc.make_private_dir(path)
    check_private(path)
    return Paths(path)


def authkey(paths: Paths) -> bytes:
    """The shared key, created once (0600, never replaced while it exists)."""
    try:
        fd = os.open(paths.key, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        return paths.key.read_bytes()
    key = secrets.token_bytes(32)
    with os.fdopen(fd, "wb") as f:
        f.write(key)
    return key


def _stream_factory():
    spec = os.environ.get(AUDIO_FACTORY_ENV)
    if not spec:
        return None
    module, _, attr = spec.partition(":")
    return getattr(importlib.import_module(module), attr)


def state(player, bands: int = 0) -> dict:
    now = player.now
    out = {
        "pid": os.getpid(),
        "playing": bool(player.playing),
        "volume": float(player.volume),
        "level": float(player.level),
        "backend": player.engine.backend,
        "now": {"style": now.style.to_dict(), "piece": now.piece, "bar": now.bar},
        "style": player.style.to_dict(),
    }
    if bands > 0:
        out["spectrum"] = [round(float(v), 4) for v in player.spectrum_levels(min(bands, MAX_BANDS))]
    return out


def handle(player, request) -> dict:
    """Run one request against the player; bad requests get an error answer, never an exception."""
    from .style import Style

    try:
        cmd = request["cmd"]
        if cmd == "state":
            return {"ok": True, "state": state(player, int(request.get("bands", 0)))}
        if cmd in ("play", "pause", "toggle", "next"):
            getattr(player, cmd)()
        elif cmd == "set_volume":
            player.set_volume(float(request["volume"]))
        elif cmd == "set_style":
            if not isinstance(request["style"], dict):
                raise TypeError("style must be an object")
            player.set_style(Style.from_dict(request["style"]))
        elif cmd == "stop":
            return {"ok": True}
        else:
            raise ValueError(f"unknown command {cmd!r}")
    except (KeyError, TypeError, ValueError) as e:
        return {"ok": False, "error": f"bad request: {e}"}
    return {"ok": True, "state": state(player)}


class Server:
    def __init__(self, player, listener: Listener):
        self.player, self.listener = player, listener
        self.stopping = threading.Event()

    def accept_forever(self) -> None:
        while not self.stopping.is_set():
            try:
                conn = self.listener.accept()
            except Exception:  # a client that fails authentication or hangs up early; the listener stays up
                if self.stopping.is_set():
                    return
                continue
            threading.Thread(target=self.serve, args=(conn,), daemon=True, name="gentle-stream-client").start()

    def serve(self, conn) -> None:
        with conn:
            while True:
                try:
                    raw = conn.recv_bytes()
                except (EOFError, OSError):
                    return
                try:
                    request = json.loads(raw)
                    answer = handle(self.player, request if isinstance(request, dict) else {})
                except ValueError:
                    request, answer = {}, {"ok": False, "error": "bad request: not JSON"}
                try:
                    conn.send_bytes(json.dumps(answer).encode())
                except OSError:
                    return
                if answer["ok"] and request.get("cmd") == "stop":
                    self.stopping.set()


def _reporter(fd: int | None):
    def report(message: dict) -> None:
        line = json.dumps(message) + "\n"
        if fd is None:
            if not message.get("ready"):
                sys.stderr.write(line)
            return
        try:
            os.write(fd, line.encode())
            if fd <= 2:   # our own stdout: it becomes the log, so nothing else ever takes its number
                os.dup2(2, fd)
            else:
                os.close(fd)
        except OSError:
            pass   # the spawner gave up waiting

    return report


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="gentle-stream daemon", description="internal: the background player")
    ap.add_argument("--ready-fd", type=int, help="pipe on which startup is reported as one JSON line")
    args = ap.parse_args(argv)
    report = _reporter(args.ready_fd)
    try:
        paths = prepare()
        lock = os.fdopen(os.open(paths.lock, os.O_RDWR | os.O_CREAT, 0o600), "r+")
    except (OSError, RuntimeDirError) as e:
        report({"error": str(e), "audio": False})
        return 1
    try:
        platform_ipc.lock_exclusive(lock)
    except BlockingIOError:
        report({"running": True})
        return 0
    lock.truncate(0)
    lock.write(str(os.getpid()))
    lock.flush()

    from .engine import Engine
    from .player import Player

    try:
        factory = _stream_factory()
        player = Player(Engine(), **({"stream_factory": factory} if factory else {}))
    except Exception as e:
        report({"error": f"cannot start the player: {e}", "audio": False})
        return 1
    try:
        player.start()
    except Exception as e:  # PortAudio missing, no output device, device busy...
        player.close()
        report({"error": str(e), "audio": True})
        return 1
    try:
        key = authkey(paths)
        listener = platform_ipc.listen(paths.sock, key)
    except OSError as e:
        player.close()
        report({"error": f"cannot listen on {paths.sock}: {e}", "audio": False})
        return 1

    server = Server(player, listener)
    platform_ipc.on_stop_signals(server.stopping.set)
    threading.Thread(target=server.accept_forever, daemon=True, name="gentle-stream-accept").start()
    report({"ready": True})
    while not server.stopping.wait(0.5):
        pass
    player.close()
    platform_ipc.close_listener(listener, paths.sock)
    return 0
