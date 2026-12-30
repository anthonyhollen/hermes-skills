"""
profiling_pause.py — v2.27 profiling pause: listening that must not shape DJ Hermes.

User 2026-12-10: "pause Spotify song profiling so that whatever songs I listen to
would not be considered as a candidate for the daily 3am playlist refresh, until
I turn the profiling back on" (+ ignore whole playlists, e.g. Christmas / kids).

Model: pause WINDOWS (profiling_pause) and ignored CONTEXTS (profiling_rule) are
applied when the data is READ, never when it is recorded. Polls lag up to ~3 h
and every refresh re-scores 7 days of history, so a flag checked at 03:00 would
be wrong; windows can also be backdated ("I forgot") and undone (the plays count
again). A timed pause is just a window whose end lies in the future — no job.

A play is hidden when any part of it [end − listened, end] overlaps a window, or
it was played from an ignored context. Hidden plays are invisible to every TASTE
reader — favourites, loved library / throwbacks, DeepSeek profile + feedback,
skip cooldown / demotion / retirement / bans, the skip report — via
db.profiled_play_events and the skip_signal rebuild filter. They still count as
"heard" (raw play_events / play_segment), so they never return as new music.

CLI (run from src/, or ~/.hermes/scripts/spotify_profiling.py; /profiling in Discord):
  off [3h | for 90m | until 21:00] [since 17:40 | since 30m] [note <text>]
  on [since 20m]      status      log [n]      undo
  ignore <playlist link> [label]      unignore <link | number>
  slow [number | undo]                v2.30: never play that song again (song_label.py)
Stdlib only (no token, network or PyYAML): it must answer within the gateway's
quick-command budget even when Spotify or the DB's other users are slow.
"""

import json
import re
import sqlite3
import sys
from datetime import datetime, timedelta, timezone

import db
import post_call
import song_label

SGT = timezone(timedelta(hours=8))
MIN_MS = 60 * 1000
HOUR_MS = 60 * MIN_MS
DAY_MS = 24 * HOUR_MS
MAX_SPAN_MS = 30 * DAY_MS          # longest timed pause / furthest backdate
OPEN_END = 9000000000000000000     # = db.PROFILED_VIEW_SQL's open end
PLAYLIST_ID = "4y4Fd7Pg52Ubi0zqJBNJnm"   # = refresher.PLAYLIST_ID (DJ Hermes — never ignorable)
PLAYLIST_URI = f"spotify:playlist:{PLAYLIST_ID}"
SEG_MIN_LISTEN_MS = 5000
DISCORD_MAX = 1900                 # one Discord message (2000) with room to spare           # an exposure shorter than this is not "a play" in the counts
NOW_PLAYING_MS = 90 * 1000         # an older sampler heartbeat says nothing about "now"
PAUSED_NOW_MS = 10 * MIN_MS        # a song paused longer than this is no longer "the one playing"
SLOW_LIST_N = 10                   # plays `slow` lists when nothing is playing
SLOW_LIST_MIN_LISTEN_MS = 1000     # a song left after a second or two is still one you may mean
SLOW_LIST_TTL_MS = 12 * HOUR_MS    # `slow 3` = the third of the list last shown, this long


class UsageError(ValueError):
    """A command the parser refuses — the message is the user-facing reply."""


def _now_ms() -> int:
    return int(datetime.now(timezone.utc).timestamp() * 1000)


# ── the mask (what taste readers hide) ───────────────────────────────────────

class Mask:
    """Pause windows + ignored contexts, loaded once per caller. Same rule as
    db.PROFILED_VIEW_SQL: hidden = (lo, hi] overlaps [start, end) or the context
    is ignored."""

    def __init__(self, windows: list[tuple[int, int | None]], contexts: set[str]):
        self.windows = [(s, OPEN_END if e is None else e) for s, e in windows]
        self.contexts = set(contexts)

    def __bool__(self) -> bool:
        return bool(self.windows or self.contexts)

    def paused(self, lo: int, hi: int) -> bool:
        return any(hi > s and lo < e for s, e in self.windows)

    def hides(self, lo: int, hi: int, context_uri: str | None = None) -> bool:
        return (context_uri is not None and context_uri in self.contexts) or self.paused(lo, hi)

    def hides_event(self, ev: dict) -> bool:
        """A play_events row (dict from db._row_to_event)."""
        listened = ev.get("ms_played")
        if listened is None:
            listened = ev.get("duration_ms") or 0
        return self.hides(ev["played_at"] - listened, ev["played_at"], ev.get("context_uri"))

    def hides_signal(self, row: dict) -> bool:
        """A skip_signal row judged on its own interval (rows with no recorded play)."""
        span = row.get("exposure_hi_ms") or row.get("exposure_ms") or row.get("duration_ms") or 0
        return self.hides(row["at_ms"] - span, row["at_ms"], row.get("context_uri"))


def load_mask() -> Mask:
    """The current mask; an empty one when the tables don't exist yet (a DB copy
    from before v2.27 that never ran init_db)."""
    try:
        with db.get_conn() as conn:
            windows = conn.execute("SELECT start_ms, end_ms FROM profiling_pause").fetchall()
            contexts = {r[0] for r in conn.execute(
                "SELECT value FROM profiling_rule WHERE kind = 'context'")}
    except sqlite3.OperationalError as e:
        if "no such table" not in str(e):
            raise
        return Mask([], set())
    return Mask([(s, e) for s, e in windows], contexts)


def filter_signals(rows: list[dict], events: list[dict], mask: Mask | None = None) -> tuple[list[dict], int]:
    """skip_signal rows minus the hidden ones → (kept, dropped). A row tied to a
    recorded play follows that play's verdict (so a play and its signal always
    agree); any other row is judged on its own interval and context."""
    mask = load_mask() if mask is None else mask
    if not mask:
        return rows, 0
    keys = {(e["track_id"], e["played_at"]) for e in events}
    hidden = {(e["track_id"], e["played_at"]) for e in events if mask.hides_event(e)}
    kept = []
    for r in rows:
        pa = r.get("played_at")
        key = (r["track_id"], pa) if pa is not None else None
        if key is not None and key in keys:
            if key in hidden or (r.get("context_uri") in mask.contexts):
                continue
        elif mask.hides_signal(r):
            continue
        kept.append(r)
    return kept, len(rows) - len(kept)


# ── state ────────────────────────────────────────────────────────────────────

def windows(limit: int | None = None) -> list[dict]:
    """Pause windows, newest start first."""
    sql = "SELECT pause_id, start_ms, end_ms, created_at, origin, note FROM profiling_pause " \
          "ORDER BY start_ms DESC, pause_id DESC"
    if limit:
        sql += f" LIMIT {int(limit)}"
    with db.get_conn() as conn:
        rows = conn.execute(sql).fetchall()
    return [dict(zip(("pause_id", "start_ms", "end_ms", "created_at", "origin", "note"), r)) for r in rows]


def active(now_ms: int | None = None) -> dict | None:
    """The window covering now (the latest-ending one if several), or None."""
    now = now_ms or _now_ms()
    live = [w for w in windows() if w["start_ms"] <= now and (w["end_ms"] is None or w["end_ms"] > now)]
    if not live:
        return None
    return max(live, key=lambda w: OPEN_END if w["end_ms"] is None else w["end_ms"])


def rules() -> list[dict]:
    with db.get_conn() as conn:
        rows = conn.execute("SELECT rule_id, kind, value, label, created_at FROM profiling_rule "
                            "ORDER BY rule_id").fetchall()
    return [dict(zip(("rule_id", "kind", "value", "label", "created_at"), r)) for r in rows]


def plays_in(lo: int, hi: int | None, now_ms: int | None = None) -> int:
    """Plays inside [lo, hi): recorded plays that overlap it, plus sampler
    exposures (≥ 5 s) Spotify has not recorded yet (polls lag up to ~3 h)."""
    hi = min(hi or OPEN_END, now_ms or _now_ms())
    if hi <= lo:
        return 0
    m = Mask([(lo, hi)], set())
    events = [e for e in db.get_events_since(lo - DAY_MS) if m.hides_event(e)]
    segs = [s for s in db.get_segments_since(lo)
            if s.get("first_seen", 0) < hi and (s.get("listened_hi") or 0) >= SEG_MIN_LISTEN_MS]
    n = len(events)
    for s in segs:
        if not any(e["track_id"] in (s.get("track_id"), s.get("linked_from"))
                   and abs(e["played_at"] - s["exit_hi"]) <= 60000 for e in events):
            n += 1
    return n


def banner_info(now_ms: int | None = None) -> dict:
    """For the 03:00 banner / run_log: the current pause (if any) and windows that
    ended in the last 24 h. Never raises (a bonus line must not cost the refresh)."""
    now = now_ms or _now_ms()
    try:
        cur = active(now)
        out = {"paused": cur is not None, "rules": len(rules())}
        if cur:
            out.update(since_ms=cur["start_ms"], until_ms=cur["end_ms"], plays=plays_in(cur["start_ms"], now, now))
        recent = [w for w in windows() if w["end_ms"] is not None and now - DAY_MS < w["end_ms"] <= now]
        out["recent"] = [{"start_ms": w["start_ms"], "end_ms": w["end_ms"],
                          "plays": plays_in(w["start_ms"], w["end_ms"], now)} for w in recent]
        return out
    except Exception as e:                      # noqa: BLE001 — reported, never fatal
        return {"error": f"{type(e).__name__}: {e}"}


# ── time parsing (SGT) ───────────────────────────────────────────────────────

_DUR_RE = re.compile(r"^(?:(\d+)d)?(?:(\d+)h)?(?:(\d+)m(?:in)?)?$")
_CLOCK_RE = re.compile(r"^(\d{1,2})(?::(\d{2}))?(am|pm)?$")
_DATE_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})$")


def parse_duration(tok: str) -> int | None:
    m = _DUR_RE.match(tok.lower())
    if not m or not any(m.groups()):
        return None
    d, h, mi = (int(x or 0) for x in m.groups())
    ms = d * DAY_MS + h * HOUR_MS + mi * MIN_MS
    return ms or None


def _clock(tok: str) -> tuple[int, int] | None:
    m = _CLOCK_RE.match(tok.lower())
    if not m or (m.group(2) is None and m.group(3) is None):
        return None                               # a bare number is not a time
    h, mi, ap = int(m.group(1)), int(m.group(2) or 0), m.group(3)
    if ap:
        if not 1 <= h <= 12:
            return None
        h = h % 12 + (12 if ap == "pm" else 0)
    if h > 23 or mi > 59:
        return None
    return h, mi


def _at(day: datetime, hm: tuple[int, int]) -> int:
    return int(day.replace(hour=hm[0], minute=hm[1], second=0, microsecond=0).timestamp() * 1000)


def parse_time(toks: list[str], now_ms: int, *, after: int | None = None) -> tuple[int, int]:
    """Read one time from toks → (unix ms, tokens used). Forms: 30m / 2h (a span:
    from now with `after`, before now without), HH:MM / 9pm / 9:30pm,
    today|tomorrow|yesterday HH:MM, YYYY-MM-DD HH:MM. A day-less clock means the
    first such time after `after` (until) or the latest one up to now (since)."""
    if not toks:
        raise UsageError("a time is missing")
    span, used = _durations(toks)          # "2h 30m" = 150 min
    if span:
        return (now_ms + span if after is not None else now_ms - span), used
    today = datetime.fromtimestamp(now_ms / 1000, SGT)
    first, used, day = toks[0].lower(), 1, None
    if first in ("today", "tomorrow", "yesterday"):
        day = today + timedelta(days={"today": 0, "tomorrow": 1, "yesterday": -1}[first])
    elif _DATE_RE.match(first):
        y, mo, d = (int(x) for x in _DATE_RE.match(first).groups())
        try:
            day = today.replace(year=y, month=mo, day=d)
        except ValueError:
            raise UsageError(f"'{toks[0]}' is not a date")
    if day is not None:
        if len(toks) < 2 or _clock(toks[1]) is None:
            raise UsageError(f"'{toks[0]}' needs a time after it, e.g. '{toks[0]} 18:00'")
        return _at(day, _clock(toks[1])), 2
    hm = _clock(first)
    if hm is None:
        raise UsageError(f"'{toks[0]}' is not a time or a duration (try 21:00, 9pm, 30m, 2h)")
    if after is not None:                          # until: the first such time after the start
        t = _at(datetime.fromtimestamp(after / 1000, SGT), hm)
        return (t if t > after else t + DAY_MS), used
    t = _at(today, hm)                              # since: the latest such time up to now
    return (t if t <= now_ms else t - DAY_MS), used


def parse_spotify_uri(tok: str) -> str | None:
    """open.spotify.com/{playlist|album|artist}/<id>?si=… or spotify:{kind}:<id> → URI."""
    m = re.match(r"^(?:https?://)?open\.spotify\.com/(?:intl-[a-z-]+/)?(playlist|album|artist)/([A-Za-z0-9]{10,40})", tok)
    if m:
        return f"spotify:{m.group(1)}:{m.group(2)}"
    m = re.match(r"^spotify:(playlist|album|artist):([A-Za-z0-9]{10,40})$", tok)
    return f"spotify:{m.group(1)}:{m.group(2)}" if m else None


# ── formatting ───────────────────────────────────────────────────────────────

def fmt_when(ms: int, now_ms: int) -> str:
    t, n = datetime.fromtimestamp(ms / 1000, SGT), datetime.fromtimestamp(now_ms / 1000, SGT)
    if t.date() == n.date():
        return t.strftime("%H:%M")
    if abs((t.date() - n.date()).days) < 7:
        return t.strftime("%a %H:%M")
    return t.strftime("%-d %b %H:%M")


def fmt_range(a: int, b: int, now_ms: int, sep: str = "–") -> str:
    """Start–end, with a day on the end whenever it falls on another day than the start
    (a bare clock is read as today: "Wed 04:00–04:00" → "Wed 04:00–today 04:00")."""
    ta, tb = (datetime.fromtimestamp(x / 1000, SGT) for x in (a, b))
    end = fmt_when(b, now_ms)
    if ta.date() != tb.date() and ":" in end[:3]:          # fmt_when gave a bare HH:MM
        n = datetime.fromtimestamp(now_ms / 1000, SGT).date()
        day = {0: "today", 1: "tomorrow", -1: "yesterday"}.get((tb.date() - n).days, tb.strftime("%a"))
        end = f"{day} {end}"
    return f"{fmt_when(a, now_ms)}{sep}{end}"


def fmt_span(ms: int) -> str:
    mins = max(0, int(ms // MIN_MS))
    d, h, m = mins // 1440, mins % 1440 // 60, mins % 60
    if d:
        return f"{d}d {h}h" if h else f"{d}d"
    if h:
        return f"{h}h {m}m" if m else f"{h}h"
    return f"{m}m"


def _plays(n: int) -> str:
    return f"{n} play{'s' if n != 1 else ''}"


def _window_text(w: dict, now: int) -> str:
    end = w["end_ms"]
    if end is None:
        span = f"since {fmt_when(w['start_ms'], now)} (open)"
    elif end > now:
        span = f"{fmt_range(w['start_ms'], end, now, ' → ')} (auto-on)"
    else:
        span = fmt_range(w["start_ms"], end, now)
    note = f" — {w['note']}" if w.get("note") else ""
    return f"{span} · {_plays(plays_in(w['start_ms'], end, now))} ignored{note}"


def banner_line(info: dict | None, now_ms: int | None = None) -> str:
    """The 03:00 banner's ⏸ line from banner_info() ('' when nothing to say). While
    paused it doubles as the daily reminder of a forgotten pause."""
    if not info or info.get("error"):
        return ""
    now = now_ms or _now_ms()
    if info.get("paused") and info.get("since_ms"):
        since = info["since_ms"]
        until = (f" · back on automatically {fmt_when(info['until_ms'], now)}"
                 if info.get("until_ms") else " — /profiling on to resume")
        return (f"⏸ Profiling off since {fmt_when(since, now)} ({fmt_span(now - since)}) · "
                f"{_plays(info.get('plays') or 0)} ignored{until}")
    recent = info.get("recent") or []
    if recent:
        n = sum(w.get("plays") or 0 for w in recent)
        spans = ", ".join(fmt_range(w["start_ms"], w["end_ms"], now) for w in recent[:2])
        return f"⏸ {_plays(n)} ignored (profiling off {spans}{', …' if len(recent) > 2 else ''})"
    return ""


def inactive_text(info: dict | None, anchor_ms: int | None) -> str:
    """Away-mode wording when the 'silence' is hidden listening, not absence
    ('' = use the normal "No listening since" text)."""
    if not info or not info.get("inactive_hidden"):
        return ""
    when = ""
    if isinstance(anchor_ms, int):
        when = " since " + datetime.fromtimestamp(anchor_ms / 1000, SGT).strftime("%-d %b")
    why = "profiling has been off" if info.get("paused") else "your listening was paused / from ignored playlists"
    return (f"ℹ️ Nothing counted{when} ({why}) — playlist built from your favourites "
            f"before that, no new music.")


HELP = ("Usage: /profiling off [3h | until 21:00] [since 17:40 | since 30m] [note <text>] · "
        "on [since 20m] · status · log · undo · ignore <playlist link> [label] · unignore <link or number> · "
        "slow [number | undo] (the song playing now, or one of the last played: never play it again) · "
        "from the 03:00 post: ok <letters> (bring those songs back) · slow <letters> · ask (ask me again)")


# ── slow songs (v2.30, song_label.py) ────────────────────────────────────────

def _as_song(s: dict, at_ms: int) -> dict:
    """A sampler segment (open or closed) as a markable song."""
    return {"track_id": s.get("track_id"), "linked_from": s.get("linked_from"), "name": s.get("name"),
            "artist_ids": [a for a in (s.get("artist_ids") or []) if a],
            "artist_names": [a for a in (s.get("artists") or []) if a], "at_ms": at_ms}


def _title(p: dict) -> str:
    who = ", ".join((p.get("artist_names") or [])[:2])
    name = (p.get("name") or p["track_id"])[:60]
    return f"{name} — {who[:40]}" if who else name


def now_playing(now: int) -> dict | None:
    """The song on the player, only while the sampler's heartbeat is fresh."""
    hb = db.get_sampler_state("heartbeat") or {}
    seen = min(hb.get("t") or 0, hb.get("last_ok") or 0)    # last_ok: the newest sample that answered
    if now - seen >= NOW_PLAYING_MS or hb.get("status") not in ("playing", "paused"):
        return None
    s = (db.get_sampler_state("segmenter") or {}).get("open")
    if not s or not s.get("track_id"):
        return None
    if hb["status"] == "paused" and now - (s.get("last_play_t") or 0) > PAUSED_NOW_MS:
        return None                                         # left paused: list instead
    return _as_song(s, now)


def recent_plays(n: int = SLOW_LIST_N) -> list[dict]:
    """The last n different songs, newest first: the sampler's open and closed
    exposures, plus recorded plays it missed. Raw (a paused play counts: the
    mark is the listener's own call)."""
    plays = []
    s = (db.get_sampler_state("segmenter") or {}).get("open")
    if s and s.get("track_id"):             # stopped on it: not closed for up to 2 h
        plays.append(_as_song(s, s.get("last_play_t") or s.get("last_seen") or 0))
    with db.get_conn() as conn:
        segs = conn.execute("SELECT data FROM play_segment ORDER BY exit_hi DESC LIMIT ?", (n * 6,)).fetchall()
        events = conn.execute("SELECT track_id, played_at FROM play_events ORDER BY played_at DESC LIMIT ?",
                              (n * 6,)).fetchall()
    for (data,) in segs:
        d = json.loads(data)
        if (d.get("listened_hi") or 0) >= SLOW_LIST_MIN_LISTEN_MS:
            plays.append(_as_song(d, d.get("exit_hi") or 0))
    stored = song_label.describe([t for t, _ in events])
    plays += [dict(stored[t], linked_from=None, at_ms=at) for t, at in events if t in stored]
    out, seen = [], set()
    for p in sorted(plays, key=lambda p: -p["at_ms"]):
        keys = {p["track_id"], p.get("linked_from"), song_label.track_sig(p)} - {None}
        if not keys & seen:
            out.append(p)
        seen |= keys
        if len(out) >= n:
            break
    return out


def _mark_slow(p: dict, now: int, origin: str) -> str:
    # a relinked song plays under one ID and sits on the playlist under the other
    tracks = [p] + ([dict(p, track_id=p["linked_from"])] if p.get("linked_from") else [])
    if not song_label.mark_slow(tracks, now, origin):
        return f"🐢 {_title(p)} is already marked slow."
    return (f"🐢 Marked slow: {_title(p)}. It won't be put on a playlist again (from the next refresh). "
            "/profiling slow undo to reverse.")


def _called(letters: list[str], now: int) -> list[dict]:
    """The songs the 03:00 post lettered; all or nothing."""
    songs, missing = post_call.lookup(letters, now)
    if missing:
        raise UsageError(f"No song {', '.join(missing)} in the recent posts. Nothing changed.")
    return songs


def cmd_ok(toks: list[str], now: int, origin: str) -> str:
    letters = post_call.parse_letters(toks)
    if not letters:
        raise UsageError("Use '/profiling ok A C' with the letters from the 03:00 post.")
    songs = _called(letters, now)
    wrong = [letter for letter, s in zip(letters, songs) if s.get("kind") == "slow"]
    if wrong:           # skipped yesterday, not waiting: an ok would place nothing for a month
        raise UsageError(f"{', '.join(wrong)} is under 'Too slow for the car?', so there is nothing to approve "
                         f"(/profiling slow {' '.join(wrong)} stops it). Nothing changed.")
    for s in songs:
        song_label.mark_ok(s, now, origin)
    post_call.answered()
    return (f"✅ Approved: {'; '.join(_title(s) for s in songs)}. From the next refresh they come back "
            "one a day, longest wait first.")


def cmd_ask(now: int) -> str:
    post_call.answered()
    return "👍 I'll ask about old favourites again from the next post."


def cmd_slow(toks: list[str], now: int, origin: str) -> str:
    letters = post_call.parse_letters(toks)
    if letters:                                     # songs lettered in the 03:00 post
        songs = _called(letters, now)
        # one stamp: 'slow undo' reverses this reply's songs together
        fresh = [s for s in songs if song_label.mark_slow([s], now, origin)]
        post_call.answered()
        if not fresh:
            return f"🐢 Already marked slow: {'; '.join(_title(s) for s in songs)}. Nothing changed."
        return (f"🐢 Marked slow: {'; '.join(_title(s) for s in fresh)}. Not on a playlist again "
                "(from the next refresh). /profiling slow undo to reverse.")
    word = toks[0].lower() if toks else ""
    if len(toks) > 1 or not (word in ("", "undo") or re.fullmatch(r"\d{1,2}", word)):
        raise UsageError("Use '/profiling slow', '/profiling slow 3' or '/profiling slow undo'.")
    if word == "undo":
        undone = song_label.undo_slow()
        if not undone:
            return "Nothing to undo — no song is marked slow."
        back = " (approved again)" if undone[0]["prev_label"] == song_label.OK else ""
        titles = "; ".join(dict.fromkeys(_title(u) for u in undone))
        return f"↩️ No longer marked slow: {titles}{back}."
    if not word:
        playing = now_playing(now)
        if playing:
            return _mark_slow(playing, now, origin)
        plays = recent_plays()
        if not plays:
            return "Nothing is playing and no plays are stored yet."
        db.set_sampler_state("slow_list", {"at": now, "plays": plays})     # numbers stay put
        marks = song_label.load()
        return "\n".join(["Nothing is playing. Last songs played — /profiling slow <number> marks one:"]
                         + [f"  {i}. {_title(p)} ({fmt_when(p['at_ms'], now)})"
                            + (" · marked slow" if marks.label(p) == song_label.SLOW else "")
                            for i, p in enumerate(plays, 1)])
    shown = db.get_sampler_state("slow_list") or {}
    plays = (shown.get("plays") if now - (shown.get("at") or 0) < SLOW_LIST_TTL_MS else None) or recent_plays()
    if not 1 <= int(word) <= len(plays):
        raise UsageError(f"There is no song {word}: {len(plays)} are listed.")
    return _mark_slow(plays[int(word) - 1], now, origin)


# ── commands ─────────────────────────────────────────────────────────────────

def _changes_since(start: int) -> str:
    """Bans / retirements the last refreshes made since a backdated start — they
    stick (the next refresh fixes scores, not these), so point at the undo."""
    try:
        with db.get_conn() as conn:
            bans = conn.execute("SELECT COUNT(*) FROM blocklist WHERE banned_at >= ?", (start,)).fetchone()[0]
            has = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='track_retired'").fetchone()
            ret = conn.execute("SELECT COUNT(*) FROM track_retired WHERE retired_at >= ? AND cleared_at IS NULL",
                               (start,)).fetchone()[0] if has else 0
    except sqlite3.OperationalError:
        return ""
    parts = []
    if bans:
        parts.append(f"{bans} auto-ban{'s' if bans != 1 else ''} (see troubleshooting.md to unblock)")
    if ret:
        parts.append(f"{ret} retirement{'s' if ret != 1 else ''} (`rotation.py unretire`)")
    return (" Made since then and NOT undone automatically: " + ", ".join(parts) + ".") if parts else ""


def _last_refresh_ms() -> int | None:
    try:
        with db.get_conn() as conn:
            r = conn.execute("SELECT MAX(applied_at) FROM playlist_version").fetchone()
        return r[0] if r else None
    except sqlite3.OperationalError:
        return None


def _durations(toks: list[str]) -> tuple[int, int]:
    """Consecutive duration tokens summed ("1h 30m" = 90 min) → (ms, tokens used)."""
    total, used = 0, 0
    while used < len(toks) and parse_duration(toks[used]):
        total += parse_duration(toks[used])
        used += 1
    return total, used


def cmd_off(toks: list[str], now: int, origin: str) -> str:
    start, end, span, note, explicit_start = now, None, None, None, False
    i = 0

    def set_span(value):
        nonlocal span
        if span is not None:
            raise UsageError("give one end only — a duration (3h) or 'until <time>', not both")
        span = value

    while i < len(toks):
        t = toks[i].lower()
        if t == "note":
            note = " ".join(toks[i + 1:]).strip() or None
            break
        if t.startswith("note:"):
            note = " ".join([toks[i][5:]] + toks[i + 1:]).strip() or None
            break
        if t == "since":
            if explicit_start:
                raise UsageError("give 'since' once")
            start, used = parse_time(toks[i + 1:], now)
            explicit_start = True
            i += 1 + used
        elif t == "until":
            if i + 1 >= len(toks):
                raise UsageError("'until' needs a time, e.g. 'until 21:00'")
            _, used = parse_time(toks[i + 1:], now, after=now)    # validate + count tokens now
            set_span(("until", toks[i + 1:i + 1 + used]))
            i += 1 + used
        elif t == "for":
            d, used = _durations(toks[i + 1:])
            if not used:
                raise UsageError("'for' needs a duration, e.g. 'for 2h'")
            set_span(("for", d))
            i += 1 + used
        elif parse_duration(t):
            d, used = _durations(toks[i:])
            set_span(("for", d))
            i += used
        elif _clock(t) or t in ("today", "tomorrow"):          # "off 21:00" = "off until 21:00"
            _, used = parse_time(toks[i:], now, after=now)
            set_span(("until", toks[i:i + used]))
            i += used
        else:
            raise UsageError(f"I don't understand '{toks[i]}'. {HELP}")
    if start > now:
        raise UsageError("'since' must be in the past — to pause later, run /profiling off then")
    if now - start > MAX_SPAN_MS:
        raise UsageError("backdating is limited to 30 days")
    if span and span[0] == "for":
        end = start + span[1]
    elif span:
        end, _ = parse_time(span[1], now, after=start)
    if end is not None:
        if end <= start:
            raise UsageError("the end must be after the start")
        if end - start > MAX_SPAN_MS:
            raise UsageError("a timed pause can last at most 30 days (or leave the end off: until you turn it on)")

    # check + write in ONE write transaction: a double-tapped command can't stack two
    # open windows, and no other connection is opened while the lock is held
    unchanged = False
    with db.get_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        rows = conn.execute("SELECT pause_id, start_ms, end_ms, created_at, origin, note FROM profiling_pause "
                            "WHERE start_ms <= ? AND (end_ms IS NULL OR end_ms > ?)", (now, now)).fetchall()
        live = [dict(zip(("pause_id", "start_ms", "end_ms", "created_at", "origin", "note"), r)) for r in rows]
        cur = max(live, key=lambda x: OPEN_END if x["end_ms"] is None else x["end_ms"]) if live else None
        if cur and (end is None or end > now):
            # already off: change the running window instead of stacking another
            new_start = min(cur["start_ms"], start) if explicit_start else cur["start_ms"]
            new_end = end if span else cur["end_ms"]
            new_note = note or cur["note"]
            if new_start == cur["start_ms"] and new_end == cur["end_ms"] and new_note == cur["note"]:
                unchanged, w = True, cur
            else:
                conn.execute("UPDATE profiling_pause SET start_ms=?, end_ms=?, note=? WHERE pause_id=?",
                             (new_start, new_end, new_note, cur["pause_id"]))
                w = {**cur, "start_ms": new_start, "end_ms": new_end, "note": new_note}
            lead = "⏸ Pause updated"
        else:
            conn.execute("INSERT INTO profiling_pause (start_ms, end_ms, created_at, origin, note) VALUES (?,?,?,?,?)",
                         (start, end, now, origin, note))
            w = {"start_ms": start, "end_ms": end, "note": note}
            lead = "⏸ Profiling OFF"
    # the reply describes what is STORED (w), computed after the commit
    if unchanged:
        return f"⏸ Already off — {_window_text(w, now)}. /profiling on to resume."
    if w["end_ms"] is not None and w["end_ms"] <= now:
        msg = (f"⏸ Ignoring a past window: {_window_text(w, now)}. "
               "Those plays won't shape DJ Hermes from the next refresh.")
    else:
        if w["end_ms"] is None:
            msg = (f"{lead} since {fmt_when(w['start_ms'], now)} — what you play now won't shape DJ Hermes. "
                   "/profiling on to resume.")
        else:
            msg = (f"{lead}: {fmt_range(w['start_ms'], w['end_ms'], now, ' → ')} "
                   f"(back on automatically) — what you play now won't shape DJ Hermes.")
        if w.get("note") and note:
            msg += f" Note: {w['note']}."
        if w["start_ms"] < now - MIN_MS:
            msg += f" {_plays(plays_in(w['start_ms'], w['end_ms'], now))} in it so far."
    last = _last_refresh_ms()
    if w["start_ms"] < now - MIN_MS and last and w["start_ms"] < last:
        msg += _changes_since(w["start_ms"])
    return msg


def cmd_on(toks: list[str], now: int) -> str:
    at = now
    if toks:
        if toks[0].lower() != "since":
            raise UsageError(f"I don't understand '{toks[0]}'. Use '/profiling on' or '/profiling on since 20m'.")
        at, used = parse_time(toks[1:], now)
        if 1 + used != len(toks):
            raise UsageError(f"I don't understand '{toks[1 + used]}'.")
        if at > now:
            raise UsageError("'since' must be in the past")
    # every window overlapping [at, now]: one that began after `at` never should have
    # happened (deleted), one that began before it now ends at `at`
    hit = [w for w in windows() if w["start_ms"] <= now and (w["end_ms"] is None or w["end_ms"] > at)]
    if not hit:
        return "▶️ Profiling is already ON."
    lines, closed = [], []
    with db.get_conn() as conn:
        for w in hit:
            if at <= w["start_ms"]:
                conn.execute("DELETE FROM profiling_pause WHERE pause_id=?", (w["pause_id"],))
                lines.append("cancelled the pause from " + fmt_when(w["start_ms"], now))
            else:
                conn.execute("UPDATE profiling_pause SET end_ms=? WHERE pause_id=?", (at, w["pause_id"]))
                closed.append(w)
    # counted after the commit: a second connection inside the write transaction would block on it
    for w in closed:
        lines.append(f"paused {fmt_span(at - w['start_ms'])}, "
                     f"{_plays(plays_in(w['start_ms'], at, now))} ignored")
    when = "" if at == now else f" since {fmt_when(at, now)}"
    return f"▶️ Profiling ON{when} — " + "; ".join(lines) + "."


def cmd_status(now: int) -> str:
    cur = active(now)
    rl = rules()
    tail = f" · ignoring {len(rl)} playlist{'s' if len(rl) != 1 else ''} (/profiling log)" if rl else ""
    if cur:
        until = (f" · back on automatically {fmt_when(cur['end_ms'], now)}" if cur["end_ms"] else
                 " · until you turn it on")
        note = f" — {cur['note']}" if cur.get("note") else ""
        return (f"⏸ Profiling OFF since {fmt_when(cur['start_ms'], now)} ({fmt_span(now - cur['start_ms'])})"
                f"{until} · {_plays(plays_in(cur['start_ms'], now, now))} ignored so far{note}{tail}")
    past = [w for w in windows() if w["end_ms"] is not None and w["end_ms"] <= now]
    last = f" · last pause {_window_text(past[0], now)}" if past else ""
    return f"▶️ Profiling ON{last}{tail}"


def cmd_log(toks: list[str], now: int) -> str:
    n = 5
    if toks:
        if not toks[0].isdigit() or len(toks) > 1:
            raise UsageError("Use '/profiling log' or '/profiling log 10'.")
        n = max(1, min(int(toks[0]), 30))
    ws = windows(n)
    out = ["Pauses (newest first):" if ws else "No pauses yet."]
    out += [f"  • {_window_text(w, now)}" for w in ws]
    rl = rules()
    if rl:
        out.append("Ignored playlists:")
        out += [f"  {r['rule_id']}. {r['label'] or r['value']} ({r['value']})" for r in rl]
    text = "\n".join(out)
    return text if len(text) <= DISCORD_MAX else text[:DISCORD_MAX - 20].rsplit("\n", 1)[0] + "\n  … (more)"


def cmd_undo(now: int) -> str:
    with db.get_conn() as conn:
        row = conn.execute("SELECT pause_id, start_ms, end_ms, created_at, origin, note FROM profiling_pause "
                           "ORDER BY created_at DESC, pause_id DESC LIMIT 1").fetchone()
    if not row:
        return "Nothing to undo — there are no pauses."
    w = dict(zip(("pause_id", "start_ms", "end_ms", "created_at", "origin", "note"), row))
    text = _window_text(w, now)
    with db.get_conn() as conn:
        conn.execute("DELETE FROM profiling_pause WHERE pause_id=?", (w["pause_id"],))
    return f"↩️ Removed the pause {text.replace(' ignored', '')} — those plays count again from the next refresh."


def _context_plays(uri: str) -> int:
    with db.get_conn() as conn:
        return conn.execute("SELECT COUNT(*) FROM play_events WHERE context_uri = ?", (uri,)).fetchone()[0]


def cmd_ignore(toks: list[str], now: int) -> str:
    if not toks:
        raise UsageError("Use '/profiling ignore <playlist link> [label]' (Share → Copy link in Spotify).")
    uri = parse_spotify_uri(toks[0])
    if not uri:
        raise UsageError(f"'{toks[0]}' is not a Spotify playlist, album or artist link.")
    if uri == PLAYLIST_URI:
        raise UsageError("That's the DJ Hermes playlist itself — ignoring it would hide almost everything. "
                         "Use '/profiling off' for a while instead.")
    label = " ".join(toks[1:]).strip() or None
    with db.get_conn() as conn:
        cur = conn.execute("INSERT OR IGNORE INTO profiling_rule (kind, value, label, created_at) VALUES (?,?,?,?)",
                           ("context", uri, label, now))
        added = cur.rowcount
        if not added and label:
            conn.execute("UPDATE profiling_rule SET label=? WHERE kind='context' AND value=?", (label, uri))
    n = _context_plays(uri)
    name = label or uri
    if not added:
        return f"🙈 Already ignoring {name}."
    return (f"🙈 Ignoring {name}: songs played from it never shape DJ Hermes "
            f"({_plays(n)} from it so far, hidden from the next refresh). /profiling unignore to undo.")


def cmd_unignore(toks: list[str], now: int) -> str:
    if len(toks) != 1:
        raise UsageError("Use '/profiling unignore <playlist link>' or the number from '/profiling log'.")
    rl = rules()
    if toks[0].isdigit():
        match = [r for r in rl if r["rule_id"] == int(toks[0])]
    else:
        uri = parse_spotify_uri(toks[0])
        if not uri:
            raise UsageError(f"'{toks[0]}' is not a Spotify link or a number from '/profiling log'.")
        match = [r for r in rl if r["value"] == uri]
    if not match:
        return "That playlist isn't ignored (see /profiling log)."
    r = match[0]
    with db.get_conn() as conn:
        conn.execute("DELETE FROM profiling_rule WHERE rule_id=?", (r["rule_id"],))
    return (f"👀 No longer ignoring {r['label'] or r['value']} — its "
            f"{_plays(_context_plays(r['value']))} count again from the next refresh.")


def run(argv: list[str], now_ms: int | None = None, origin: str = "cli") -> tuple[int, str]:
    """(exit code, one reply) — exit 0 for answers, 2 for usage errors."""
    now = now_ms or _now_ms()
    toks = [t for t in argv if t.strip()]
    if len(toks) == 1 and " " in toks[0]:            # the plugin passes the args box as one string
        toks = toks[0].split()
    if toks and toks[0].startswith("--origin="):
        origin, toks = toks[0].split("=", 1)[1] or origin, toks[1:]
    verb = toks[0].lower() if toks else "status"
    rest = toks[1:]
    try:
        if verb in ("off", "pause", "stop"):
            return 0, cmd_off(rest, now, origin)
        if verb in ("on", "resume", "start"):
            return 0, cmd_on(rest, now)
        if verb == "status":
            return 0, cmd_status(now)
        if verb in ("log", "history", "list"):
            return 0, cmd_log(rest, now)
        if verb == "undo":
            return 0, cmd_undo(now)
        if verb == "slow":
            return 0, cmd_slow(rest, now, origin)
        if verb == "ok":
            return 0, cmd_ok(rest, now, origin)
        if verb == "ask":
            return 0, cmd_ask(now)
        if verb == "ignore":
            return 0, cmd_ignore(rest, now)
        if verb in ("unignore", "unignore-playlist"):
            return 0, cmd_unignore(rest, now)
        if verb in ("help", "-h", "--help"):
            return 0, HELP
        raise UsageError(f"Unknown command '{toks[0]}'. {HELP}")
    except UsageError as e:
        return 2, f"⚠️ {e}"


def main() -> int:
    db.init_db()
    code, text = run(sys.argv[1:])
    print(text)
    return code


if __name__ == "__main__":
    sys.exit(main())
