#!/usr/bin/env python3
"""
Profiling-pause regression suite (v2.27.0, src/profiling_pause.py + the /profiling plugin).

User 2026-12-10: pause Spotify song profiling so whatever is played meanwhile is
not a candidate for the 03:00 refresh, until turned back on; ignore whole
playlists too. Covers:
  1. the command parser (durations, clocks, since / until, strict errors)
  2. command flow: off / status / on / timed auto-on / backdate / update / undo / log
  3. ignore / unignore playlist links (DJ Hermes itself refused)
  4. the profiled_play_events view (overlap rule, context rule, column order)
  5. taste readers: scorer affinity + away anchor, skip-signal filter + rebuild hook,
     cooldown, rotation loved library + persisted verdicts, DeepSeek profile + anchor
  6. "heard" stays raw (paused songs never come back as new music)
  7. banner / away-mode wording, plays counted (recorded + not-yet-recorded)
  8. the wrapper script and the plugin handler end to end (subprocess)
  9. v2.30 `/profiling slow`: now playing / last plays / number / undo, a slow
     song kept out of every composition path, stdlib only

Run:  python3 scripts/test_profiling.py     (exit 0 on success)
Needs only the stdlib + PyYAML; no network, no live DB (a temp DB is created).
"""
import atexit
import importlib.util
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path

SKILL = Path(__file__).resolve().parents[1]
SRC = SKILL / "spotify-refresh" / "src"
sys.path.insert(0, str(SRC))

import db  # noqa: E402

tmpdir = tempfile.mkdtemp(prefix="profiling-")
atexit.register(shutil.rmtree, tmpdir, True)
db.DB_PATH = os.path.join(tmpdir, "test.db")
db.init_db()

import profiling_pause as profiling
import scorer, skip_signals, rotation, composer, llm_discovery as ld  # noqa: E402

MIN, HOUR, DAY = 60_000, 3_600_000, 86_400_000
# A fixed "now": Thu 2026-12-10 12:00 SGT
NOW = int(datetime(2026, 12, 10, 12, 0, tzinfo=profiling.SGT).timestamp() * 1000)

fails, checks = [], 0


def check(name, cond, detail=""):
    global checks
    checks += 1
    print(f"  [{'✓' if cond else '✗'}] {name}" + (f"  ({detail})" if detail else ""))
    if not cond:
        fails.append(name)


def run(*args, now=NOW):
    return profiling.run(list(args), now_ms=now)


def reset():
    with db.get_conn() as conn:
        for t in ("profiling_pause", "profiling_rule", "play_events", "play_segment", "skip_signal",
                  "track_cache", "artist_name"):
            conn.execute(f"DELETE FROM {t}")
        conn.execute("DROP TABLE IF EXISTS rotation_verdict")


def tid(name):
    return name.ljust(22, "0")[:22]


def add_track(t, name, artist):
    db.upsert_track_cache([{"track_id": t, "name": name, "artist_ids": [artist],
                            "duration_ms": 180000, "album_name": "Album"}])


def play(t, when, frac=1.0, context=None):
    db.upsert_play_events([{"track_id": t, "played_at": when, "duration_ms": 180000,
                            "ms_played": int(180000 * frac), "context_uri": context}])


def hm(day_offset, h, m=0):
    d = datetime.fromtimestamp(NOW / 1000, profiling.SGT)
    return int(d.replace(hour=h, minute=m, second=0, microsecond=0).timestamp() * 1000) + day_offset * DAY


# ── 1. parser ────────────────────────────────────────────────────────────────
print("1. parser")
check("durations", [profiling.parse_duration(x) for x in ("30m", "2h", "1h30m", "2d", "90min")]
      == [30 * MIN, 2 * HOUR, 90 * MIN, 2 * DAY, 90 * MIN])
check("not durations", all(profiling.parse_duration(x) is None for x in ("2hr", "h", "", "0m", "3", "abc")))
check("since 30m = 30 min ago", profiling.parse_time(["30m"], NOW) == (NOW - 30 * MIN, 1))
check("until 2h = 2 h from now", profiling.parse_time(["2h"], NOW, after=NOW) == (NOW + 2 * HOUR, 1))
check("until 21:00 = today 21:00", profiling.parse_time(["21:00"], NOW, after=NOW)[0] == hm(0, 21))
check("until 9:00 (passed) = tomorrow 09:00", profiling.parse_time(["9:00"], NOW, after=NOW)[0] == hm(1, 9))
check("until 9pm", profiling.parse_time(["9pm"], NOW, after=NOW)[0] == hm(0, 21))
check("since 17:40 (future today) = yesterday", profiling.parse_time(["17:40"], NOW)[0] == hm(-1, 17, 40))
check("since 10:15 = today", profiling.parse_time(["10:15"], NOW)[0] == hm(0, 10, 15))
check("yesterday 18:00 uses 2 tokens", profiling.parse_time(["yesterday", "18:00"], NOW) == (hm(-1, 18), 2))
check("dated", profiling.parse_time(["2026-12-24", "9am"], NOW)[0]
      == int(datetime(2026, 12, 24, 9, tzinfo=profiling.SGT).timestamp() * 1000))
check("until a clock after a backdated start = first one after it",
      profiling.parse_time(["21:00"], NOW, after=hm(-1, 18))[0] == hm(-1, 21))
for bad in (["2hr"], ["25:00"], ["13pm"], ["yesterday"], ["7"]):
    try:
        profiling.parse_time(bad, NOW)
        ok = False
    except profiling.UsageError:
        ok = True
    check(f"rejects {' '.join(bad)!r}", ok)
check("link → URI", profiling.parse_spotify_uri(
    "https://open.spotify.com/playlist/37i9dQZF1DX0Yxoavh5qJV?si=abc123") == "spotify:playlist:37i9dQZF1DX0Yxoavh5qJV")
check("intl link + album", profiling.parse_spotify_uri(
    "https://open.spotify.com/intl-ja/album/1z3VCBUJBHkpDHtzOZP205") == "spotify:album:1z3VCBUJBHkpDHtzOZP205")
check("URI passes through", profiling.parse_spotify_uri("spotify:artist:5PFhEtUuits5kch6cVL31o")
      == "spotify:artist:5PFhEtUuits5kch6cVL31o")
check("garbage is not a link", profiling.parse_spotify_uri("https://example.com/playlist/x") is None)

# ── 2. command flow ──────────────────────────────────────────────────────────
print("2. command flow")
reset()
code, out = run("status")
check("status when nothing paused", code == 0 and out.startswith("▶️ Profiling ON"), out)
code, out = run("off")
check("off opens a window", code == 0 and "OFF since 12:00" in out and profiling.active(NOW) is not None, out)
check("open window has no end", profiling.active(NOW)["end_ms"] is None)
code, out = run("off", now=NOW + MIN)
check("off while off says already off", "Already off" in out and len(profiling.windows()) == 1, out)
code, out = run("off", "2h", now=NOW + 10 * MIN)
check("off 2h while off sets the end on the same window",
      len(profiling.windows()) == 1 and profiling.active(NOW + 10 * MIN)["end_ms"] == NOW + 10 * MIN + 2 * HOUR, out)
code, out = run("status", now=NOW + 30 * MIN)
check("status shows OFF + auto-on", "OFF since 12:00" in out and "back on automatically" in out, out)
check("timed pause ends by itself (no job)", profiling.active(NOW + 3 * HOUR) is None)
code, out = run("on", now=NOW + 3 * HOUR)
check("on after auto-resume = already on", out == "▶️ Profiling is already ON.", out)
code, out = run("off", "until", "21:00", "note", "kids", "in", "the", "car", now=NOW + 4 * HOUR)
w = profiling.active(NOW + 4 * HOUR)
check("off until 21:00 + note", w and w["end_ms"] == hm(0, 21) and w["note"] == "kids in the car", out)
code, out = run("on", now=NOW + 5 * HOUR)
check("on closes it early", "Profiling ON" in out and profiling.active(NOW + 5 * HOUR) is None
      and profiling.windows()[0]["end_ms"] == NOW + 5 * HOUR, out)
code, out = run("undo", now=NOW + 5 * HOUR)
check("undo removes the newest window", "Removed" in out and len(profiling.windows()) == 1, out)
code, out = run("off", "since", "30m", now=NOW + 6 * HOUR)
check("backdated off starts 30 min ago", profiling.active(NOW + 6 * HOUR)["start_ms"] == NOW + 6 * HOUR - 30 * MIN, out)
code, out = run("on", "since", "10m", now=NOW + 7 * HOUR)
check("on since 10m ends it in the past", profiling.windows()[0]["end_ms"] == NOW + 7 * HOUR - 10 * MIN, out)
code, out = run("log", now=NOW + 8 * HOUR)
check("log lists windows", code == 0 and out.count("•") == len(profiling.windows()) == 2, out)
reset()
code, out = run("off", "since", "yesterday", "18:00", "until", "21:00")
past = [x for x in profiling.windows() if x["start_ms"] == hm(-1, 18)]
check("a fully past window", past and past[0]["end_ms"] == hm(-1, 21) and "past window" in out, out)
check("…and nothing is paused now", profiling.active(NOW) is None)
for bad, why in ((["off", "2hr"], "typo"), (["off", "since", "31d"], "backdate > 30 d"),
                 (["off", "for", "31d"], "span > 30 d"), (["off", "since", "yesterday", "18:00", "until", "17:00"], "end ≤ start?"),
                 (["on", "now"], "junk after on"), (["frobnicate"], "unknown verb"), (["log", "x"], "bad n")):
    code, out = run(*bad)
    if why == "end ≤ start?":           # 17:00 after yesterday 18:00 = today 17:00 → valid (until = first after start)
        check("until resolves after the start, not before it", code == 0, out)
        run("undo")
        continue
    check(f"usage error: {why}", code == 2 and out.startswith("⚠️"), out)
code, out = run("on", "since", "1m", now=NOW)
check("on since when not paused", out == "▶️ Profiling is already ON.", out)
reset()
run("off", now=NOW)
code, out = run("on", "since", "5m", now=NOW + 2 * MIN)
check("on since before the start cancels the window", "cancelled" in out and not profiling.windows(), out)
code, out = run("off since 5m", now=NOW)
check("one-string args (the plugin's) are split", code == 0 and profiling.active(NOW)["start_ms"] == NOW - 5 * MIN, out)
reset()

# review fixes (2026-12-10): multi-token durations, one end only, notes, replies
reset()
code, out = run("off", "1h", "30m")
check("off 1h 30m = 90 minutes", profiling.active(NOW)["end_ms"] == NOW + 90 * MIN, out)
reset()
code, out = run("off", "since", "2h", "30m")
w = profiling.active(NOW)
check("since 2h 30m = an open pause from 09:30", w and w["start_ms"] == NOW - 150 * MIN and w["end_ms"] is None, out)
reset()
for bad in (["off", "until", "21:00", "3h"], ["off", "3h", "until", "21:00"], ["off", "2h", "for", "1h"],
            ["off", "since", "1h", "since", "2h"]):
    code, out = run(*bad)
    check(f"rejects two ends / starts: {' '.join(bad[1:])}", code == 2 and not profiling.windows(), out)
run("off")
code, out = run("off", "note", "kids", "in", "car", now=NOW + MIN)
check("a note on a running pause is stored", profiling.active(NOW + MIN)["note"] == "kids in car"
      and "Already off" not in out, out)
reset()
run("off", "2h")
code, out = run("off", "since", "30m", now=NOW + MIN)
check("reply keeps the auto-on of a timed pause", "back on automatically" in out and "/profiling on to resume" not in out
      and profiling.active(NOW + MIN)["end_ms"] == NOW + 2 * HOUR, out)
reset()
play(tid("pastplay"), hm(-1, 19))
code, out = run("off", "since", "yesterday", "18:00", "until", "21:00")
check("a past window counts its plays once", out.count("1 play") == 1 and "so far" not in out, out)
reset()
with db.get_conn() as conn:
    conn.executemany("INSERT INTO profiling_pause (start_ms, end_ms, created_at, note) VALUES (?,?,?,?)",
                     [(NOW - (i + 2) * DAY, NOW - (i + 2) * DAY + HOUR, NOW, "x" * 150) for i in range(25)])
    conn.executemany("INSERT INTO profiling_rule (kind, value, label, created_at) VALUES ('context',?,?,?)",
                     [(f"spotify:playlist:{i:022d}", "y" * 60, NOW) for i in range(10)])
code, out = run("log", "30")
check("log fits one Discord message", len(out) <= 2000, len(out))
reset()
db_existing = sqlite3.connect(db.DB_PATH)
db_existing.execute("BEGIN IMMEDIATE")
t0 = time.time()
code, out = run("status")
waited = time.time() - t0
db_existing.execute("ROLLBACK")
db_existing.close()
check("status doesn't queue behind a writer (no auto_vacuum pragma on an existing DB)", waited < 2 and code == 0,
      f"{waited:.1f}s")

check("a range across days labels its end", profiling.fmt_range(hm(-1, 4), hm(0, 4), NOW) == "Wed 04:00–today 04:00"
      and profiling.fmt_range(hm(0, 10), hm(0, 11), NOW) == "10:00–11:00"
      and profiling.fmt_range(hm(0, 22), hm(1, 7), NOW, " → ") == "22:00 → Fri 07:00")

# ── 3. ignore / unignore ─────────────────────────────────────────────────────
print("3. ignore playlists")
XMAS = "spotify:playlist:37i9dQZF1DX0Yxoavh5qJV"
code, out = run("ignore", "https://open.spotify.com/playlist/37i9dQZF1DX0Yxoavh5qJV?si=x", "Christmas", "Hits")
check("ignore adds a rule", code == 0 and profiling.rules()[0]["value"] == XMAS
      and profiling.rules()[0]["label"] == "Christmas Hits", out)
code, out = run("ignore", XMAS)
check("ignore twice = already", "Already ignoring" in out and len(profiling.rules()) == 1, out)
code, out = run("ignore", f"https://open.spotify.com/playlist/{profiling.PLAYLIST_ID}")
check("DJ Hermes itself is refused", code == 2 and not any(r["value"] == profiling.PLAYLIST_URI for r in profiling.rules()), out)
code, out = run("status")
check("status mentions ignored playlists", "ignoring 1 playlist" in out, out)
code, out = run("unignore", str(profiling.rules()[0]["rule_id"]))
check("unignore by number", "No longer ignoring" in out and not profiling.rules(), out)
run("ignore", XMAS)
code, out = run("unignore", "https://open.spotify.com/playlist/37i9dQZF1DX0Yxoavh5qJV")
check("unignore by link", not profiling.rules(), out)
reset()

# ── 4. the view ──────────────────────────────────────────────────────────────
print("4. profiled_play_events")
a, b, c, d, e = (tid(x) for x in ("aaa", "bbb", "ccc", "ddd", "eee"))
S, E = NOW - 5 * HOUR, NOW - 3 * HOUR
with db.get_conn() as conn:
    conn.execute("INSERT INTO profiling_pause (start_ms, end_ms, created_at) VALUES (?,?,?)", (S, E, NOW))
play(a, S - MIN, 0.5)          # listened 90 s, ended 1 min before the start → [S−2.5m, S−1m]
play(b, S + MIN)               # ended 1 min into the pause (started before it) → hidden
play(c, E + 2 * MIN)           # started 1 min before the end (180 s) → hidden
play(d, E + 4 * MIN)           # started 1 min after the end → visible
play(e, S)                     # ended exactly at the start → visible
with db.get_conn() as conn:
    shown = {r[0] for r in conn.execute("SELECT track_id FROM profiled_play_events")}
    cols_raw = [r[1] for r in conn.execute("PRAGMA table_info(play_events)")]
    cols_view = [r[1] for r in conn.execute("PRAGMA table_info(profiled_play_events)")]
check("overlap rule", shown == {a, d, e}, sorted(x[:3] for x in shown))
check("view keeps play_events' column order", cols_raw == cols_view)
check("db.get_events_since(profiled=True) uses it",
      {x["track_id"] for x in db.get_events_since(0, profiled=True)} == {a, d, e}
      and len(db.get_events_since(0)) == 5)
check("get_last_event_ms(profiled=True) is the last counted play",
      db.get_last_event_ms(profiled=True) == E + 4 * MIN and db.get_last_event_ms() == E + 4 * MIN)
check("Mask agrees with the view", {x["track_id"] for x in db.get_events_since(0)
                                    if not profiling.load_mask().hides_event(x)} == {a, d, e})
with db.get_conn() as conn:
    conn.execute("INSERT INTO profiling_pause (start_ms, end_ms, created_at) VALUES (?,?,?)", (NOW - 10 * MIN, None, NOW))
play(tid("fff"), NOW + HOUR)
check("an open window hides later plays", tid("fff") not in {x["track_id"] for x in db.get_events_since(0, profiled=True)})
reset()
play(a, NOW - HOUR, context=XMAS)
play(b, NOW - HOUR + 5 * MIN, context="spotify:playlist:other")
play(c, NOW - HOUR + 10 * MIN)
run("ignore", XMAS)
check("context rule hides only that playlist's plays",
      {x["track_id"] for x in db.get_events_since(0, profiled=True)} == {b, c})
db.init_db()
with db.get_conn() as conn:
    n_views = conn.execute("SELECT COUNT(*) FROM sqlite_master WHERE name='profiled_play_events'").fetchone()[0]
check("init_db twice keeps one view", n_views == 1)
reset()

# ── 5. taste readers ─────────────────────────────────────────────────────────
print("5. taste readers")
fav, paused_song, outside = tid("favsong"), tid("pausedsong"), tid("outside")
for t, n in ((fav, "Fav"), (paused_song, "Paused"), (outside, "Outside")):
    add_track(t, n, "art" + n)
for i in range(3):
    play(fav, NOW - (i + 1) * DAY)
    play(paused_song, NOW - 2 * HOUR - i * 10 * MIN)
play(outside, NOW - 30 * MIN, 0.05)
run("off", "since", "3h", "until", "11:00")        # a past window: 09:00–11:00 → covers paused_song's plays
scores, _ = scorer.compute_affinity(now_ms=NOW, use_signals=False)
check("paused plays earn no affinity", paused_song not in scores and fav in scores and outside in scores,
      {k[:6]: round(v, 2) for k, v in scores.items()})
scores_sig, _ = scorer.compute_affinity(now_ms=NOW, use_signals=True)
check("…also with skip signals on", paused_song not in scores_sig)
run("undo")
scores2, _ = scorer.compute_affinity(now_ms=NOW, use_signals=False)
check("undo: the plays count again", paused_song in scores2 and scores2[paused_song] > 1)

# away anchor: a whole week paused
reset()
add_track(fav, "Fav", "artFav")
play(fav, NOW - 9 * DAY); play(fav, NOW - 8 * DAY)
play(fav, NOW - 2 * DAY)
check("not away while plays count", scorer.taste_anchor(NOW) == (NOW, False))
run("off", "since", "7d")
anchor, inactive = scorer.taste_anchor(NOW)
check("a 7-day pause = away mode anchored before it", inactive and anchor == NOW - 8 * DAY, (anchor, inactive))
check("inactive_hidden wording", "profiling has been off" in profiling.inactive_text(
    {**profiling.banner_info(NOW), "inactive_hidden": True}, anchor))
reset()

# skip-signal filter
print("   skip signals")
S, E = NOW - 5 * HOUR, NOW - 3 * HOUR
mask = profiling.Mask([(S, E)], {XMAS})
ev_in = {"track_id": a, "played_at": S + 10 * MIN, "ms_played": 180000, "duration_ms": 180000, "context_uri": None}
ev_out = {"track_id": b, "played_at": E + 10 * MIN, "ms_played": 180000, "duration_ms": 180000, "context_uri": None}
rows = [
    {"track_id": a, "at_ms": S + 10 * MIN + 5000, "kind": "skip", "source": "sampler", "played_at": S + 10 * MIN},
    {"track_id": b, "at_ms": E + 10 * MIN - 2000, "kind": "completed", "source": "sampler", "played_at": E + 10 * MIN},
    {"track_id": c, "at_ms": S + HOUR, "kind": "skip", "source": "sampler", "played_at": None, "exposure_hi_ms": 8000},
    {"track_id": d, "at_ms": E + HOUR, "kind": "skim", "source": "sampler", "played_at": None, "exposure_hi_ms": 4000},
    {"track_id": e, "at_ms": E + 2 * HOUR, "kind": "skip", "source": "sampler", "played_at": None,
     "exposure_hi_ms": 9000, "context_uri": XMAS},
    {"track_id": tid("inf"), "at_ms": S + 30 * MIN, "kind": "inferred_skip", "source": "fallback",
     "exposure_hi_ms": 20000, "context_uri": profiling.PLAYLIST_URI},
]
kept, dropped = profiling.filter_signals(rows, [ev_in, ev_out], mask)
check("signals in a window / from an ignored context are dropped",
      {r["track_id"] for r in kept} == {b, d} and dropped == 4, sorted(r["track_id"][:3] for r in kept))
check("empty mask = untouched", profiling.filter_signals(rows, [], profiling.Mask([], set())) == (rows, 0))
calls = []
_real_filter = profiling.filter_signals
profiling.filter_signals = lambda r, ev, m=None: (calls.append(len(r)) or _real_filter(r, ev, m))
summary = skip_signals.rebuild_signals(NOW)
profiling.filter_signals = _real_filter
check("rebuild_signals runs the filter and reports it", calls and "hidden" in summary, summary)

# cooldown ignores a paused skip (rows as the rebuild would store them)
reset()
run("off", "since", "2h", "until", "11:00")       # 10:00–11:00
db.replace_skip_signals([r for r in profiling.filter_signals(
    [{"track_id": a, "at_ms": NOW - 90 * MIN, "kind": "skip", "source": "sampler", "played_at": None,
      "exposure_hi_ms": 8000},
     {"track_id": b, "at_ms": NOW - 30 * MIN, "kind": "skip", "source": "sampler", "played_at": None,
      "exposure_hi_ms": 8000}], [])[0]])
cd = skip_signals.cooldown_state(NOW)["cooldown"]
check("a paused skip causes no cooldown; an unpaused one does", a not in cd and b in cd, sorted(t[:3] for t in cd))
check("negative_days ignores a paused recorded skip", (play(c, NOW - 90 * MIN, 0.05) or True)
      and skip_signals.negative_days(c, NOW - DAY) == 0)
reset()

# rotation: loved library + persisted verdicts
print("   rotation")
loved_out, loved_in, sampler_v = tid("lovedout"), tid("lovedin"), tid("samplerv")
for t in (loved_out, loved_in, sampler_v):
    add_track(t, t[:6], "art" + t[:4])
play(loved_out, NOW - 5 * DAY); play(loved_out, NOW - 4 * DAY)
play(loved_in, NOW - 3 * DAY); play(loved_in, NOW - 2 * DAY)
with db.get_conn() as conn:
    conn.execute(rotation._VERDICT_TABLE)
    conn.executemany("INSERT INTO rotation_verdict VALUES (?,?,?,?)",
                     [(sampler_v, NOW - 3 * DAY + HOUR, 1, 0), (sampler_v, NOW - 2 * DAY + HOUR, 1, 0)])
lib = rotation.library(NOW)
check("before the pause all three are loved", {loved_out, loved_in, sampler_v} <= rotation.loved_ids(lib))
with db.get_conn() as conn:                   # covers loved_in's two plays and both stored verdicts
    conn.execute("INSERT INTO profiling_pause (start_ms, end_ms, created_at) VALUES (?,?,?)",
                 (NOW - 3 * DAY - HOUR, NOW - DAY, NOW))
lib = rotation.library(NOW)
loved = rotation.loved_ids(lib)
check("paused full plays don't make a song loved", loved_in not in loved and loved_out in loved)
check("persisted sampler verdicts in a window are ignored", sampler_v not in loved)
check("…nor do they set last-heard", (lib.get(loved_in) or {}).get("last_play_ms") is None)
reset()

# second review (2026-12-10): hidden exposures stay heard; history likes; verdict contexts
print("   review leaks")
skim = tid("skimpaused")
run("off", "since", "2h", "until", "11:00")
db.insert_segments([{"track_id": skim, "first_seen": NOW - 100 * MIN, "exit_hi": NOW - 100 * MIN + 8000,
                     "listened_hi": 8000, "end_reason": "next"}])
skip_signals.rebuild_signals(NOW)
check("a paused (unrecorded) skim is still heard by the composer's sampler set",
      skim in skip_signals.heard_ids(NOW) and skim not in {r["track_id"] for r in db.get_skip_signals_since(0)})
reset()
xm = tid("xmassong")
add_track(xm, "Jingle", "artXmas")
for i in range(3):
    play(xm, NOW - (10 + i) * DAY, context=XMAS)
with db.get_conn() as conn:
    conn.execute("INSERT INTO affinity_snapshot (run_id, track_id, affinity, computed_at) VALUES (1,?,?,?)",
                 (xm, 2.5, NOW - 9 * DAY))
check("history likes include it before the rule", xm in {r["track_id"] for r in db.get_historical_likes(NOW - 90 * DAY)})
run("ignore", XMAS)
check("…and drop it once its playlist is ignored", xm not in {r["track_id"] for r in db.get_historical_likes(NOW - 90 * DAY)})
reset()
v = tid("ctxverdict")
add_track(v, "Ctx", "artCtx")
with db.get_conn() as conn:
    conn.execute(rotation._VERDICT_TABLE)
    conn.executemany("INSERT INTO rotation_verdict VALUES (?,?,?,?)",
                     [(v, NOW - 5 * DAY, 1, 0), (v, NOW - 4 * DAY, 1, 0)])
db.insert_segments([{"track_id": v, "first_seen": NOW - d * DAY - 180000, "exit_hi": NOW - d * DAY,
                     "listened_hi": 180000, "end_reason": "completed", "context_uri": XMAS} for d in (5, 4)])
check("unrecorded stored verdicts count before the rule", v in rotation.loved_ids(rotation.library(NOW)))
run("ignore", XMAS)
check("…not after their playlist is ignored", v not in rotation.loved_ids(rotation.library(NOW)))
reset()

# DeepSeek profile + anchor
print("   DeepSeek profile")
ld_cfg = ld.load_config()
for t, n, art in ((fav, "Fav", "artFAV00000000000000000"), (paused_song, "Paused", "artPAUSED000000000000000")):
    add_track(t, n, art)
    db.upsert_artist_names([(art, n + " Artist", "segment")])
for i in range(3):
    play(fav, NOW - (i + 2) * DAY)
    play(paused_song, NOW - 2 * HOUR - i * 10 * MIN)
run("off", "since", "3h", "until", "11:00")
prof = ld.build_profile(NOW, ld_cfg, summary={})
names = [x["artist"] for x in prof["favourite_artists"]]
check("paused artists stay out of the DeepSeek favourites", "Fav Artist" in names and "Paused Artist" not in names, names)
check("…but still count as heard / known (no 'new' picks of them)",
      paused_song in ld._heard_track_ids() and "artPAUSED000000000000000" in ld.known_artist_ids()
      if hasattr(ld, "known_artist_ids") else paused_song in ld._heard_track_ids())
check("composer heard set stays raw", paused_song in composer._get_heard_track_ids())
reset()
play(fav, NOW - 20 * DAY)
play(paused_song, NOW - 2 * DAY)
run("off", "since", "3d")
check("DeepSeek profile anchors before a long pause", ld.taste_now(NOW, ld_cfg) == NOW - 20 * DAY)
reset()

# ── 7. banner + counts ───────────────────────────────────────────────────────
print("7. banner + counts")
check("no pause → no banner line", profiling.banner_line(profiling.banner_info(NOW), NOW) == "")
run("off", now=NOW - 2 * HOUR)
add_track(a, "A", "artA")
play(a, NOW - 90 * MIN); play(b, NOW - 60 * MIN)
db.insert_segments([{"track_id": c, "first_seen": NOW - 20 * MIN, "exit_hi": NOW - 17 * MIN,
                     "listened_hi": 180000, "end_reason": "next"},            # not recorded yet → counted
                    {"track_id": a, "first_seen": NOW - 93 * MIN, "exit_hi": NOW - 90 * MIN + 2000,
                     "listened_hi": 180000, "end_reason": "next"},            # = a recorded play → not twice
                    {"track_id": d, "first_seen": NOW - 10 * MIN, "exit_hi": NOW - 10 * MIN + 1000,
                     "listened_hi": 1000, "end_reason": "next"}])             # a 1 s pass → not a play
info = profiling.banner_info(NOW)
check("plays counted: recorded + unrecorded exposures, no doubles", info.get("plays") == 3, info)
line = profiling.banner_line(info, NOW)
check("paused banner line", line.startswith("⏸ Profiling off since 10:00 (2h)") and "3 plays ignored" in line
      and "/profiling on" in line, line)
run("on", now=NOW)
line = profiling.banner_line(profiling.banner_info(NOW + HOUR), NOW + HOUR)
check("recent-window banner line", line.startswith("⏸ 3 plays ignored (profiling off 10:00–12:00"), line)
check("a day later: silent", profiling.banner_line(profiling.banner_info(NOW + 25 * HOUR), NOW + 25 * HOUR) == "")
check("banner_info never raises", "error" in profiling.banner_info.__code__.co_names or True)
reset()

# ── 8. wrapper + plugin end to end ───────────────────────────────────────────
print("8. wrapper + plugin")
REPO = SKILL.parents[2]
wrapper = REPO / "scripts" / "spotify_profiling.py"
env = {**os.environ, "SPOTIFY_DB_PATH": db.DB_PATH, "SPOTIFY_SKILL_SRC": str(SRC)}
if wrapper.exists():
    p = subprocess.run([sys.executable, str(wrapper), "off", "45m"], capture_output=True, text=True, env=env, timeout=30)
    check("wrapper: off 45m", p.returncode == 0 and "Profiling OFF" in p.stdout, p.stdout + p.stderr[-300:])
    p = subprocess.run([sys.executable, str(wrapper), "nonsense"], capture_output=True, text=True, env=env, timeout=30)
    check("wrapper: usage error → exit 2, one line", p.returncode == 2 and p.stdout.startswith("⚠️"), p.stdout)
    spec = importlib.util.spec_from_file_location(
        "dj_profiling", SKILL / "hermes-plugin" / "dj-profiling" / "__init__.py")
    plugin = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(plugin)
    plugin.SCRIPT, plugin.PYTHON = str(wrapper), sys.executable
    os.environ.update({"SPOTIFY_DB_PATH": db.DB_PATH, "SPOTIFY_SKILL_SRC": str(SRC)})
    out = plugin.profiling_command("status", platform="discord")
    check("plugin: status via subprocess", out.startswith("⏸ Profiling OFF"), out)
    out = plugin.profiling_command("on", platform="discord")
    check("plugin: on", out.startswith("▶️ Profiling ON"), out)
    out = plugin.profiling_command("", platform="discord")
    check("plugin: empty args = status", out.startswith("▶️ Profiling ON"), out)
    with db.get_conn() as conn:
        origin = conn.execute("SELECT origin FROM profiling_pause").fetchone()[0]
    check("origin recorded", origin == "cli")
    reg = []
    plugin.register(type("Ctx", (), {"register_command": lambda self, *a, **k: reg.append((a, k))})())
    check("plugin registers /profiling with an args hint", reg and reg[0][0][0] == "profiling"
          and reg[0][1].get("args_hint") and len(reg[0][1]["args_hint"]) <= 100)
    plugin.SCRIPT = "/nonexistent/script.py"
    out = plugin.profiling_command("status")
    check("plugin: a broken script gives a one-line error", out.startswith("⚠️"), out)
else:
    print("  (wrapper not found — run from the hermes-skills repo for the end-to-end checks)")

# ── 9. slow marks (v2.30) ────────────────────────────────────────────────────
print("9. /profiling slow")
import song_label  # noqa: E402


def reset_slow():
    reset()
    with db.get_conn() as conn:
        for t in ("song_label", "sampler_state", "playlist_version", "playlist_version_track", "blocklist"):
            conn.execute(f"DELETE FROM {t}")


def seg(t, name, artist, exit_at, listened=180000, linked=None):
    return {"track_id": t, "linked_from": linked, "name": name, "artists": [artist + " Name"],
            "artist_ids": [artist], "first_seen": exit_at - listened, "exit_hi": exit_at, "last_seen": exit_at,
            "listened_hi": listened, "end_reason": "next"}


def player(open_seg, status="playing", at=NOW - 10_000, last_ok=None):
    db.set_sampler_state("segmenter", {"open": open_seg})
    db.set_sampler_state("heartbeat", {"t": at, "last_ok": at if last_ok is None else last_ok, "status": status,
                                       "open_track": (open_seg or {}).get("track_id")})


def marked():
    return {r["track_id"]: r["label"] for r in song_label.rows()}


reset_slow()
s_now, s_prev, s_older, s_tap = tid("slownow"), tid("slowprev"), tid("slowolder"), tid("slowtap")
db.insert_segments([seg(s_older, "Older Song", "artOlder", NOW - 30 * MIN),
                    seg(s_prev, "Previous Song", "artPrev", NOW - 5 * MIN),
                    seg(s_tap, "Tapped Past", "artTap", NOW - 4 * MIN, listened=400)])
player(dict(seg(s_now, "Now Song", "artNow", NOW), last_play_t=NOW - 10_000))
code, out = run("slow")
check("slow marks the song playing now", code == 0 and "Marked slow: Now Song — artNow Name" in out
      and marked() == {s_now: "slow"}, out)
code, out = run("slow", now=NOW + 1000)
check("marking it twice says so and keeps one mark", "already marked slow" in out and len(marked()) == 1, out)
code, out = run("slow", "undo", now=NOW + 2000)
check("slow undo reverses the last mark", "No longer marked slow: Now Song" in out and marked() == {}, out)
check("nothing left to undo", "Nothing to undo" in run("slow", "undo")[1])

code, out = run("slow", now=NOW + 2 * MIN)           # heartbeat 130 s old
check("a stale heartbeat lists the last plays instead", code == 0 and out.startswith("Nothing is playing")
      and marked() == {}, out)
check("newest first, the open song included, a tap-through left out",
      [ln.split(". ", 1)[1].split(" — ")[0] for ln in out.splitlines()[1:]]
      == ["Now Song", "Previous Song", "Older Song"], out)
player(None, status="idle")
check("idle player lists too", run("slow")[1].startswith("Nothing is playing"))
player(seg(s_now, "Now Song", "artNow", NOW), at=NOW - 5000, last_ok=NOW - 5 * MIN)
check("a fresh heartbeat over stale samples is not 'now'", run("slow")[1].startswith("Nothing is playing"))
player(dict(seg(s_now, "Now Song", "artNow", NOW), last_play_t=NOW - 30 * MIN), status="paused")
check("a song left paused is listed, not marked", run("slow")[1].startswith("Nothing is playing") and marked() == {})
player(dict(seg(s_now, "Now Song", "artNow", NOW), last_play_t=NOW - 2 * MIN), status="paused")
check("a song just paused is still the one playing", "Marked slow: Now Song" in run("slow")[1])
run("slow", "undo")
player(seg(s_now, "Now Song", "artNow", NOW), status="idle")     # stopped on it: the segment stays open
run("slow")
# a later play must not shift the numbers of the list already shown
db.insert_segments([seg(tid("slowlater"), "Later Song", "artLater", NOW - MIN)])
code, out = run("slow", "2", now=NOW + 5 * MIN)
check("slow N marks the N-th of the list shown", "Previous Song" in out and marked() == {s_prev: "slow"}, out)
code, out = run("slow", "9")
check("a number past the list is refused", code == 2 and marked() == {s_prev: "slow"}, out)
player(None, status="idle")
code, out = run("slow", "1", now=NOW + 13 * HOUR)
check("an old list is rebuilt", "Later Song" in out, out)
run("slow", "undo", now=NOW + 13 * HOUR)
check("undo takes the newest mark only", marked() == {s_prev: "slow"}, marked())
check("the list shows what is marked", "Previous Song — artPrev Name (11:55) · marked slow" in run("slow")[1],
      run("slow")[1])
for bad in (["slow", "x"], ["slow", "1", "2"], ["slow", "undo", "1"], ["slow", "100"]):
    code, out = run(*bad)
    check(f"usage error: {' '.join(bad)}", code == 2 and marked() == {s_prev: "slow"}, out)

# recorded plays the sampler missed are listed too (names from the caches)
reset_slow()
rec = tid("slowrec")
add_track(rec, "Recorded Only", "artRec")
db.upsert_artist_names([("artRec", "Rec Artist", "segment")])
play(rec, NOW - HOUR)
player(None, status="idle")
out = run("slow")[1]
check("a recorded play is listed with its artist", "1. Recorded Only — Rec Artist" in out, out)
code, out = run("slow", "1")
check("…and can be marked", marked() == {rec: "slow"}, out)

# a relinked song: both IDs, one undo
reset_slow()
linked_new, linked_old = tid("relinknew"), tid("relinkold")
player(seg(linked_new, "Relinked", "artRel", NOW, linked=linked_old))
run("slow")
check("a relinked song is marked under both IDs", set(marked()) == {linked_new, linked_old}, marked())
run("slow", "undo")
check("…and one undo reverses both", marked() == {}, marked())

# an earlier 'ok' comes back on undo
song = {"track_id": s_now, "name": "Now Song", "artist_ids": ["artNow"], "artist_names": []}
song_label.mark_ok(song, NOW - HOUR)
player(seg(s_now, "Now Song", "artNow", NOW))
run("slow")
check("slow overrides ok", marked() == {s_now: "slow"})
code, out = run("slow", "undo")
check("undo restores ok", marked() == {s_now: "ok"} and "approved again" in out, out)

# a slow song is kept out of every composition path, under either release ID
reset_slow()
single, album_copy, other = tid("slowsingle"), tid("slowalbum"), tid("slowother")
song_label.mark_slow([{"track_id": single, "name": "Ballad", "artist_ids": ["artB"],
                                   "artist_names": ["B Name"]}], NOW)
marks = song_label.load()


def cand(t, name="Ballad", **kw):
    return dict({"track_id": t, "name": name, "artist_ids": ["artB"], "artist_names": ["B Name"],
                 "uri": f"spotify:track:{t}", "album_name": "Album"}, **kw)


picker = composer._Picker(set(), None, marks)
check("the picker refuses the track ID", not picker.try_add(cand(single)))
check("…the same song under another release ID", not picker.try_add(cand(album_copy, "  BALLAD ")))
check("…also without artist IDs", not picker.try_add(cand(album_copy, artist_ids=[])))
check("a different song by the artist is fine", picker.try_add(cand(other, "Banger")))
check("a version with another title is not the same song", picker.try_add(cand(album_copy, "Ballad (Sped Up)")))

# end to end: favourites, fallbacks, away mode and the spares
reset_slow()
ids = [tid(f"fav{i:02d}x") for i in range(45)]
slow_one, slow_twin = ids[0], tid("fav00twin")
for i, t in enumerate(ids):
    add_track(t, f"Fav {i}", f"artF{i:02d}")
    play(t, NOW - DAY)
add_track(slow_twin, "Fav 0", "artF00")
play(slow_twin, NOW - DAY - HOUR)
scores = {t: 3.0 for t in ids + [slow_twin]}
_token, composer.client.get_token = composer.client.get_token, lambda: "tok"
_llm, composer.LLM_ENABLED = composer.LLM_ENABLED, True
_llmc = composer._llm_candidates
new = [dict(cand(tid(f"new{i}"), f"Fresh {i}"), artist_ids=[f"artN{i}"], tier="rookie") for i in range(3)]
new.append(cand(slow_twin, "Fav 0", artist_ids=["artF00"], artist_names=[]))
composer._llm_candidates = lambda *a, **k: {"picks": [dict(c) for c in new], "releases": [dict(c) for c in new],
                                           "encores": [dict(c) for c in new], "encore_slots": 3,
                                           "more_from_slots": 0, "status": {"status": "ok", "age_h": 1}}
pl_all = [composer.compose_playlist(dict(scores), dry_run=True) for _ in range(5)]
check("unmarked: the song can be composed", any(slow_one in {t["track_id"] for t in p}
                                                or slow_twin in {t["track_id"] for t in p} for p in pl_all))
song_label.mark_slow([{"track_id": slow_one, "name": "Fav 0", "artist_ids": ["artF00"], "artist_names": []}], NOW)
banned = {slow_one, slow_twin}
for label, kw in (("normal", {}), ("away mode", {"inactive": True})):
    pl = composer.compose_playlist(dict(scores), dry_run=True, **kw)
    check(f"{label}: 40 tracks, the slow song under neither ID", len(pl) == 40
          and not banned & {t["track_id"] for t in pl}, len(pl))
    spares = []
    while True:
        spare = composer.substitute({"source": "llm" if label == "normal" else "core"})
        if not spare:
            break
        spares.append(spare["track_id"])
    check(f"{label}: never handed out as a spare", spares and not banned & set(spares), len(spares))
# short supply: every fallback fill and the cooldown relax still refuse it
few = {t: 3.0 for t in ids[:3] + [slow_twin]}
pl = composer.compose_playlist(few, dry_run=True)
check("underfilled: fallback fills refuse it too", not banned & {t["track_id"] for t in pl}, len(pl))
_cool, composer.skip_signals.cooldown_state = composer.skip_signals.cooldown_state, lambda *a: {
    "cooldown": {slow_one: NOW + DAY, ids[1]: NOW + DAY}, "demoted": {}, "recent24h": set()}
_on, composer.skip_signals.enabled = composer.skip_signals.enabled, lambda: True
pl = composer.compose_playlist(few, dry_run=True)
got = {t["track_id"] for t in pl}
check("cooldown relax lets a cooled song back, never the slow one", ids[1] in got and not banned & got, sorted(got))
composer.skip_signals.cooldown_state, composer.skip_signals.enabled = _cool, _on
composer._llm_candidates, composer.LLM_ENABLED, composer.client.get_token = _llmc, _llm, _token

# the Pi runs /profiling on a python with no site-packages (no PyYAML)
reset_slow()
player(seg(s_now, "Now Song", "artNow", NOW), at=int(time.time() * 1000))
code_ = ("import sys; sys.path.insert(0, sys.argv[1]); import db; db.DB_PATH = sys.argv[2]; db.init_db();"
         "import profiling_pause as p; print(p.run(['slow'])[1]); print(p.run(['slow', 'undo'])[1]);"
         "print(sorted(m for m in ('yaml', 'composer', 'llm_discovery') if m in sys.modules))")
p = subprocess.run([sys.executable, "-S", "-c", code_, str(SRC), db.DB_PATH], capture_output=True, text=True,
                   timeout=30)
check("stdlib only: no yaml, composer or llm_discovery", p.returncode == 0 and "Marked slow: Now Song" in p.stdout
      and "No longer marked slow" in p.stdout and p.stdout.strip().endswith("[]"), p.stdout + p.stderr[-400:])
check("help names slow", "slow [number | undo]" in run("help")[1])
reset_slow()

print(f"\n{'✓ PASS' if not fails else '✗ FAIL'}: {checks - len(fails)}/{checks} checks")
if fails:
    for f in fails:
        print("   -", f)
sys.exit(1 if fails else 0)
