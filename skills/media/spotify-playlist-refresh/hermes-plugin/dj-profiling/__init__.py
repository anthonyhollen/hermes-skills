"""dj-profiling — the /profiling slash command (spotify-playlist-refresh 2.27).

Pause / resume Spotify song profiling for DJ Hermes with zero LLM tokens: the
handler runs ~/.hermes/scripts/spotify_profiling.py (stdlib only, no network)
in a subprocess and returns its one-line reply. Hermes mirrors plugin commands
into Discord's slash picker; `args_hint` gives the command an argument box.

Source of truth: ~/.hermes/skills/media/spotify-playlist-refresh/hermes-plugin/
dj-profiling/ (git: hermes-skills). Installed by copying that directory to
~/.hermes/plugins/dj-profiling/ and listing it in config.yaml plugins.enabled;
a gateway restart loads it.
"""

from __future__ import annotations

import os
import subprocess

SCRIPT = os.path.expanduser("~/.hermes/scripts/spotify_profiling.py")
PYTHON = "/usr/bin/python3"           # system 3.11: stable across Hermes env rebuilds (stdlib only)
TIMEOUT_S = 25                        # SQLite busy wait is 30 s; a refresh holds the DB for seconds at most
MAX_ARGS = 300

ARGS_HINT = "off [3h | until 21:00] [since 30m] · on · status · log · undo · ignore <playlist link>"


def profiling_command(raw_args: str, platform: str = "") -> str:
    """Sync on purpose: the gateway runs sync handlers in an executor, off the event loop."""
    args = (raw_args or "").strip()[:MAX_ARGS]
    argv = [PYTHON, SCRIPT, f"--origin={platform or 'chat'}"] + (args.split() if args else ["status"])
    env = {"PATH": "/usr/bin:/bin", "HOME": os.path.expanduser("~"), "LANG": "C.UTF-8",
           "PYTHONIOENCODING": "utf-8"}   # no gateway secrets in the child
    for k in ("SPOTIFY_DB_PATH", "SPOTIFY_SKILL_SRC"):   # test overrides only (unset in the gateway)
        if os.environ.get(k):
            env[k] = os.environ[k]
    try:
        proc = subprocess.run(argv, capture_output=True, text=True, timeout=TIMEOUT_S, env=env)
    except subprocess.TimeoutExpired:
        return "⚠️ /profiling timed out (the Spotify database is busy) — try again in a minute."
    except OSError as e:
        return f"⚠️ /profiling couldn't start: {e}"
    out = (proc.stdout or "").strip()
    if out:
        return out
    err = (proc.stderr or "").strip().splitlines()
    return f"⚠️ /profiling failed (exit {proc.returncode}): {err[-1] if err else 'no output'}"


def register(ctx) -> None:
    ctx.register_command(
        "profiling", handler=profiling_command,
        description="DJ Hermes: pause / resume Spotify song profiling (no LLM)",
        args_hint=ARGS_HINT)


__all__ = ["register"]
