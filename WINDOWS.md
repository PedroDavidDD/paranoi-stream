# gentle-stream on native Windows

This branch (`windows-native`) runs gentle-stream on Windows 10 and 11 without WSL. On macOS and Linux it works as
before. gentle-stream is by Alan Buscaglia (Gentleman Programming), MIT licensed; see [LICENSE](LICENSE).

## Install

You need [uv](https://docs.astral.sh/uv/) and, to describe moods, Gentle Shell with a signed-in model provider.
From this folder, in PowerShell:

```powershell
uv tool install --python 3.13 --compile-bytecode .
gentle-stream
```

`gentle-stream.exe` goes to `%USERPROFILE%\.local\bin`. If the terminal does not find it, run `uv tool update-shell`
and open a new one.

## Use

```powershell
gentle-stream                       # the TUI; it starts playing right away
gentle-stream ctl status --json     # start, play, pause, toggle, next, stop, status, volume 0-100, mood "text"
gentle-stream ctl volume 30
gentle-stream ctl stop
```

`b` leaves the TUI with the music playing, and closing the terminal does not stop it. `q` or `ctl stop` does.

`--gentle-shell PATH` accepts the `.cmd` launcher. gentle-stream reads which Node.js and script it starts and runs
them directly, so your words never go through `cmd.exe` and Gentle Shell upgrades need no change here.

| What | Where |
| :--- | :--- |
| Player files and `player.log` | `%LOCALAPPDATA%\gentle-stream\run` |
| Saved prompts | `%USERPROFILE%\.config\gentle-stream\presets.json` |
| Optional soundfont | `%USERPROFILE%\.cache\gentle-stream` |

Not available: Gentle Shell's `/gentle:music` command and the music button of its desktop app refuse to run on
native Windows, whatever is installed. Use a terminal.

## Update from upstream

```powershell
gentle-stream ctl stop
git fetch upstream
git merge upstream/main
uv run pytest
uv tool install --python 3.13 --compile-bytecode --reinstall .
```

System differences are all in [`platform_ipc.py`](src/gentle_stream/platform_ipc.py); that is where to look when a
merge touches the player or the Gentle Shell bridge. The `>10x real time` tests depend on the speed of the computer.

## Uninstall

```powershell
gentle-stream ctl stop
uv tool uninstall gentle-stream
Remove-Item -Recurse "$env:LOCALAPPDATA\gentle-stream"
```

Delete `%USERPROFILE%\.config\gentle-stream` too if you do not want to keep your saved prompts.
