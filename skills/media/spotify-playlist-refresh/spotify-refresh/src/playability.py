"""
playability.py — take greyed-out songs off the playlist just written (v2.30,
user 2026-12-26: songs Spotify shows greyed out kept landing on it).

After the 03:00 write the playlist is read back with the user's market, where
Spotify says per row whether it can be played (`is_playable`; the track object is
under "item"; a relinked row is known by item.linked_from when Spotify sends it,
else by name + artists). A dead
row (is_playable false, a restriction reason, or a blank item) gets a spare from
the same section (composer.substitute), the list is written again and read back,
at most max_rounds times. Dead IDs stay out of composition for retry_days (table
unplayable_track), then may return.

Rules:
  - the refresh has already succeeded: nothing here raises or reports failure;
  - a read that can't be trusted (short, other songs, no is_playable anywhere,
    more than max_bad dead rows) changes nothing and remembers nothing, and only
    a row that is ours (or blank) is ever judged;
  - a swap is recorded (`on_write`) once the API accepted it or a read-back shows
    it — skip detection maps plays to positions. If neither is known, the record
    keeps the list it had;
  - playlist reads / writes only: no catalogue calls, no DeepSeek.
Off switch: config.yaml → playability.enabled: false.
"""
import os, sys, time, urllib.parse
from datetime import datetime, timezone
import db, client, song_label

DAY_MS = 86400 * 1000
_CFG_PATH = os.path.join(os.path.dirname(__file__), "..", "config.yaml")
DEFAULTS = {"enabled": True, "retry_days": 14, "max_rounds": 2, "max_bad": 8}
MAX_OTHER = 2      # rows holding a song we didn't write: more → a stale read, or edited by hand


def load_config() -> dict:
    live = {}
    try:
        if os.path.exists(_CFG_PATH):
            import yaml
            with open(_CFG_PATH) as f:
                live = (yaml.safe_load(f) or {}).get("playability") or {}
    except Exception:
        live = {}
    cfg = dict(DEFAULTS)
    if isinstance(live, dict):
        cfg.update({k: v for k, v in live.items() if v is not None})
    cfg["enabled"] = str(cfg["enabled"]).strip().lower() not in ("false", "no", "off", "0")
    for k in ("retry_days", "max_rounds", "max_bad"):
        try:
            v = int(cfg[k])
            cfg[k] = v if v > 0 else DEFAULTS[k]
        except (TypeError, ValueError, OverflowError):
            cfg[k] = DEFAULTS[k]
    return cfg


def _now_ms() -> int:
    return int(datetime.now(timezone.utc).timestamp() * 1000)


def _warn(msg: str):
    # stderr, not stdout: the refresh wrapper's stdout is the Discord message.
    print(f"⚠️  greyed-out check: {msg}", file=sys.stderr)


# ── memory ───────────────────────────────────────────────────────────────────

def blocked_ids(now_ms: int | None = None) -> set[str]:
    """Dead IDs still inside their retry_days (empty when switched off)."""
    if not load_config()["enabled"]:
        return set()
    with db.get_conn() as conn:
        return {r[0] for r in conn.execute("SELECT track_id FROM unplayable_track WHERE until_ms > ?",
                                           (now_ms or _now_ms(),))}


def remember(dead: list[tuple], retry_days: int, now_ms: int | None = None):
    """dead = [(track_id, name, reason)]."""
    now = now_ms or _now_ms()
    with db.get_conn() as conn:
        conn.executemany(
            "INSERT INTO unplayable_track (track_id, name, reason, first_seen, last_seen, until_ms) "
            "VALUES (?,?,?,?,?,?) ON CONFLICT(track_id) DO UPDATE SET reason=excluded.reason, "
            "last_seen=excluded.last_seen, until_ms=excluded.until_ms",
            [(t, n, r, now, now, now + retry_days * DAY_MS) for t, n, r in dead])


# ── reading the playlist ─────────────────────────────────────────────────────

def _tid(t: dict) -> str:
    return t["uri"].split(":")[-1]


def _name(t: dict) -> str:
    return t.get("name") or _tid(t)


def _row(x) -> tuple[set, str | None, bool, set]:
    """One playlist row → (the IDs it answers to, why it can't be played or None,
    whether Spotify said anything about playability, its song signatures)."""
    x = x if isinstance(x, dict) else {}
    obj = x.get("item") if isinstance(x.get("item"), dict) else x.get("track")
    if not isinstance(obj, dict) or not obj.get("id"):
        return set(), "blank", False, set()
    linked = obj.get("linked_from")
    ids = {obj["id"], linked.get("id") if isinstance(linked, dict) else None} - {None}
    restrictions = obj.get("restrictions")
    why = None
    if isinstance(restrictions, dict) and restrictions.get("reason"):
        why = str(restrictions["reason"])[:40]
    elif obj.get("is_playable") is False:
        why = "not playable"
    artists = [a for a in (obj.get("artists") or []) if isinstance(a, dict)]
    sigs = song_label._sigs({"name": obj.get("name") or "", "artist_ids": [a.get("id") for a in artists],
                             "artist_names": [a.get("name") for a in artists]})
    return ids, why, "is_playable" in obj, sigs


def _is(row: tuple, t: dict) -> bool:
    """Is this row the song `t`? By ID, else name + artists: Spotify relinks to another
    release ID and may not say so (references/feb-2026-api-audit.md: linked_from gone)."""
    return bool(row[0]) and (_tid(t) in row[0] or bool(row[3] & song_label._sigs(t)))


def _collect_names(x, names: dict):
    """{track_id: [artist, artist]} from one row — the 03:00 post shows them, and
    track_cache stores only artist IDs (v2.31)."""
    x = x if isinstance(x, dict) else {}
    obj = x.get("item") if isinstance(x.get("item"), dict) else x.get("track")
    if not isinstance(obj, dict):
        return
    got = [a.get("name") for a in (obj.get("artists") or []) if isinstance(a, dict) and a.get("name")]
    linked = obj.get("linked_from")
    for tid in (obj.get("id"), linked.get("id") if isinstance(linked, dict) else None):
        if tid and got:
            names[tid] = got[:2]


def _read(token: str, playlist_id: str, names: dict | None = None) -> list | None:
    """The playlist's rows, or None when the read failed."""
    try:
        q = urllib.parse.urlencode({"market": client.get_user_market(token), "limit": 50})
        resp = client.get(f"playlists/{playlist_id}/items?{q}", token=token)
        if isinstance(resp, dict) and "error" not in resp and isinstance(resp.get("items"), list):
            if names is not None:
                for x in resp["items"]:
                    _collect_names(x, names)
            return [_row(x) for x in resp["items"]]
        _warn(f"read failed: {str(resp)[:200]}")
    except Exception as e:
        _warn(f"read failed: {type(e).__name__}: {e}")
    return None


def _judge(rows: list | None, tracks: list[dict], max_bad: int) -> tuple[list | None, str | None]:
    """([(index, why)] of the dead rows, None), or (None, why the read is not trusted)."""
    if rows is None:
        return None, "the playlist read failed"
    if len(rows) != len(tracks):
        return None, f"the read returned {len(rows)} of {len(tracks)} songs"
    if not any(row[2] for row in rows):
        return None, "Spotify sent no playability data"
    other = {i for i, (row, t) in enumerate(zip(rows, tracks)) if row[0] and not _is(row, t)}
    if len(other) > MAX_OTHER:
        return None, "the read didn't match what was written"
    dead = [(i, row[1]) for i, row in enumerate(rows) if row[1] and i not in other]
    if len(dead) > max_bad:
        return None, f"{len(dead)} songs looked greyed out, too many to trust"
    return dead, None


def _shows(rows: list | None, old: list[dict], new: list[dict], swapped: list[int]) -> str | None:
    """After a write that wasn't accepted: which list do the swapped positions
    show — "new" (it applied after all), "old", or None (can't tell)."""
    if rows is None or len(rows) != len(old):
        return None
    def which(i):               # IDs first: a spare and the song it replaces never share one
        if _tid(new[i]) in rows[i][0]:
            return "new"
        if _tid(old[i]) in rows[i][0]:
            return "old"
        return "new" if _is(rows[i], new[i]) else "old" if _is(rows[i], old[i]) else None
    seen = {which(i) for i in swapped if rows[i][0]}
    return seen.pop() if len(seen) == 1 else None


# ── the check ────────────────────────────────────────────────────────────────

def _write(token: str, playlist_id: str, tracks: list[dict]) -> tuple[bool, str | None]:
    """(the API accepted it, snapshot_id). False = refused OR unknown (a timeout)."""
    try:
        resp = client.put(f"playlists/{playlist_id}/items", body={"uris": [t["uri"] for t in tracks]},
                          token=token)
        if isinstance(resp, dict) and "error" not in resp:
            return True, resp.get("snapshot_id")
        _warn(f"replacement write failed: {str(resp)[:200]}")
    except Exception as e:
        _warn(f"replacement write failed: {type(e).__name__}: {e}")
    return False, None


def verify_and_replace(token: str, playlist_id: str, tracks: list[dict], substitute, on_write=None,
                       budget_s: float = 60.0, confirm_s: float = 45.0) -> tuple[list[dict], dict]:
    """(what is on the playlist now, info for the banner and run_log). Never raises.

    `tracks` = the list just written, each with a uri; substitute(track) → a spare
    or None; on_write(tracks, snapshot_id) records a swap as soon as it is known.
    The first read and the writes end within budget_s; the read after a write has
    its own confirm_s, so a timed-out PUT is still checked."""
    current = list(tracks)
    info = {"enabled": True, "checked": False, "found": [], "replaced": [], "left": [],
            "unconfirmed": [], "error": None, "snapshot_id": None, "artists": {}}
    try:
        cfg = load_config()
        info["enabled"] = cfg["enabled"]
        if cfg["enabled"]:
            _check(token, playlist_id, current, substitute, on_write, budget_s, confirm_s, cfg, info)
    except Exception as e:      # the playlist is updated already: report, never raise
        info["error"] = info["error"] or f"the check stopped ({type(e).__name__})"
        _warn(f"{type(e).__name__}: {e}")
    if info["error"]:
        _warn(info["error"])
    return current, info


def _check(token, playlist_id, current, substitute, on_write, budget_s, confirm_s, cfg, info):
    """verify_and_replace's work; `current` is changed in place, only ever to a
    list of the same length that is (as far as anyone knows) on the playlist."""
    if budget_s < client._ATTEMPT_BUDGET_S:
        info["error"] = "no time left in this run"
        return
    end = time.monotonic() + budget_s
    client.set_deadline(budget_s)
    rows = _read(token, playlist_id, info["artists"])
    dead, why = _judge(rows, current, cfg["max_bad"])
    if dead is None:
        info["error"] = why
        return
    info["checked"] = True
    noted: set[str] = set()
    touched: set[int] = set()       # every position swapped so far
    for round_no in range(cfg["max_rounds"] + 1):
        info["left"] = [_name(current[i]) for i, _ in dead]
        if not dead:
            return
        fresh = [(_tid(current[i]), _name(current[i]), r) for i, r in dead if _tid(current[i]) not in noted]
        noted.update(t for t, _, _ in fresh)
        info["found"] += fresh
        try:
            remember(fresh, cfg["retry_days"])
        except Exception as e:      # a locked DB must not stop the swap
            _warn(f"couldn't remember the greyed-out IDs: {type(e).__name__}: {e}")
        if round_no == cfg["max_rounds"]:
            return
        if end - time.monotonic() < client._ATTEMPT_BUDGET_S:     # client.api would refuse the write
            info["error"] = "ran out of time"
            return

        new, swapped = list(current), []
        for i, _ in dead:
            spare = substitute(current[i])
            if spare and spare.get("uri"):
                new[i] = spare
                swapped.append(i)
        if not swapped:
            return
        touched.update(swapped)
        client.set_deadline(end - time.monotonic())
        before, rows = rows, None
        accepted, snapshot = _write(token, playlist_id, new)
        if not accepted:
            client.set_deadline(confirm_s)
            rows = _read(token, playlist_id, info["artists"])
            shown = _shows(rows, current, new, swapped)
            if shown != "new":
                if shown == "old":
                    info["error"] = "the replacement write failed"
                else:
                    info["unconfirmed"] = [_name(current[i]) for i in swapped]
                    info["left"] = [_name(current[i]) for i, _ in dead if i not in swapped]
                    info["error"] = "couldn't confirm the replacement write"
                return

        # the swap is on the playlist: record it before anything else can go wrong
        info["replaced"] += [(_name(current[i]), _name(new[i])) for i in swapped]
        info["left"] = [_name(current[i]) for i, _ in dead if i not in swapped]
        info["snapshot_id"] = snapshot or info["snapshot_id"]
        current[:] = new
        if on_write:
            try:
                on_write(list(current), snapshot)
            except Exception as e:      # the caller stores the final list again
                _warn(f"couldn't record the swap yet: {type(e).__name__}: {e}")

        if accepted:
            client.set_deadline(confirm_s)
            rows = _read(token, playlist_id, info["artists"])
        # a stale re-read (judging it could hold a good song out for two weeks): the rows
        # just swapped look exactly as before the write, or a row swapped in any round
        # shows a song that should no longer be there
        if rows is not None and len(rows) == len(current) and (
                all(rows[i] == before[i] for i in swapped)
                or any(rows[i][0] and not _is(rows[i], current[i]) for i in touched)):
            rows = None
        dead, why = _judge(rows, current, cfg["max_bad"])
        if dead is None:
            info["error"] = "couldn't re-check after the swap"
            return


# ── banner ───────────────────────────────────────────────────────────────────

def _some(names: list[str]) -> str:
    return ", ".join(names[:3]) + (f" +{len(names) - 3} more" if len(names) > 3 else "")


def banner_line(info: dict | None) -> str | None:
    """One line for the refresh message: what was swapped, or why the check could
    not run. None when it is off or found nothing."""
    if not isinstance(info, dict) or not info.get("enabled"):
        return None
    if info.get("error") and not info.get("checked"):
        return f"ℹ️ Couldn't check for greyed-out songs ({info['error']})."
    parts = []
    if info.get("replaced"):
        parts.append(f"swapped out {_some([old for old, _ in info['replaced']])}")
    if info.get("left"):
        parts.append(f"still on the playlist: {_some(info['left'])}")
    if info.get("unconfirmed"):
        parts.append(f"may still be there: {_some(info['unconfirmed'])}")
    if info.get("error"):
        parts.append(info["error"])
    return "🔇 Greyed out: " + " · ".join(parts) if parts else None
