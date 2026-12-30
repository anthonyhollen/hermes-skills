"""
refresher.py — Entry point: refresh_playlist()
Orchestrates: poll → score → compose → playlist replace.
Handles: error handling, run_log, affinity snapshot write + prune.
"""

import os, sys
from datetime import datetime, timezone, timedelta
import db, client, poller, scorer, composer

# Load config for snapshot retention_days and vacuum_weekday
_config = {}
_config_path = os.path.join(os.path.dirname(__file__), "..", "config.yaml")
if os.path.exists(_config_path):
    import yaml
    with open(_config_path) as f:
        _config = yaml.safe_load(f) or {}

# `or {}` at each level so a present-but-null block in config.yaml (valid YAML →
# None) can't AttributeError at import and take down the whole refresh cron.
_snapshot_cfg = (_config.get("scoring") or {}).get("snapshot") or {}
SNAPSHOT_RETENTION_DAYS = _snapshot_cfg.get("retention_days", 90)
VACUUM_WEEKDAY = _snapshot_cfg.get("vacuum_weekday", 6)  # Sunday=6

PLAYLIST_ID = "4y4Fd7Pg52Ubi0zqJBNJnm"

# ── public API ────────────────────────────────────────────────────────────────

# Stage budgets (seconds) — the gateway SIGKILLs a no_agent script at 600s
# (cron.script_timeout_seconds). The best-effort poll gets POLL_BUDGET_S (a long
# Retry-After on recently-played can't eat the compose budget); score + compose
# must finish inside COMPOSE_BUDGET_S; the logging-only snapshot GET gets
# SNAPSHOT_BUDGET_S; the playlist PUT then gets its own WRITE_BUDGET_S — so no
# earlier stage can starve the PUT; the greyed-out check after it (v2.30) gets
# VERIFY_BUDGET_S. Sum 540s leaves ~60s for the wrapper's token refresh, DB work
# and the weekly vacuum. The check's read after a replacement write has its own
# CONFIRM_BUDGET_S (a timed-out PUT must still be checked), so the check is cut
# short whenever it could otherwise end later than RUN_CEILING_S into the run.
POLL_BUDGET_S = 60
COMPOSE_BUDGET_S = 230
SNAPSHOT_BUDGET_S = 40
WRITE_BUDGET_S = 150
VERIFY_BUDGET_S = 60
CONFIRM_BUDGET_S = 45
RUN_CEILING_S = 540


def refresh_playlist():
    try:
        return _refresh_playlist()
    finally:
        client.set_deadline(None)  # don't leak the stage deadline to later callers


def _refresh_playlist():
    """
    Full daily refresh:
      1. Poll listening events (best-effort — a failed poll scores existing history)
      2. Compute affinity scores
      3. Compose the target-size playlist (config: playlist.target_size)
      4. Capture snapshot_id, PUT replacement, log result
    Every failure before the playlist write is recorded as an 'error' run_log row.
    """
    started_at = int(datetime.now(timezone.utc).timestamp() * 1000)
    try:
        client.set_deadline(POLL_BUDGET_S)
        token = client.get_token()

        # ── 1. Poll ─────────────────────────────────────────────────────────
        # Best-effort: the DB already holds the scoring window's history, so a
        # transient recently-played failure (5xx / timeout) should cost at most
        # the last few hours of plays, not the whole day's refresh. Auth
        # failures (401/403) still abort — the playlist PUT would fail too.
        try:
            poller.poll_listening_events()
        except Exception as e:
            if getattr(e, "status", None) in (401, 403) or not isinstance(e, poller.PollError):
                raise  # logged by the outer handler
            # (the poller already wrote its own 'error' poll row)
            print(f"⚠️  poll failed, scoring existing history: {e}", file=sys.stderr)

        # ── 2. Score ─────────────────────────────────────────────────────────
        client.set_deadline(COMPOSE_BUDGET_S)
        # Skip signals must reflect the latest sampler segments even when the
        # poll failed or returned nothing (best-effort; no API calls).
        try:
            import skip_signals
            skip_signals.rebuild_signals()
        except Exception as e:
            print(f"⚠️  skip-signal rebuild failed, using the last one: {e}", file=sys.stderr)
        # Away mode (v2.25): no play in the whole scoring window → anchor the
        # scoring clock at the last listening day, so the last known taste is
        # scored instead of an empty window. Active listeners are unchanged.
        anchor_ms, inactive = scorer.taste_anchor()
        scores, computed_at_ms = scorer.compute_affinity(now_ms=anchor_ms)
        # v2.26 rotation: loved songs are retired after repeated skips instead of
        # being banned by affinity; best-effort (a failure = v2.25.1 behaviour).
        lib, exempt, rot_changes = None, set(), {}
        try:
            import rotation
            if rotation.enabled():
                lib = rotation.library()
                exempt = rotation.ban_exempt_ids(lib)
        except Exception as e:
            print(f"⚠️  rotation library failed: {type(e).__name__}: {e}", file=sys.stderr)
        newly_blocked = scorer.update_blocklist(scores, exempt=exempt)
        if lib is not None:
            try:
                rotation.persist_verdicts()     # sampler verdicts outlive the 90-day signal rebuild
                rot_changes = rotation.update_retirements(lib)
            except Exception as e:
                print(f"⚠️  retirement update failed: {type(e).__name__}: {e}", file=sys.stderr)

        # ── 3. Compose ───────────────────────────────────────────────────────
        tracks = composer.compose_playlist(scores, dry_run=False, inactive=inactive, library=lib)
        llm_info = dict(getattr(composer, "LAST_INFO", None) or {})   # v2.19 DeepSeek slots (empty when off)
    except Exception as e:
        _log_error("refresh", started_at, f"failed before playlist write: {type(e).__name__}: {e}")
        raise

    if not tracks:
        _log_error("refresh", started_at, "composer returned 0 tracks")
        return {"status": "error", "reason": "composer_empty"}

    # ── 4. Replace playlist ──────────────────────────────────────────────────
    uris = [t["uri"] for t in tracks if t.get("uri")]
    if not uris:
        # Guard on uris, not just tracks: a composition whose tracks all lack a
        # uri would otherwise PUT {"uris": []} and wipe the playlist.
        _log_error("refresh", started_at, "no playable uris in composed tracks")
        return {"status": "error", "reason": "no_uris"}

    client.set_deadline(SNAPSHOT_BUDGET_S)
    snapshot_id = _get_snapshot_id(token)  # logging only; None on any failure
    client.set_deadline(WRITE_BUDGET_S)
    try:
        snapshot_after = _replace_tracks(token, uris)
    except Exception as e:
        _log_error("refresh", started_at, f"playlist replace failed: {e}")
        raise

    # The playlist IS updated from here on — nothing below may report failure.
    finished_at = int(datetime.now(timezone.utc).timestamp() * 1000)
    written = [t for t in tracks if t.get("uri")]     # what the PUT carried, in order
    prev = set()                    # the previous playlist, read before this run's version is stored
    try:
        import rotation
        prev = rotation.latest_version_tracks()
    except Exception as e:
        print(f"⚠️  change count failed: {e}", file=sys.stderr)
    # v2.18: remember the exact order written — skip inference maps plays to
    # playlist positions. Stored before the greyed-out check, so a run cut off in
    # there still leaves a record. Observability only: never fails the refresh.
    version_id = None
    try:
        version_id = db.save_playlist_version(_version_rows(written), applied_at=finished_at,
                                              snapshot_id=snapshot_after)
    except Exception as e:
        print(f"⚠️  playlist_version write failed (playlist already updated): {e}", file=sys.stderr)

    # v2.30: swap greyed-out songs for spares; `tracks` = what is on the playlist now
    tracks, playable = _check_playable(token, written, version_id, started_at)
    # v2.31: core / throwback songs come from track_cache without artist names;
    # the read-back above saw them
    named = _fill_artists(tracks, playable.pop("artists", None))
    swapped = [t["uri"] for t in tracks] != uris
    if swapped:
        uris = [t["uri"] for t in tracks]
        snapshot_after = playable.get("snapshot_id") or snapshot_after
        try:
            composer.recount(llm_info, tracks)
        except Exception as e:
            print(f"⚠️  section recount failed: {e}", file=sys.stderr)
    changed = sum(1 for u in uris if u.split(":")[-1] not in prev) if prev else None   # v2.26
    retired_names = []
    if rot_changes.get("retired"):
        try:
            cached = db.get_cached_tracks(rot_changes["retired"])
            retired_names = [cached.get(t, {}).get("name") or t for t in rot_changes["retired"]]
        except Exception:
            retired_names = list(rot_changes["retired"])
    # v2.27 profiling pause: the banner's ⏸ line (+ whether away mode came from hidden plays)
    prof = {}
    try:
        import profiling_pause as profiling
        prof = profiling.banner_info()
        if inactive:
            raw_last = db.get_last_event_ms()
            prof["inactive_hidden"] = bool(raw_last and raw_last > anchor_ms)
    except Exception as e:
        prof = {"error": f"{type(e).__name__}: {e}"}
        print(f"⚠️  profiling status failed: {e}", file=sys.stderr)
    detail = {
        "snapshot_id_before": snapshot_id,
        "snapshot_id_after": snapshot_after,
        "tracks_added": len(uris),
        "scores_computed": len(scores),
        "newly_blocked": newly_blocked,
        "inactive": inactive,
        "taste_anchor_ms": anchor_ms if inactive else None,
        "changed": changed,
        "ban_exempt_loved": len(exempt),
        "retired_new": rot_changes.get("retired", []),
        "retired_cleared": rot_changes.get("cleared", []),
        "profiling": prof,
        "playability": playable,
        "post_meta": _post_meta(tracks),
    }
    if llm_info:
        detail["llm"] = llm_info
    run_id = None
    try:
        run_id = db.log_run("refresh", started_at, finished_at, "ok", detail)
    except Exception as e:
        print(f"⚠️  run_log write failed (playlist already updated): {e}", file=sys.stderr)

    # the stored version: link the run, and write the final list again after a swap
    # (the retry if recording it during the check failed)
    try:
        if version_id is None:
            db.save_playlist_version(_version_rows(tracks), applied_at=finished_at,
                                     snapshot_id=snapshot_after, run_id=run_id)
        else:
            db.update_playlist_version(version_id, _version_rows(tracks) if swapped or named else None,
                                       snapshot_id=snapshot_after, run_id=run_id)
    except Exception as e:
        print(f"⚠️  playlist_version write failed (playlist already updated): {e}", file=sys.stderr)

    # ── 5. Write affinity_snapshot + prune (observability only) ────────────
    # Isolated like the run_log write above: a SQLite "database is locked" or
    # the weekly vacuum must NOT turn a successful refresh into a reported
    # failure. Uses the run_id returned by the INSERT directly (get_last_runs
    # orders by started_at and could pick the wrong run on a tie).
    try:
        if run_id:
            db.write_snapshot(run_id, scores, computed_at_ms)
            db.prune_snapshot(SNAPSHOT_RETENTION_DAYS)

            # Conditional incremental_vacuum (weekly, on VACUUM_WEEKDAY in SGT)
            today_weekday = (datetime.now(timezone.utc) + timedelta(hours=8)).weekday()  # SGT = UTC+8, no DST
            if today_weekday == VACUUM_WEEKDAY:
                with db.get_conn() as vac_conn:
                    vac_conn.execute("PRAGMA incremental_vacuum")
    except Exception as e:
        print(f"⚠️  post-refresh snapshot/prune/vacuum failed "
              f"(playlist already updated): {e}", file=sys.stderr)

    return {"status": "ok", "tracks": len(uris), "target": composer.TARGET_SIZE,
            "scores": len(scores), "llm_note": llm_info.get("note"),
            "inactive": inactive, "taste_anchor_ms": anchor_ms if inactive else None,
            "history_fill": llm_info.get("history_fill", 0),
            "throwbacks": llm_info.get("throwback", 0),
            "throwback_names": [t.get("name") for t in tracks if t.get("source") == "throwback" and t.get("name")][:2],
            "changed": changed, "newly_retired": retired_names,
            "applied_at": finished_at, "post_meta": detail["post_meta"], "reserved": llm_info.get("reserved") or [],
            "retire_skip_days": _retire_days(), "profiling": prof, "playability": playable}


# ── internal ─────────────────────────────────────────────────────────────────

def _retire_days():
    try:
        import rotation
        return rotation.load_config()["retire_skip_days"]
    except Exception:
        return None


def _version_rows(tracks: list[dict]) -> list[tuple]:
    return [(t["uri"].split(":")[-1], t.get("source"), t.get("name"),
             ", ".join(a for a in (t.get("artist_names") or [])[:2] if a)) for t in tracks]


def _fill_artists(tracks: list[dict], seen: dict | None) -> bool:
    """Give tracks without artist names the ones the read-back saw; True if any."""
    filled = False
    for t in tracks:
        got = (seen or {}).get(t["uri"].split(":")[-1])
        if got and not any(t.get("artist_names") or []):
            t["artist_names"] = list(got)
            filled = True
    return filled


def _post_meta(tracks: list[dict]) -> dict:
    """Per new song, what the stored playlist doesn't keep and the 03:00 post
    groups by (daily_post.py): mf = more from a finished artist, sc = fan-playlist
    scout, rd = release date."""
    out = {}
    for t in tracks:
        if t.get("source") not in ("encore", "llm", "wildcard", "discovery"):
            continue
        m = {}
        if t.get("_more_from"):
            m["mf"] = 1
        if t.get("origin") == "scout":
            m["sc"] = 1
        if t.get("release_date"):
            m["rd"] = str(t["release_date"])
        if m:
            out[t["uri"].split(":")[-1]] = m
    return out


def _check_playable(token: str, tracks: list[dict], version_id: int | None, started_at: int):
    """v2.30 greyed-out songs (playability.py) → (what is on the playlist now,
    info for the banner). Never raises."""
    try:
        import playability
        elapsed = datetime.now(timezone.utc).timestamp() - started_at / 1000
        record = None
        if version_id is not None:
            def record(now_on, snapshot):
                db.update_playlist_version(version_id, _version_rows(now_on), snapshot_id=snapshot)
        return playability.verify_and_replace(
            token, PLAYLIST_ID, tracks, composer.substitute, on_write=record,
            budget_s=min(VERIFY_BUDGET_S, RUN_CEILING_S - CONFIRM_BUDGET_S - elapsed),
            confirm_s=CONFIRM_BUDGET_S)
    except Exception as e:
        print(f"⚠️  greyed-out check failed: {type(e).__name__}: {e}", file=sys.stderr)
        return tracks, {"enabled": True, "checked": False, "error": "the check crashed"}


def _get_snapshot_id(token: str) -> str | None:
    resp = client.get(f"playlists/{PLAYLIST_ID}?fields=snapshot_id", token=token)
    if "error" in resp:
        return None
    return resp.get("snapshot_id")


def _replace_tracks(token: str, uris: list[str]) -> str | None:
    """
    Atomically replace the playlist's contents in one PUT (≤100 uris), so a
    failure leaves the old playlist intact instead of an empty playlist (the
    old clear-then-add sequence wiped the playlist if the add half failed).
    Overflow beyond 100 is appended with POST batches.
    Returns the snapshot_id of the last successful write (None if absent).
    """
    first, rest = uris[:100], uris[100:]
    resp = client.put(f"playlists/{PLAYLIST_ID}/items", body={"uris": first}, token=token)
    if "error" in resp:
        raise RuntimeError(f"replace failed: {resp['error']}")
    snapshot = resp.get("snapshot_id")
    for i in range(0, len(rest), 100):
        batch = rest[i:i+100]
        resp = client.post(f"playlists/{PLAYLIST_ID}/items", body={"uris": batch}, token=token)
        if "error" in resp:
            raise RuntimeError(f"add failed: {resp['error']}")
        snapshot = resp.get("snapshot_id") or snapshot
    return snapshot


def _log_error(run_type: str, started_at: int, detail: str):
    """Best-effort error row — never masks the original failure."""
    finished_at = int(datetime.now(timezone.utc).timestamp() * 1000)
    try:
        db.log_run(run_type, started_at, finished_at, "error", {"detail": detail})
    except Exception as e:
        print(f"⚠️  run_log error-row write failed: {e}", file=sys.stderr)


if __name__ == "__main__":
    result = refresh_playlist()
    print(f"refresh_playlist → {result}")