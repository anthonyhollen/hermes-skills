"""
rotation.py — v2.26 favourites rotation (user 2026-12-01: "the playlist is too
static, old songs I liked get buried; they should only stay hidden after I've
skipped them multiple times").

DB only — no Spotify or DeepSeek calls. Five pieces:

  library      Loved songs: played to the end (≥ 90%) on at least
               `loved_min_days` different listening days (04:00→04:00 SGT), ever.
               Built from play_events (never pruned) plus sampler completions, so
               it has no 90-day horizon. A recorded play the sampler saw is
               judged by the sampler.
  throwbacks   composer's `throwback` section: loved songs that are not current
               favourites, weighted random — √(full-listen days, capped) × an idle
               boost (days since last heard / served ÷ idle_unit_days, capped at
               idle_boost_max). A throwback served and not finished rests
               `rest_days` once the listener heard it without finishing; one
               that was finished comes back after `revival_after_days`, first in
               line, so a second full listen can make it a current favourite
               again. A throwback never reached (not heard at all) does not rest.
  retirement   A loved song skipped (sampler skip / skim) on `retire_skip_days`
               different listening days since its last full play is retired:
               hidden from every section until the listener plays it to the end
               themself (or `unretire`); a full play after the newest counted skip
               clears it. Persisted in track_retired, so it outlives the 90-day
               skip-signal rebuild (sampler verdicts on plays are kept too, in
               rotation_verdict, so loved status does not change when signals roll off). While rotation is on (and skip
               signals are on), loved songs are exempt from the automatic
               affinity blocklist — retirement replaces the permanent ban.
  buried       v2.30: `reserved_slots` (1) of the throwback slots goes to the
               favourite (≥ `reserved_fav_days` full-listen days) that has waited
               longest, at least `reserved_after_days`: not heard, and on no
               playlist that was played as far as its position. Only a song the
               listener marked 'ok' can take it. Skipped on 2 days since last
               finished → out of this queue.
  unreached    A DeepSeek pick left unreached on `unreached_max` listening days on
               which the listener played the playlist itself leaves the pick pool
               (it would otherwise hold a slot for up to 7 days).

Read live from config.yaml → rotation. `enabled: false` is the one-flag rollback
(composer then gives the throwback slots back to core = exact v2.25.1).

CLI (run from src/):
  python3 rotation.py show            # library, rested / retired counts, top buried, unreached picks
  python3 rotation.py retired         # retired songs
  python3 rotation.py unretire <track_id or exact song name>
  python3 rotation.py due             # the buried-favourite queue, in order, with ok / slow marks
  python3 rotation.py ok <track_id>…  # approve songs for the buried-favourite slot
"""

import bisect, math, os, random, sys
from datetime import datetime, timezone
import db, skip_signals, song_label

DAY_MS = 86400 * 1000
_CFG_PATH = os.path.join(os.path.dirname(__file__), "..", "config.yaml")
DEFAULTS = {
    "enabled": True,
    "loved_min_days": 2,        # full listens on this many listening days = loved
    "loved_cap_days": 16,       # weight uses √min(days, cap): heavy favourites can't take every slot
    "idle_unit_days": 14,       # idle boost = idle days ÷ this …
    "idle_boost_max": 3.0,      # … capped here (a song idle 6+ weeks is 3× one idle 2 weeks)
    "rest_days": 14,            # a throwback served and not finished waits this long
    "revival_after_days": 2,    # a throwback that was finished returns after this …
    "revival_window_days": 7,   # … first in line, while its full play is this recent
    "per_artist": 2,            # throwbacks per artist (the playlist-wide cap of 4 still applies)
    "retire_skip_days": 3,      # skip days since the last full play → retired
    "unreached_max": 3,         # DeepSeek pick on this many listened playlists without being reached → dropped
    "reserved_slots": 1,        # throwback slots for the longest-waiting favourite (0 = off)
    "reserved_after_days": 30,  # … not heard, nor played past on a playlist, for at least this long
    "reserved_fav_days": 10,    # … among songs finished on this many listening days
}
DUE_SKIP_DAYS = 2               # skipped on this many days since last finished → out of the buried queue
_TABLE = """CREATE TABLE IF NOT EXISTS track_retired (
    track_id     TEXT PRIMARY KEY,
    retired_at   INTEGER NOT NULL,  -- unix ms
    skip_days    INTEGER,           -- skip days counted when retired
    last_skip_ms INTEGER,           -- the newest skip counted: a later full play clears it
    cleared_at   INTEGER,           -- NULL = still retired
    cleared_by   TEXT               -- 'full_play' | 'manual'
)"""
# Sampler verdicts on plays, kept beyond the 90-day skip_signal rebuild so the
# library does not change when old signals roll off: full = 1 (a full listen,
# incl. one Spotify never recorded) or 0 (the sampler saw a skip — overrides the
# recorded length). Written by persist_verdicts() (refresh only, never dry runs).
_VERDICT_TABLE = """CREATE TABLE IF NOT EXISTS rotation_verdict (
    track_id  TEXT NOT NULL,
    played_at INTEGER NOT NULL,     -- play_events key, or the exit time of an unrecorded play
    full      INTEGER NOT NULL,
    recorded  INTEGER NOT NULL,     -- 1 = keyed like a play_events row
    PRIMARY KEY (track_id, played_at)
)"""
# Sampler skips / skims (recorded or not), so retirement sees further than the
# 90-day signal window (v2.30). Inside that window the rows mirror skip_signal;
# older ones are the history. A separate table: rotation_verdict's full = 0 also
# covers late exits, which are not skips.
_SKIP_TABLE = """CREATE TABLE IF NOT EXISTS rotation_skip (
    track_id    TEXT NOT NULL,
    at_ms       INTEGER NOT NULL,   -- when the song was left
    context_uri TEXT,
    PRIMARY KEY (track_id, at_ms)
)"""
SLACK_MS = 6 * 3600 * 1000          # rest / revival are counted in refreshes: applied_at lands a
                                     # minute after the next compose's clock, so allow a few hours
LAST_VERDICTS: list[tuple] = []      # the last library() call's live sampler verdicts (persist_verdicts)
LAST_SKIPS: list[tuple] = []         # … and its live skips
LAST_SINCE: int | None = None        # … and where its signal window started


def load_config() -> dict:
    live = {}
    if os.path.exists(_CFG_PATH):
        import yaml
        with open(_CFG_PATH) as f:
            live = (yaml.safe_load(f) or {}).get("rotation") or {}
    cfg = dict(DEFAULTS)
    if isinstance(live, dict):
        cfg.update({k: v for k, v in live.items() if v is not None})
    for k, d in DEFAULTS.items():          # a bad value falls back to the default, never crashes a refresh
        if k == "enabled":
            continue
        try:
            v = type(d)(cfg[k])
            cfg[k] = v if v > 0 or (v == 0 and k == "reserved_slots") else d    # 0 slots = off
        except (TypeError, ValueError):
            cfg[k] = d
    return cfg


def enabled(cfg: dict | None = None) -> bool:
    v = (cfg or load_config()).get("enabled")
    if isinstance(v, bool):
        return v
    return str(v).strip().lower() in ("true", "yes", "on", "1")


def _now_ms() -> int:
    return int(datetime.now(timezone.utc).timestamp() * 1000)


def _sampler_full(r: dict) -> bool:
    """A sampler exposure that counts as a full listen (≥ 90%)."""
    if r["kind"] == "completed":
        return True
    dur = r.get("duration_ms") or 0
    return r["kind"] == "early_exit" and bool(dur) and (r.get("score_ms") or 0) / dur >= 0.9


def _verdict(r: dict) -> bool | None:
    """True = full listen, False = the sampler saw a skip (skip / skim / an early
    exit below 90%), None = no verdict (stopped, lost, back, pass, neutral …) — then
    the recorded listen time decides."""
    if _sampler_full(r):
        return True
    if r["kind"] in skip_signals.SKIP_KINDS or r["kind"] == "early_exit":
        return False
    return None


# ── library ──────────────────────────────────────────────────────────────────

def library(now_ms: int | None = None) -> dict[str, dict]:
    """{track_id: {full_days, last_full_ms, last_play_ms, last_served_ms,
    last_served_source, skips, last_passed_ms}} for every track with any play or
    serving. full_days is a set of listening days; skips are sampler skip / skim
    times (the skip-signal window, plus older ones from rotation_skip);
    last_passed_ms is the newest playlist carrying the song that was played at
    least as far as its position. A relinked track's sampler evidence counts for
    both of its IDs. Sets LAST_VERDICTS / LAST_SKIPS for persist_verdicts()."""
    global LAST_VERDICTS, LAST_SKIPS, LAST_SINCE
    now = now_ms or _now_ms()
    lib: dict[str, dict] = {}

    def info(tid: str) -> dict:
        i = lib.get(tid)
        if i is None:
            i = lib[tid] = {"full_days": set(), "last_full_ms": None, "last_play_ms": None,
                            "last_served_ms": None, "last_served_source": None, "skips": [],
                            "last_passed_ms": None}
        return i

    def full(tid: str, at: int):
        i = info(tid)
        i["full_days"].add(skip_signals._listening_day(at))
        i["last_full_ms"] = max(i["last_full_ms"] or 0, at)

    def played(tid: str, at: int):
        i = info(tid)
        i["last_play_ms"] = max(i["last_play_ms"] or 0, at)

    # (track_id, played_at) → (full, recorded): persisted verdicts first, live ones override
    verdicts: dict[tuple, tuple] = {}
    with db.get_conn() as conn:
        has_table = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='rotation_verdict'"
                                 ).fetchone()
        if has_table:
            for tid, at, f, rec in conn.execute("SELECT track_id, played_at, full, recorded FROM rotation_verdict"):
                verdicts[(tid, at)] = (bool(f), bool(rec))
    verdicts = _visible_verdicts(verdicts)        # v2.27: persisted verdicts obey later pauses too
    live: dict[tuple, tuple] = {}
    since = now - skip_signals.REBUILD_DAYS * DAY_MS
    skips: list[tuple] = []                 # live skips, for persist_verdicts
    listened: list[tuple] = []              # (track_id, ms) heard with the playlist as context
    for r in db.get_skip_signals_since(since):
        if r["source"] != "sampler" or r["kind"] == "coverage_miss":
            continue
        ids = skip_signals._ids(r)
        for tid in ids:
            played(tid, r["at_ms"])
            if r.get("context_uri") == skip_signals.PLAYLIST_URI:
                listened.append((tid, r["at_ms"]))
            if r["kind"] in skip_signals.SKIP_KINDS:
                info(tid)["skips"].append(r["at_ms"])
                skips.append((tid, r["at_ms"], r.get("context_uri")))
        v = _verdict(r)
        if v is None:
            continue
        recorded = r.get("played_at") is not None
        if not recorded and not v:
            continue                       # an unrecorded skip has no recorded length to override
        at = r["played_at"] if recorded else r["at_ms"]
        for tid in ids:
            prev = live.get((tid, at))
            live[(tid, at)] = ((prev[0] if prev else False) or v, recorded)
    verdicts.update(live)
    LAST_VERDICTS = [(tid, at, int(f), int(rec)) for (tid, at), (f, rec) in live.items()]
    LAST_SKIPS, LAST_SINCE = skips, since
    for (tid, at), (f, rec) in verdicts.items():
        if f:
            full(tid, at)
            played(tid, at)
    for tid, at, ctx in _older_skips(since):    # skips the signal window no longer holds
        info(tid)["skips"].append(at)
        played(tid, at)
        if ctx == skip_signals.PLAYLIST_URI:
            listened.append((tid, at))

    with db.get_conn() as conn:
        events = conn.execute(              # v2.27: paused / ignored-context plays never make a song loved
            "SELECT track_id, played_at, ms_played, duration_ms, context_uri FROM profiled_play_events").fetchall()
        served = conn.execute(
            """SELECT t.track_id, v.applied_at, t.source, t.position FROM playlist_version_track t
               JOIN playlist_version v ON v.version_id = t.version_id""").fetchall()
    for tid, at, ms, dur, ctx in events:
        played(tid, at)
        if (tid, at) not in verdicts and ms is not None and dur and ms / dur >= 0.9:
            full(tid, at)
        if ctx == skip_signals.PLAYLIST_URI:
            listened.append((tid, at))
    for tid, at, src, _ in served:
        i = info(tid)
        if i["last_served_ms"] is None or at >= i["last_served_ms"]:
            i["last_served_ms"], i["last_served_source"] = at, src
    _mark_passed(lib, served, listened)
    return lib


def _mark_passed(lib: dict, served: list[tuple], listened: list[tuple]):
    """last_passed_ms: the newest playlist that carried the song and was played at
    least as far as its position — the song was offered, not just listed. A play
    counts for the playlist live at the time, else the one before it (a phone
    keeps yesterday's copy across the 03:00 write)."""
    order: dict[int, dict[str, int]] = {}
    for tid, at, _, pos in served:
        order.setdefault(at, {})[tid] = pos
    starts = sorted(order)
    deepest: dict[int, int] = {}
    for tid, at in listened:
        n = bisect.bisect_right(starts, at)
        for v in reversed(starts[max(0, n - 2):n]):
            if tid in order[v]:
                deepest[v] = max(deepest.get(v, 0), order[v][tid])
                break
    for v, reach in deepest.items():
        for tid, pos in order[v].items():
            if pos <= reach:
                lib[tid]["last_passed_ms"] = max(lib[tid]["last_passed_ms"] or 0, v)


def _older_skips(before_ms: int) -> list[tuple]:
    """Stored (track_id, at_ms, context_uri) skips from before the signal window,
    minus those a later profiling pause / ignore rule hides."""
    import profiling_pause as profiling
    with db.get_conn() as conn:
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='rotation_skip'").fetchone():
            return []
        rows = conn.execute("SELECT track_id, at_ms, context_uri FROM rotation_skip WHERE at_ms < ?",
                            (before_ms,)).fetchall()
    mask = profiling.load_mask()
    if not mask or not rows:
        return rows
    durs = {tid: c.get("duration_ms") or 0
            for tid, c in db.get_cached_tracks(list({r[0] for r in rows})).items()}
    return [(t, at, ctx) for t, at, ctx in rows if not mask.hides(at - durs.get(t, 0), at, ctx)]


def _visible_verdicts(verdicts: dict[tuple, tuple]) -> dict[tuple, tuple]:
    """Drop persisted verdicts on listening that profiling hides (profiling_pause.py). A
    recorded verdict follows its play's row in profiled_play_events; an unrecorded
    one (keyed by its exit time) is judged on [exit − track length, exit]."""
    import profiling_pause as profiling
    mask = profiling.load_mask()
    if not mask or not verdicts:
        return verdicts
    with db.get_conn() as conn:
        raw = set(conn.execute("SELECT track_id, played_at FROM play_events").fetchall())
        shown = set(conn.execute("SELECT track_id, played_at FROM profiled_play_events").fetchall())
    durs = {tid: c.get("duration_ms") or 0
            for tid, c in db.get_cached_tracks(list({k[0] for k in verdicts})).items()}
    ctx = {}                             # unrecorded verdicts are keyed by their segment's exit
    if mask.contexts:
        oldest = min(at for _, at in verdicts)
        for sg in db.get_segments_since(oldest):
            for t in {sg.get("track_id"), sg.get("linked_from")} - {None}:
                ctx[(t, sg["exit_hi"])] = sg.get("context_uri")
    out = {}
    for (tid, at), v in verdicts.items():
        if v[1] and (tid, at) in raw:
            keep = (tid, at) in shown
        else:
            keep = not mask.hides(at - durs.get(tid, 0), at, ctx.get((tid, at)))
        if keep:
            out[(tid, at)] = v
    return out


def persist_verdicts() -> int:
    """Store the last library() call's live sampler verdicts and skips (refresh
    only). Returns the number of verdicts."""
    with db.get_conn() as conn:
        if LAST_SINCE is not None:      # mirror the window, so a skip judged again later doesn't linger
            conn.execute(_SKIP_TABLE)
            conn.execute("DELETE FROM rotation_skip WHERE at_ms >= ?", (LAST_SINCE,))
            conn.executemany("INSERT OR REPLACE INTO rotation_skip (track_id, at_ms, context_uri) "
                             "VALUES (?,?,?)", LAST_SKIPS)
        if LAST_VERDICTS:
            conn.execute(_VERDICT_TABLE)
            conn.executemany("INSERT OR REPLACE INTO rotation_verdict (track_id, played_at, full, recorded) "
                             "VALUES (?,?,?,?)", LAST_VERDICTS)
    return len(LAST_VERDICTS)


def loved_ids(lib: dict, cfg: dict | None = None) -> set[str]:
    n = int((cfg or load_config())["loved_min_days"])
    return {tid for tid, i in lib.items() if len(i["full_days"]) >= n}


def ban_exempt_ids(lib: dict, cfg: dict | None = None) -> set[str]:
    """Loved songs skip the automatic affinity blocklist — retirement replaces it.
    Only while rotation AND skip signals are on (retirement needs the sampler)."""
    cfg = cfg or load_config()
    if not enabled(cfg) or not skip_signals.enabled():
        return set()
    return loved_ids(lib, cfg)


# ── throwbacks ───────────────────────────────────────────────────────────────

def _weighted_order(items: list, weights: list[float], rng) -> list:
    """Efraimidis–Spirakis weighted permutation (same as composer._weighted_order)."""
    keyed = []
    for item, w in zip(items, weights):
        u = 1.0 - rng.random()
        keyed.append(((math.log(u) / w, 0) if w > 0 else (float("-inf"), u), item))
    keyed.sort(key=lambda x: x[0], reverse=True)
    return [item for _, item in keyed]


def throwback_order(lib: dict, exclude: set[str], now_ms: int | None = None,
                    cfg: dict | None = None, rng=None) -> list[str]:
    """Loved track IDs eligible as throwbacks, best first: revivals (a throwback
    the listener finished, due again) newest first, then a weighted-random order.
    `exclude` = current favourites and anything already picked. Rested songs are
    left out — only after an exposure: a serving the listener never reached (or a
    day / away stretch without listening) costs nothing. Idle = since the last
    play. Blocklist / retirement / cooldown / filters are the picker's job."""
    cfg = cfg or load_config()
    now = now_ms or _now_ms()
    rng = rng or random
    min_days, cap = int(cfg["loved_min_days"]), int(cfg["loved_cap_days"])
    unit, boost_max = float(cfg["idle_unit_days"]), float(cfg["idle_boost_max"])
    rest, revive_after = float(cfg["rest_days"]), float(cfg["revival_after_days"])
    revive_window = float(cfg["revival_window_days"]) * DAY_MS
    revival, cands, weights = [], [], []
    for tid, i in lib.items():
        if tid in exclude or len(i["full_days"]) < min_days:
            continue
        served = i["last_served_ms"]
        heard_since = served is not None and (i["last_play_ms"] or 0) > served
        finished_since = served is not None and (i["last_full_ms"] or 0) > served
        if heard_since and (now - served + SLACK_MS) / DAY_MS < (revive_after if finished_since else rest):
            continue
        if finished_since and i["last_served_source"] == "throwback" and now - i["last_full_ms"] <= revive_window:
            revival.append((i["last_full_ms"], tid))
            continue
        idle_days = max(0.0, (now - (i["last_play_ms"] or 0)) / DAY_MS)
        cands.append(tid)
        weights.append(math.sqrt(min(len(i["full_days"]), cap)) * min(idle_days / unit, boost_max))
    return [tid for _, tid in sorted(revival, reverse=True)] + _weighted_order(cands, weights, rng)


# ── buried favourites (v2.30) ────────────────────────────────────────────────

def due_queue(lib: dict, exclude: set[str] = frozenset(), now_ms: int | None = None,
              cfg: dict | None = None) -> list[tuple[str, int]]:
    """[(track_id, waiting since ms)], longest wait first: songs finished on ≥
    reserved_fav_days listening days, not heard — nor on a playlist played as far
    as their position — for reserved_after_days, and skipped on fewer than
    DUE_SKIP_DAYS days since last finished. The same song under another release ID
    shares the clock and the skips. Blocklist / retirement / marks / filters are
    the caller's job."""
    cfg = cfg or load_config()
    now = now_ms or _now_ms()
    wait = float(cfg["reserved_after_days"]) * DAY_MS
    meta = db.get_cached_tracks(list(lib))
    song = {tid: (song_label.track_sig(meta[tid]) if tid in meta else None) or tid for tid in lib}
    with db.get_conn() as conn:     # "heard" counts every play, profiling-paused / ignored ones too
        heard = dict(conn.execute("SELECT track_id, MAX(played_at) FROM play_events GROUP BY track_id").fetchall())
    since, finished, skips = {}, {}, {}
    for tid, i in lib.items():
        k = song[tid]
        since[k] = max(since.get(k, 0), i["last_play_ms"] or 0, i["last_passed_ms"] or 0, heard.get(tid) or 0)
        finished[k] = max(finished.get(k, 0), i["last_full_ms"] or 0)
        skips.setdefault(k, []).extend(i["skips"])
    for tid, c in db.get_cached_tracks([t for t in heard if t not in lib]).items():
        k = song_label.track_sig(c)          # hidden plays of another release of a library song
        if k in since:
            since[k] = max(since[k], heard[tid] or 0)
    due = [tid for tid, i in lib.items()
           if len(i["full_days"]) >= int(cfg["reserved_fav_days"]) and tid not in exclude
           and now - since[song[tid]] >= wait
           and len({skip_signals._listening_day(a) for a in skips[song[tid]]
                    if a > finished[song[tid]]}) < DUE_SKIP_DAYS]
    due.sort(key=lambda t: (since[song[t]], -len(lib[t]["full_days"]), t))
    return [(t, since[song[t]]) for t in due]


def reserved_pass(track: dict, marks) -> bool:
    """May this queued song take the buried-favourite slot? Only the listener's
    'ok' today. A slow-song screen would plug in here (marked ok, or passes the
    screen); 'slow' songs are refused by the picker whatever this says."""
    return marks.label(track) == song_label.OK


def approve(track_ids: list[str], now_ms: int | None = None) -> list[str]:
    """Record the listener's 'ok' for stored tracks → one line per ID."""
    known = song_label.describe(track_ids)
    out = []
    for tid in track_ids:
        t = known.get(tid)
        if not t:
            out.append(f"unknown track id, nothing recorded: {tid}")
            continue
        was = song_label.mark_ok(t, now_ms or _now_ms())
        note = {song_label.SLOW: " (was marked slow)", song_label.OK: " (already)"}.get(was, "")
        out.append(f"ok{note}: {t['name']} — {', '.join(t['artist_names'][:2]) or '?'}  {tid}")
    return out


# ── retirement ───────────────────────────────────────────────────────────────

def _retired_rows(conn) -> dict[str, tuple]:
    """{track_id: (retired_at, skip_days, last_skip_ms, cleared_at, cleared_by)}"""
    conn.execute(_TABLE)
    return {r[0]: r[1:] for r in conn.execute(
        "SELECT track_id, retired_at, skip_days, last_skip_ms, cleared_at, cleared_by FROM track_retired")}


def retired_ids() -> set[str]:
    """Currently retired track IDs (empty when rotation is off)."""
    if not enabled():
        return set()
    with db.get_conn() as conn:
        return {tid for tid, r in _retired_rows(conn).items() if r[3] is None}


def update_retirements(lib: dict, now_ms: int | None = None, cfg: dict | None = None) -> dict:
    """Clear retirements a full play ended (any full play after the newest skip
    counted — whenever rotation is on); then, with skip signals on, retire loved
    songs skipped on retire_skip_days listening days since their last full play
    (and since any manual unretire). Sampler evidence only. Writes track_retired.
    Returns {'retired': [...], 'cleared': [...]}."""
    cfg = cfg or load_config()
    out = {"retired": [], "cleared": []}
    if not enabled(cfg):
        return out
    now = now_ms or _now_ms()
    need = int(cfg["retire_skip_days"])
    with db.get_conn() as conn:
        rows = _retired_rows(conn)
        for tid, (retired_at, days, last_skip, cleared, by) in list(rows.items()):
            i = lib.get(tid)
            if cleared is None and i and (i["last_full_ms"] or 0) > (last_skip or retired_at):
                conn.execute("UPDATE track_retired SET cleared_at=?, cleared_by='full_play' WHERE track_id=?",
                             (i["last_full_ms"], tid))
                out["cleared"].append(tid)
                rows[tid] = (retired_at, days, last_skip, i["last_full_ms"], "full_play")
        if not skip_signals.enabled():
            return out                     # new retirements need the sampler
        for tid in loved_ids(lib, cfg):
            prev = rows.get(tid)
            if prev and prev[3] is None:
                continue                   # already retired
            i = lib[tid]
            mark = max(i["last_full_ms"] or 0, (prev[3] or 0) if prev else 0)
            counted = [at for at in i["skips"] if at > mark]
            days = {skip_signals._listening_day(at) for at in counted}
            if len(days) >= need:
                conn.execute(
                    """INSERT INTO track_retired (track_id, retired_at, skip_days, last_skip_ms, cleared_at, cleared_by)
                       VALUES (?,?,?,?,NULL,NULL)
                       ON CONFLICT(track_id) DO UPDATE SET retired_at=excluded.retired_at,
                         skip_days=excluded.skip_days, last_skip_ms=excluded.last_skip_ms,
                         cleared_at=NULL, cleared_by=NULL""",
                    (tid, now, len(days), max(counted)))
                out["retired"].append(tid)
    return out


def unretire(query: str, now_ms: int | None = None) -> list[str]:
    """Bring retired songs back by track ID or exact (case-insensitive) name.
    Old skips stop counting: only skips after now can retire them again."""
    now = now_ms or _now_ms()
    q = query.strip()
    with db.get_conn() as conn:
        active = [tid for tid, r in _retired_rows(conn).items() if r[3] is None]
        names = {tid: (c.get("name") or "") for tid, c in db.get_cached_tracks(active).items()}
        hit = [tid for tid in active if tid == q or names.get(tid, "").strip().lower() == q.lower()]
        for tid in hit:
            conn.execute("UPDATE track_retired SET cleared_at=?, cleared_by='manual' WHERE track_id=?", (now, tid))
    return hit


# ── DeepSeek picks never reached ─────────────────────────────────────────────

def unreached_pick_ids(now_ms: int | None = None, cfg: dict | None = None,
                       days: float | None = None) -> set[str]:
    """DeepSeek picks (playlist source 'llm') left unreached on `unreached_max`
    different listening days on which the listener played the playlist itself
    (an exposure with the playlist as context, or a positional inference) — but
    never reached the pick although listening got past its position (v2.28: a
    pick beyond the deepest position reached that day is not counted). Judged with skip_signals.day_outcomes, the same
    per-position verdicts as the skip report and `llm_discovery.py stats`. The
    live version is skipped until it is ~a day old (a midday manual refresh must
    not judge a half-listened day). Needs skip signals; never raises."""
    cfg = cfg or load_config()
    if not enabled(cfg) or not skip_signals.enabled():
        return set()
    try:
        now = now_ms or _now_ms()
        if days is None:
            import llm_discovery
            days = float(llm_discovery.load_config().get("max_pick_age_days", 7)) + 1
        since = now - int(days * DAY_MS)
        uri = skip_signals.PLAYLIST_URI
        missed: dict[str, set] = {}
        import profiling_pause as profiling
        mask = profiling.load_mask()
        versions = db.get_playlist_versions(since)
        for vi, v in enumerate(versions):
            if (v["applied_at"] < since or v.get("origin") == "bootstrap" or "llm" not in v["sources"]
                    or now - v["applied_at"] < 20 * 3600 * 1000):
                continue
            v_end = versions[vi + 1]["applied_at"] if vi + 1 < len(versions) else now
            if mask.paused(v["applied_at"], v_end):
                continue                   # v2.27: a day with paused listening is not judged
            o = skip_signals.day_outcomes(v, now)
            pos = o["positions"]
            from_playlist = any(any(r.get("context_uri") == uri for r in x["sampler"])
                                or any(e.get("context_uri") == uri for e in x["recorded"])
                                or x["fallback"] for x in pos.values())
            if not from_playlist:
                continue                   # the playlist itself was not played from this version
            section = {p: skip_signals._outcome(x)[0] for p, x in pos.items()}
            # v2.28: only a pick at or before the deepest position reached counts as
            # missed — the listener got past it. A pick beyond where listening
            # stopped kept its slot for nothing, but that is placement, not a
            # verdict, and dropping it drained a scarce pool (Dec 2026: 3–5 a day).
            deepest = max((p for p, sec in section.items() if sec != "none"), default=0)
            reached: dict[str, bool] = {}
            for p, (tid, src) in enumerate(zip(v["tracks"], v["sources"]), 1):
                if src == "llm":
                    reached[tid] = reached.get(tid, False) or section.get(p) != "none" or p > deepest
            day = skip_signals._listening_day(v["applied_at"])
            for tid, ok in reached.items():
                if not ok:
                    missed.setdefault(tid, set()).add(day)
        n = int(cfg["unreached_max"])
        return {tid for tid, d in missed.items() if len(d) >= n}
    except Exception as e:                 # a bonus rule: never cost the refresh
        print(f"⚠️  unreached-pick check failed ({type(e).__name__}: {e})", file=sys.stderr)
        return set()


def latest_version_tracks() -> set[str]:
    """Track IDs of the last playlist written (for the day-over-day change count)."""
    with db.get_conn() as conn:
        r = conn.execute("SELECT MAX(version_id) FROM playlist_version").fetchone()
        if not r or r[0] is None:
            return set()
        return {t for (t,) in conn.execute("SELECT track_id FROM playlist_version_track WHERE version_id=?",
                                           (r[0],))}


# ── CLI ──────────────────────────────────────────────────────────────────────

def _fmt(ms) -> str:
    if not ms:
        return "-"
    return datetime.fromtimestamp(ms / 1000, skip_signals.SGT).strftime("%d %b")


def _show() -> str:
    cfg, now = load_config(), _now_ms()
    lib = library(now)
    loved = loved_ids(lib, cfg)
    blocked = set(db.get_blocklist())
    retired = retired_ids()
    names = {tid: (c.get("name") or tid) for tid, c in db.get_cached_tracks(list(loved | retired)).items()}
    rested = {t for t in loved if lib[t]["last_served_ms"] and now - lib[t]["last_served_ms"] < cfg["rest_days"] * DAY_MS}
    buried = sorted((t for t in loved - blocked - retired
                     if not lib[t]["last_served_ms"] or now - lib[t]["last_served_ms"] > 30 * DAY_MS),
                    key=lambda t: -len(lib[t]["full_days"]))
    lines = [f"Rotation {'on' if enabled(cfg) else 'OFF'} — loved {len(loved)} (full listens on ≥ "
             f"{cfg['loved_min_days']} days), blocklisted {len(loved & blocked)}, retired {len(retired)}, "
             f"served in the last {cfg['rest_days']} days {len(rested)}, not served for 30+ days {len(buried)}"]
    lines.append("Longest-buried favourites (full-listen days · last played · last on the playlist):")
    for t in buried[:15]:
        i = lib[t]
        lines.append(f"  {len(i['full_days']):3} · {_fmt(i['last_play_ms'])} · {_fmt(i['last_served_ms'])}  {names.get(t, t)}")
    unreached = unreached_pick_ids(now, cfg)
    lines.append(f"DeepSeek picks dropped as never reached: {len(unreached)}")
    return "\n".join(lines)


def _retired_list() -> str:
    with db.get_conn() as conn:
        rows = [(tid, r) for tid, r in _retired_rows(conn).items() if r[3] is None]
    if not rows:
        return "No retired songs."
    names = {tid: (c.get("name") or tid) for tid, c in db.get_cached_tracks([t for t, _ in rows]).items()}
    return "\n".join(f"{_fmt(r[0])}  {names.get(tid, tid)}  ({r[1]} skip days)  {tid}"
                     for tid, r in sorted(rows, key=lambda x: x[1][0]))


def _due_list() -> str:
    cfg = load_config()
    lib = library()
    hidden = set(db.get_blocklist()) | retired_ids()      # these can never be placed
    queue = [(t, at) for t, at in due_queue(lib, cfg=cfg) if t not in hidden]
    meta = song_label.describe([t for t, _ in queue])
    marks = song_label.load()
    lines, seen = [], set()
    for tid, since in queue:
        t = meta.get(tid)
        sig = (song_label.track_sig(t) if t else None) or tid
        if not t or sig in seen:
            continue
        seen.add(sig)
        lines.append(f"{len(lines) + 1:3}. {tid}  {marks.label(t) or '-':4}  {t['name']} — "
                     f"{', '.join(t['artist_names'][:2]) or '?'}  ({len(lib[tid]['full_days'])} days, "
                     f"waiting since {_fmt(since)})")
    head = (f"Buried favourites, longest wait first: finished on ≥ {cfg['reserved_fav_days']} days, waiting "
            f"≥ {cfg['reserved_after_days']} days. {cfg['reserved_slots']} throwback slot(s); only 'ok' songs "
            f"can take one.")
    return "\n".join([head] + (lines or ["  (none)"]))


if __name__ == "__main__":
    db.init_db()
    cmd = sys.argv[1] if len(sys.argv) > 1 else "show"
    if cmd == "show":
        print(_show())
    elif cmd == "retired":
        print(_retired_list())
    elif cmd == "unretire" and len(sys.argv) > 2:
        hit = unretire(" ".join(sys.argv[2:]))
        print(f"Unretired {len(hit)}: {', '.join(hit)}" if hit else "No retired song matches.")
    elif cmd == "due":
        print(_due_list())
    elif cmd == "ok" and len(sys.argv) > 2:
        print("\n".join(approve(sys.argv[2:])))
    else:
        raise SystemExit(__doc__)
