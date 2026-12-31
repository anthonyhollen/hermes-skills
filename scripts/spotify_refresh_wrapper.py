#!/usr/bin/env python3
"""
Spotify refresh wrapper — runs in no_agent cron context.

Gets a fresh access token from Hermes Agent's auth layer, writes it into
~/.hermes/auth.json *atomically*, runs refresher.refresh_playlist(), then
delivers an HONEST result. After a successful refresh daily_post.py posts the
card and its thread itself and stdout starts with [SILENT] (the scheduler then
delivers nothing). If the card doesn't go out, stdout is the plain "Hot Hits
Updated!" banner, which the scheduler delivers as the Discord message body. The
banner / card is posted ONLY when the refresh actually succeeded; on a handled
error or a crash it posts a clear failure line and writes the detail to stderr —
never a raw traceback, never a false success.
"""
import contextlib, sys, os, json, threading, time, traceback
from datetime import datetime, timezone, timedelta

HERMES_AGENT = "/home/amh/.hermes/hermes-agent"
SKILL_SRC    = "/home/amh/.hermes/skills/media/spotify-playlist-refresh/spotify-refresh/src"
DB_PATH      = "/home/amh/.hermes/skills/media/spotify-playlist-refresh/spotify-refresh/spotify.db"
AUTH_PATH    = os.path.expanduser("~/.hermes/auth.json")
PLAYLIST_URL = "https://open.spotify.com/playlist/4y4Fd7Pg52Ubi0zqJBNJnm?si=366cda192f024791"
# the gateway kills the script at 600 s: the card must be out (or given up) before this
RUN_LIMIT_S = 585
CARD_BUDGET_S = 45


def _auth_lock():
    """Hermes' cross-process auth.json lock (a no-op if this build lacks it)."""
    try:
        from hermes_cli.auth import _auth_store_lock
        return _auth_store_lock()
    except Exception:
        import contextlib
        return contextlib.nullcontext()


def _update_auth_token(access_token):
    """Atomically write the fresh Spotify token into auth.json (temp + fsync +
    os.replace) so a crash mid-write can't corrupt the shared auth.json that
    every provider reads."""
    # Under Hermes' cross-process auth lock: the resident playback sampler
    # refreshes the Spotify token under it, and an unlocked read-modify-write
    # here could revert a just-rotated refresh token. Hermes' resolver has
    # already saved this token, so if the lock can't be had the rewrite is
    # skipped rather than failing the poll / refresh.
    lock = _auth_lock()
    try:
        lock.__enter__()
    except Exception as e:
        print(f"auth.json lock unavailable ({type(e).__name__}: {e}); "
              f"token already saved by Hermes — skipping the rewrite", file=sys.stderr)
        return
    try:
        try:
            with open(AUTH_PATH) as f:
                auth_data = json.load(f)
        except Exception as e:
            # Do NOT fall back to {}: rewriting a spotify-only file would atomically
            # wipe every other provider's credentials. Abort and leave auth.json as-is.
            raise RuntimeError(f"refusing to rewrite unreadable auth.json: {e}")
        providers = auth_data.get("providers", {}) or {}
        sp = providers.get("spotify", {}) or {}
        sp["access_token"] = access_token
        sp["expires_at"] = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
        providers["spotify"] = sp
        auth_data["providers"] = providers
        tmp = AUTH_PATH + ".tmp"
        with open(tmp, "w") as f:
            json.dump(auth_data, f, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, AUTH_PATH)
    finally:
        lock.__exit__(None, None, None)


def _banner(result):
    """(the plain message, its warning lines). The card shows the warnings too."""
    msg = "## 🎵 DJ Hermes - Hot Hits Updated!\n\n🔗 " + PLAYLIST_URL
    notes = []

    def note(text):
        nonlocal msg
        notes.append(text)
        msg += "\n\n" + text

    n, target = result.get("tracks"), result.get("target")
    if isinstance(n, int) and isinstance(target, int) and n < target:
        note(f"⚠️ {n}/{target} tracks — not enough eligible tracks to fill the playlist")
    # v2.26 rotation: throwbacks and how much changed since yesterday
    tb, changed = result.get("throwbacks"), result.get("changed")
    parts = []
    if isinstance(tb, int) and tb > 0 and not result.get("inactive"):
        names = [x for x in (result.get("throwback_names") or []) if x]
        parts.append(f"{tb} throwback{'s' if tb != 1 else ''}"
                     + (f" ({', '.join(names)}{', …' if tb > len(names) else ''})" if names else ""))
    if isinstance(changed, int) and isinstance(n, int):
        parts.append(f"{changed}/{n} new since yesterday")
    if parts:
        msg += "\n\n🔁 " + " · ".join(parts)
    retired = [x for x in (result.get("newly_retired") or []) if x]
    if retired:
        k = result.get("retire_skip_days")
        note(f"💤 Retired after skips on {k if isinstance(k, int) else 'several'} different days: "
             f"{', '.join(retired[:3])}"
             + (f" (+{len(retired) - 3} more)" if len(retired) > 3 else "")
             + " — play one to the end to bring it back.")
    try:                         # v2.28: an auto-tune step applied since last night's report
        import tuner, db as _db
        if tuner.load_config()["mode"] != "auto":
            raise RuntimeError("not auto")      # nothing was applied
        with _db.get_conn() as conn:
            rows = conn.execute("SELECT lever, old_value, new_value FROM tuner_log WHERE applied=1 AND "
                                "reverted_at IS NULL AND at_ms > ?",
                                (int(datetime.now(timezone.utc).timestamp() * 1000) - 6 * 3600 * 1000,)).fetchall()
        for lever, old, new in rows:
            note(f"🔧 Auto-tune: {tuner._NAMES.get(lever, lever)} {old} → {new} (see last night's report)")
    except Exception:
        pass
    # v2.34: result["llm_note"] (DeepSeek / new-song counts) is not posted — the user
    # couldn't match it to the card. run_log keeps it; the 23:30 report flags failures.
    try:                         # v2.30 the greyed-out check could not run
        import playability
        line = playability.banner_line(result.get("playability"))
        if line:
            note(line)
    except Exception:
        pass
    prof = result.get("profiling") or {}
    try:                         # v2.27 profiling pause (never costs the banner)
        import profiling_pause as profiling
        line = profiling.banner_line(prof)
        if line:
            note(line)
        hidden = profiling.inactive_text(prof, result.get("taste_anchor_ms")) if result.get("inactive") else ""
    except Exception:
        hidden = ""
    if result.get("inactive") and hidden:
        extra = result.get("history_fill") or 0
        note(hidden + (f" ({extra} topped up from your likes history)" if extra else ""))
    elif result.get("inactive"):   # v2.25: no play in the whole scoring window
        t = result.get("taste_anchor_ms")
        when = ""
        if isinstance(t, int):
            sgt = timezone(timedelta(hours=8))
            when = " since " + datetime.fromtimestamp(t / 1000, sgt).strftime("%-d %b")
        extra = result.get("history_fill") or 0
        note(f"ℹ️ No listening{when} — playlist built from your last known "
             f"favourites, no new music"
             + (f" ({extra} topped up from your likes history)" if extra else "") + ".")
    return msg, notes


def _post_card(result, notes, budget_s):
    """daily_post.deliver() under a wall-clock limit → its line, or None. Socket
    timeouts cover neither DNS nor a host with several addresses, and the banner
    must still be printed before the gateway kills the script."""
    done = {}

    def work():
        try:
            import daily_post
            done["posted"] = daily_post.deliver(result, notes, budget_s)
        except Exception:
            traceback.print_exc()

    worker = threading.Thread(target=work, daemon=True)
    worker.start()
    worker.join(max(0.0, budget_s) + 2)
    if worker.is_alive():
        print("daily post: still sending at the time limit", file=sys.stderr)
    return done.get("posted")


def main():
    started = time.monotonic()
    sys.path.insert(0, HERMES_AGENT)
    # PyYAML from the scripts venv (pure-python; importable on any interpreter).
    _YAML_SP = os.path.expanduser("~/.hermes/scripts/.venv-scripts/lib/python3.11/site-packages")
    if _YAML_SP not in sys.path:
        sys.path.append(_YAML_SP)
    try:
        from hermes_cli.auth import resolve_spotify_runtime_credentials
    except ImportError:  # v0.22.0+: moved to the spotify plugin
        sys.path.insert(0, os.path.expanduser('~/.hermes/plugins/spotify'))
        from spotify_auth import resolve_runtime_credentials as resolve_spotify_runtime_credentials
    sys.path.insert(0, SKILL_SRC)
    try:
        from token_refresh import refresh_with_retry  # v2.26.1: retries network failures only
    except ImportError:  # helper not deployed: one attempt, as before
        def refresh_with_retry(resolve, **kw):
            return resolve(**kw)
    creds = refresh_with_retry(resolve_spotify_runtime_credentials, force_refresh=True)
    _update_auth_token(creds["access_token"])

    import db, refresher
    db.DB_PATH = DB_PATH
    db.init_db()
    result = refresher.refresh_playlist()

    status = result.get("status") if isinstance(result, dict) else None
    if status == "ok":
        banner, notes = _banner(result)
        # v2.31: the card + thread (stdout must stay clean for [SILENT])
        with contextlib.redirect_stdout(sys.stderr):
            posted = _post_card(result, notes, min(CARD_BUDGET_S, RUN_LIMIT_S - (time.monotonic() - started)))
        if posted:
            print("[SILENT]\n" + posted)
        else:
            print(banner)
        return 0
    # Ran to completion but the refresh reported a problem (e.g. composer_empty).
    reason = result.get("reason", "unknown") if isinstance(result, dict) else result
    print(f"## ⚠️ DJ Hermes - playlist refresh did not complete (reason: {reason})")
    return 0  # exit 0 so this honest line is delivered as the message body


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as e:
        # Keep the raw traceback OUT of the delivered message: log it to stderr
        # (captured in the cron run log) and post a single clean failure line.
        traceback.print_exc()
        print(f"## ⚠️ DJ Hermes - playlist refresh failed: {type(e).__name__}: {e}")
        sys.exit(1)
