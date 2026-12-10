#!/usr/bin/env python3
"""
spotify_profiling.py — /profiling control for DJ Hermes (spotify-playlist-refresh v2.27).

Pause / resume Spotify song profiling: listening inside a pause window (or from
an ignored playlist) never shapes the 03:00 playlist refresh. Called by the
`/profiling` Discord slash command (Hermes user plugin `dj-profiling`, no agent
turn, no LLM) and usable over SSH:

  python3 ~/.hermes/scripts/spotify_profiling.py off 3h
  python3 ~/.hermes/scripts/spotify_profiling.py on
  python3 ~/.hermes/scripts/spotify_profiling.py status

Stdlib only — no Spotify token, network or PyYAML — so any python3 ≥ 3.10 runs
it. Prints one user-facing reply. Exit 0 = answered, 2 = usage error, 1 = failure
(the traceback goes to stderr; stdout still gets a one-line apology).
"""
import os
import sys
import traceback

SKILL_SRC = "/home/amh/.hermes/skills/media/spotify-playlist-refresh/spotify-refresh/src"
DB_PATH = "/home/amh/.hermes/skills/media/spotify-playlist-refresh/spotify-refresh/spotify.db"


def main() -> int:
    sys.path.insert(0, os.environ.get("SPOTIFY_SKILL_SRC", SKILL_SRC))
    import db, profiling_pause as profiling
    db.DB_PATH = os.environ.get("SPOTIFY_DB_PATH", DB_PATH)
    db.init_db()
    code, text = profiling.run(sys.argv[1:])
    print(text)
    return code


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as e:
        traceback.print_exc()
        print(f"⚠️ /profiling failed: {type(e).__name__}: {e}")
        sys.exit(1)
