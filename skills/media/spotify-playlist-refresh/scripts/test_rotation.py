#!/usr/bin/env python3
"""
Favourites-rotation regression suite (v2.26.0, src/rotation.py).

User 2026-12-01: the playlist is too static and old liked songs (e.g. BABYMONSTER
"LIKE THAT", two full plays on 09-30, never back) get buried; a liked song should
only stay hidden after it has been skipped multiple times. Covers:
  1. the loved-songs library (full listens on ≥ 2 listening days; sampler verdicts win)
  2. throwback order (rest, revival, idle boost, current favourites excluded)
  3. retirement (3 skip days since the last full play; cleared by a full play;
     manual unretire; loved only; needs skip signals)
  4. the affinity-ban exemption for loved songs
  5. DeepSeek picks never reached on 3 listened playlists
  6. composition: 14 current + 10 throwbacks, retired / rested songs out,
     throwbacks interleaved, rollback = 24 core
  7. v2.30 buried favourite: the due queue (wait clock, skips), only 'ok' songs
     take the one slot, filled before core; `ok` / `due`
  8. v2.30 skips kept past the 90-day signal window

Run:  python3 scripts/test_rotation.py     (exit 0 on success)
Needs only the stdlib + PyYAML; no network, no live DB (a temp DB is created).
"""
import json
import os
import random
import shutil
import sys
import tempfile
import time
from pathlib import Path

SKILL = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SKILL / "spotify-refresh" / "src"))

import db  # noqa: E402

DAY = 86400 * 1000
now = int(time.time() * 1000)
tmpdir = tempfile.mkdtemp(prefix="rotation-")
db.DB_PATH = os.path.join(tmpdir, "test.db")
db.init_db()

import rotation, scorer, composer, skip_signals, client  # noqa: E402

client.get_token = lambda: "fake-token"
_real_signals_enabled = skip_signals.enabled
skip_signals.enabled = lambda: True          # the live config has them on; pin it for the test

# Noon of yesterday's listening day (04:00→04:00 SGT), so ±hours stay inside one day.
_shift = 4 * 3600 * 1000 - 8 * 3600 * 1000
day_start = (now - _shift) // DAY * DAY + _shift
BASE = day_start - DAY + 8 * 3600 * 1000


def at(days_ago: float) -> int:
    return int(BASE - days_ago * DAY)


fails, checks = [], 0


def check(name, cond, detail=""):
    global checks
    checks += 1
    print(f"  [{'✓' if cond else '✗'}] {name}" + (f"  ({detail})" if detail else ""))
    if not cond:
        fails.append(name)


def add_track(tid, name, artist):
    db.upsert_track_cache([{"track_id": tid, "name": name, "artist_ids": [artist],
                            "duration_ms": 180000, "album_name": "Album"}])


def play(tid, when, frac=1.0):
    db.upsert_play_events([{"track_id": tid, "played_at": when, "duration_ms": 180000,
                            "ms_played": int(180000 * frac)}])


SIGNALS: list[dict] = []


def signal(tid, when, kind, played_at=None, version_id=None, position=None, context=None, alt=None,
           score=None):
    SIGNALS.append({"track_id": tid, "at_ms": when, "kind": kind, "source": "sampler",
                    "duration_ms": 180000,
                    "score_ms": score if score is not None else (180000 if kind == "completed" else 20000),
                    "played_at": played_at, "version_id": version_id, "position": position,
                    "context_uri": context, "alt_track_id": alt})
    db.replace_skip_signals(SIGNALS)


def version(tracks, sources, applied):
    return db.save_playlist_version([(t, s, None, None) for t, s in zip(tracks, sources)], applied_at=applied)


def tid_(prefix, i):
    return f"{prefix}{i:03d}".ljust(22, "0")


# ── 1. library ───────────────────────────────────────────────────────────────
print("1. loved-songs library")
one_day, two_days, claimed, sampler_only = tid_("oneday", 0), tid_("twodays", 0), tid_("claimed", 0), tid_("sonly", 0)
for t in (one_day, two_days, claimed, sampler_only):
    add_track(t, t[:8], "artLib" + t[:3])
play(one_day, at(30)); play(one_day, at(30) + 3600_000)            # twice, same listening day
play(two_days, at(30)); play(two_days, at(29))
play(claimed, at(20)); play(claimed, at(19))                        # recorded as full …
signal(claimed, at(19), "skip", played_at=at(19))                   # … but the sampler saw a skip
signal(sampler_only, at(10), "completed"); signal(sampler_only, at(9), "completed")   # never recorded
lib = rotation.library(now)
loved = rotation.loved_ids(lib)
check("two full plays on one day is not loved", one_day not in loved, len(lib[one_day]["full_days"]))
check("full plays on two days is loved", two_days in loved)
check("a recorded play the sampler judged a skip is not a full listen", claimed not in loved,
      len(lib[claimed]["full_days"]))
check("sampler-only completions count", sampler_only in loved)
lost = tid_("lost", 0)
add_track(lost, "Lost Ending", "artLost")
play(lost, at(25)); play(lost, at(24))
signal(lost, at(25), "neutral", played_at=at(25)); signal(lost, at(24), "stopped", played_at=at(24))
check("a sampler row with no verdict keeps the recorded full play", lost in rotation.loved_ids(rotation.library(now)))
relA, relB = tid_("relA", 0), tid_("relB", 0)
add_track(relA, "Relinked", "artRel"); add_track(relB, "Relinked", "artRel")
for d in (50, 49):
    play(relB, at(d)); signal(relA, at(d), "completed", played_at=at(d), alt=relB)
lib = rotation.library(now)
check("a relinked full play counts for both IDs", relA in rotation.loved_ids(lib) and relB in rotation.loved_ids(lib))
rotation.library(now); n_saved = rotation.persist_verdicts()
saved = list(SIGNALS)
db.replace_skip_signals([])                              # the signals roll off after 90 days
lib_off = rotation.library(now)
check("persisted verdicts keep sampler-only and vetoed plays stable", n_saved > 0 and sampler_only in
      rotation.loved_ids(lib_off) and claimed not in rotation.loved_ids(lib_off))
db.replace_skip_signals(saved)

# ── 2. throwback order ───────────────────────────────────────────────────────
print("2. throwback order")
idle_long, idle_short, rested, rested_old = (tid_("idleL", 0), tid_("idleS", 0), tid_("rested", 0), tid_("restold", 0))
revive_due, revive_early, hot = tid_("revive", 0), tid_("reviveE", 0), tid_("hot", 0)
for t in (idle_long, idle_short, rested, rested_old, revive_due, revive_early, hot):
    add_track(t, t[:8], "art" + t[:6])
    for d in (90, 88, 86, 84):
        play(t, at(d))
play(idle_long, at(60)); play(idle_short, at(15))
version([rested], ["throwback"], at(5)); play(rested, at(5) + 3600_000, 0.3)   # heard, not finished → rests
unreached_tb = tid_("unreach", 0)
add_track(unreached_tb, "Unreached TB", "artUnreachTB")
for d in (90, 88):
    play(unreached_tb, at(d))
version([unreached_tb], ["throwback"], at(1))           # served yesterday, never reached → no rest
version([rested_old], ["throwback"], at(20))            # served 20 days ago → due again
version([revive_due], ["throwback"], at(3)); play(revive_due, at(3) + 3600_000)     # finished → revival
version([revive_early], ["throwback"], now - DAY); play(revive_early, now - DAY + 3600_000)  # finished, too soon
lib = rotation.library(now)
order = rotation.throwback_order(lib, {hot}, now, rng=random.Random(1))
check("revival comes first", order and order[0] == revive_due, order[:2])
check("a revival needs revival_after_days", revive_early not in order)
check("served and unfinished within rest_days is rested", rested not in order)
check("served 20 days ago is due again", rested_old in order)
check("a throwback never reached does not rest", unreached_tb in order)
check("current favourites are excluded", hot not in order)
check("not-loved songs are excluded", one_day not in order and claimed not in order)
rng = random.Random(7)
first = sum(1 for _ in range(2000)
            if [t for t in rotation.throwback_order(lib, {hot, revive_due}, now, rng=rng)
                if t in (idle_long, idle_short)][0] == idle_long)
check("long-idle songs are drawn first more often", first / 2000 > 0.6, f"{first / 20:.0f}% first")

# ── 3. retirement ────────────────────────────────────────────────────────────
print("3. retirement")
ret = tid_("retire", 0)
add_track(ret, "Retire Me", "artRetire")
play(ret, at(40)); play(ret, at(39))
signal(ret, at(10), "skip"); signal(ret, at(10) + 600_000, "skim")    # one listening day
signal(ret, at(8), "skip")
r = rotation.update_retirements(rotation.library(now), now)
check("2 skip days do not retire", ret not in r["retired"] and ret not in rotation.retired_ids())
signal(ret, at(6), "skip")
r = rotation.update_retirements(rotation.library(now), now)
check("3 skip days since the last full play retire", ret in r["retired"] and ret in rotation.retired_ids())
r = rotation.update_retirements(rotation.library(now), now)
check("an active retirement is not re-recorded", r["retired"] == [])
play(ret, at(6) + 3600_000)                              # finished after the 3rd skip, recorded late
skip_signals.enabled = lambda: False                     # clearing must not need skip signals
r = rotation.update_retirements(rotation.library(now), now)
skip_signals.enabled = lambda: True
check("a full play clears the retirement", ret in r["cleared"] and ret not in rotation.retired_ids())

ret2 = tid_("retire", 1)
add_track(ret2, "Retire Two", "artRetire2")
play(ret2, at(40)); play(ret2, at(39))
for d in (12, 11, 10):
    signal(ret2, at(d), "skip")
rotation.update_retirements(rotation.library(now), now)
check("manual unretire by name", rotation.unretire("retire two", now) == [ret2]
      and ret2 not in rotation.retired_ids())
rotation.update_retirements(rotation.library(now), now)
check("old skips don't re-retire after unretire", ret2 not in rotation.retired_ids())

notloved = tid_("notloved", 0)
add_track(notloved, "Not Loved", "artNL")
play(notloved, at(30))
for d in (12, 11, 10):
    signal(notloved, at(d), "skip")
rotation.update_retirements(rotation.library(now), now)
check("songs never loved are not retired", notloved not in rotation.retired_ids())

ret3 = tid_("retire", 2)
add_track(ret3, "Retire Three", "artRetire3")
play(ret3, at(40)); play(ret3, at(39))
for d in (12, 11, 10):
    signal(ret3, at(d), "skip")
skip_signals.enabled = lambda: False
r = rotation.update_retirements(rotation.library(now), now)
check("skip signals off → no retirement", r["retired"] == [] and ret3 not in rotation.retired_ids())
check("skip signals off → no ban exemption", rotation.ban_exempt_ids(rotation.library(now)) == set())
skip_signals.enabled = lambda: True
rotation.update_retirements(rotation.library(now), now)
check("skip signals on → retired", ret3 in rotation.retired_ids())

# ── 4. ban exemption ─────────────────────────────────────────────────────────
print("4. affinity-ban exemption")
exempt = rotation.ban_exempt_ids(rotation.library(now))
check("exempt = loved songs", two_days in exempt and one_day not in exempt)
newly = scorer.update_blocklist({two_days: -2.0, one_day: -2.0}, use_signals=False, exempt=exempt)
check("a loved song is not banned", two_days not in newly and not db.is_blocked(two_days))
check("a song never loved is still banned", one_day in newly)

# ── 5. DeepSeek picks never reached ──────────────────────────────────────────
print("5. never-reached DeepSeek picks")
favs = [tid_("vfav", i) for i in range(5)]
pick, heard_pick, pick2 = tid_("pick", 0), tid_("pickH", 0), tid_("pick2", 0)
for t in favs + [pick, heard_pick, pick2]:
    add_track(t, t[:8], "art" + t[:5])


PL = skip_signals.PLAYLIST_URI


tail = tid_("vtail", 0)
add_track(tail, tail[:8], "artTail")


def listened_version(applied, extra, srcs, reach=3, heard=(), context=PL, deep=True):
    """deep: listening also reached a favourite AFTER the picks (v2.28: only a pick
    at or before the deepest position reached counts as never reached)."""
    vid = version(favs + extra + ([tail] if deep else []), ["core"] * 5 + srcs + (["core"] if deep else []), applied)
    for p in range(1, reach + 1):
        signal(favs[p - 1], applied + p * 200_000, "completed", version_id=vid, position=p, context=context)
    if deep:
        signal(tail, applied + 20 * 200_000, "completed", version_id=vid, position=6 + len(extra), context=context)
    for t in heard:
        signal(t, applied + 9 * 200_000, "skip", version_id=vid, position=5 + extra.index(t) + 1, context=context)
    return vid


listened_version(now - 5.5 * DAY, [pick, heard_pick, pick2], ["llm"] * 3, heard=[heard_pick])
listened_version(now - 4.5 * DAY, [pick, heard_pick, pick2], ["llm"] * 3)
version(favs + [pick, pick2], ["core"] * 5 + ["llm"] * 2, now - 3.5 * DAY)      # a day without listening
listened_version(now - 2.5 * DAY, [pick2], ["llm"], context="spotify:album:x")  # favourites from an album only
listened_version(now - 1.5 * DAY, [pick, pick], ["llm", "llm"])                  # twice in one version
listened_version(now - 0.4 * DAY, [pick2], ["llm"])                              # the live version: not judged yet
un = rotation.unreached_pick_ids(now, days=8)
check("3 listened days, never reached → dropped", pick in un, sorted(un))
check("days without playing the playlist itself don't count", pick2 not in un)
check("a reached pick is not dropped", heard_pick not in un)
pick3 = tid_("pick3", 0)
add_track(pick3, pick3[:8], "artPick3")
for d in (5.3, 4.3, 1.3):           # served beyond where listening stopped, on 3 listened days
    listened_version(now - d * DAY, [pick3], ["llm"], deep=False)
un = rotation.unreached_pick_ids(now, days=8)
check("v2.28: a pick beyond the deepest position reached is not dropped", pick3 not in un, sorted(un))

# ── 6. composition ───────────────────────────────────────────────────────────
print("6. composition")
hot_ids = [tid_("cur", i) for i in range(20)]
old_ids = [tid_("old", i) for i in range(30)]
for i, t in enumerate(hot_ids):
    add_track(t, f"Current {i}", f"artCur{i}")
    play(t, now - 2 * 3600_000); play(t, now - DAY - 2 * 3600_000)
for i, t in enumerate(old_ids):
    add_track(t, "LIKE THAT" if i == 0 else f"Old {i}", f"artOld{i // 2}")
    play(t, at(62)); play(t, at(61))
version(old_ids, ["core"] * len(old_ids), at(61))
retired_old, rested_new = old_ids[1], old_ids[2]
for d in (20, 19, 18):
    signal(retired_old, at(d), "skip")
version([rested_new], ["throwback"], at(4)); play(rested_new, at(4) + 3600_000, 0.4)
lib = rotation.library(now)
loved_now = rotation.loved_ids(lib)
rotation.update_retirements(lib, now)
scores, _ = scorer.compute_affinity(now_ms=now, use_signals=False)
pl = composer.compose_playlist(scores, dry_run=True, library=lib)
src = [t["source"] for t in pl]
tb = [t for t in pl if t["source"] == "throwback"]
check("40 tracks", len(pl) == 40, len(pl))
check("no duplicates", len({t["track_id"] for t in pl}) == len(pl))
check("14 current favourites", src.count("core") == composer.CORE_COUNT, src.count("core"))
check("10 throwbacks (+ top-up when new music is short)", len(tb) >= 10, len(tb))
check("throwbacks are loved, not current", all(t["track_id"] in loved_now and t["track_id"] not in hot_ids
                                               for t in tb))
check("retired songs never appear", retired_old not in {t["track_id"] for t in pl})
check("rested songs never appear", rested_new not in {t["track_id"] for t in pl})
check("≤ 2 throwbacks per artist in the section", max(
    sum(1 for t in tb[:10] if t["artist_ids"] == x["artist_ids"]) for x in tb[:10]) <= 2)
check("LAST_INFO reports the rotation", composer.LAST_INFO.get("throwback", 0) >= 10
      and composer.LAST_INFO.get("retired") >= 1, {k: composer.LAST_INFO.get(k) for k in
                                                   ("core", "throwback", "throwback_pool", "loved", "retired")})

pool = ([{"track_id": f"c{i}", "source": "core"} for i in range(14)]
        + [{"track_id": f"t{i}", "source": "throwback"} for i in range(10)]
        + [{"track_id": f"l{i}", "source": "llm"} for i in range(12)]
        + [{"track_id": f"w{i}", "source": "wildcard"} for i in range(4)])
out = composer._apply_layout(pool, use_llm=True)
tpos = [i + 1 for i, t in enumerate(out) if t["source"] == "throwback"]
check("layout keeps every track", sorted(t["track_id"] for t in out) == sorted(t["track_id"] for t in pool))
check("throwbacks are interleaved, not at the end", tpos[0] <= 6 and tpos[4] <= 22, tpos)
check("first 2 positions are favourites (v2.28 front layout)",
      all(t["source"] in ("core", "throwback") for t in out[:composer.FRONT_LEAD]))

_tb = composer._BASE["throwback"]          # v2.28: compose re-derives the counts from _BASE
composer._BASE["throwback"] = 0
pl0 = composer.compose_playlist(scores, dry_run=True, library=lib)
check("throwback: 0 still hides retired songs", retired_old not in {t["track_id"] for t in pl0}
      and composer.THROWBACK_COUNT == 0, composer.THROWBACK_COUNT)
composer._BASE["throwback"] = _tb

out2 = composer._apply_layout(pool, use_llm=False)
tpos2 = [i + 1 for i, t in enumerate(out2) if t["source"] == "throwback"]
check("DeepSeek off: throwbacks still interleaved", sorted(t["track_id"] for t in out2)
      == sorted(t["track_id"] for t in pool) and tpos2[0] <= 3 and tpos2[-1] <= 25, tpos2)

bad = os.path.join(tmpdir, "bad.yaml")
with open(bad, "w") as f:
    f.write("rotation:\n  per_artist: 2x\n  idle_unit_days: 0\n  rest_days: -3\n")
_cfgp, rotation._CFG_PATH = rotation._CFG_PATH, bad
c = rotation.load_config()
check("bad rotation values fall back to defaults", c["per_artist"] == 2 and c["idle_unit_days"] == 14
      and c["rest_days"] == 14, {k: c[k] for k in ("per_artist", "idle_unit_days", "rest_days")})
pl_bad = composer.compose_playlist(scores, dry_run=True, library=lib)
check("a bad config never costs the refresh", len(pl_bad) == 40)
rotation._CFG_PATH = _cfgp

_real_load = rotation.load_config
rotation.load_config = lambda: dict(_real_load(), enabled=False)
pl = composer.compose_playlist(scores, dry_run=True, library=lib)
src = [t["source"] for t in pl]
check("rollback: no throwbacks", "throwback" not in src, sorted(set(src)))
check("rollback: core takes the throwback slots", src.count("core") == min(len(scorer.get_liked_tracks(scores)),
      composer.CORE_COUNT + composer.THROWBACK_COUNT), src.count("core"))
check("rollback: no retirement / exemption", rotation.retired_ids() == set()
      and rotation.ban_exempt_ids(lib) == set())
rotation.load_config = _real_load

# ── 7. buried favourite (v2.30) ──────────────────────────────────────────────
print("7. buried favourite")
import song_label  # noqa: E402


def fresh_db(name):
    db.DB_PATH = os.path.join(tmpdir, name)
    db.init_db()
    SIGNALS.clear()


def fav(prefix, days=10, last=40, artist=None, name=None):
    """A song finished on `days` listening days, the newest `last` days ago."""
    t = tid_(prefix, 0)
    add_track(t, name or prefix, artist or "art" + prefix)
    for d in range(days):
        play(t, at(last + d))
    return t


def heard_in(tid, when, context):
    db.upsert_play_events([{"track_id": tid, "played_at": when, "duration_ms": 180000,
                            "ms_played": 180000, "context_uri": context}])


def queue(**kw):
    return [t for t, _ in rotation.due_queue(rotation.library(now), now_ms=now, **kw)]


fresh_db("buried.db")
oldest = fav("oldest", 12, last=80)
older = fav("older", 10, last=60)
recent = fav("recent", 12, last=10)                 # heard inside 30 days
thin = fav("thin", 9, last=90)                      # finished on too few days
passed = fav("passed", 10, last=70)                 # offered 20 days ago, listened past
beyond = fav("beyond", 10, last=65)                 # on the same playlist, below where listening stopped
one_skip = fav("oneskip", 10, last=75)
two_skips = fav("twoskip", 10, last=76)
full_again = fav("fullagain", 10, last=40)          # skipped twice, then finished
twin = fav("twinA", 10, last=70, artist="artTwin", name="Twin")
twin_b = tid_("twinB", 0)
add_track(twin_b, "Twin", "artTwin"); play(twin_b, at(5))          # heard under another release ID
signal(one_skip, at(35), "skip")
signal(two_skips, at(40), "skip"); signal(two_skips, at(35), "skip")
signal(full_again, at(60), "skip"); signal(full_again, at(55), "skip")
fill = [fav(f"fill{i}", 1, last=20) for i in range(3)]
version([fill[0], passed, fill[1], beyond, fill[2]], ["core"] * 5, at(20))
heard_in(fill[1], at(20) + 3600_000, skip_signals.PLAYLIST_URI)     # reached position 3
heard_in(fill[2], at(20) + 7200_000, "spotify:album:x")             # position 5, but from an album
q = queue()
check("longest wait first; 1 skip stays, a full play resets the skips",
      q == [oldest, beyond, older, full_again, one_skip], [t[:9] for t in q])
check("heard within 30 days is not due", recent not in q)
check("finished on fewer than 10 days is not due", thin not in q)
check("a playlist played past its position restarts the wait", passed not in q)
check("2 skip days since last finished leave the queue", two_skips not in q)
check("another release of the song shares its wait", twin not in q)
check("excluded songs stay out", oldest not in queue(exclude={oldest}))

marks = song_label.load()
meta = song_label.describe(q)
check("nothing may take the slot before an ok", not any(rotation.reserved_pass(meta[t], marks) for t in q))
_lib = rotation.library(now)
_head = [t for t, _ in rotation.due_queue(_lib, now_ms=now)][0]
db.upsert_play_events([{"track_id": _head, "played_at": now - 3600_000, "duration_ms": 180000, "ms_played": 180000}])
check("a play the library cannot see (profiling-paused) still ends the wait",
      _head not in [t for t, _ in rotation.due_queue(_lib, now_ms=now)])
with db.get_conn() as conn:
    conn.execute("DELETE FROM play_events WHERE track_id=? AND played_at=?", (_head, now - 3600_000))
_other = "otherrelease".ljust(22, "0")
db.upsert_track_cache([dict(db.get_cached_tracks([_head])[_head], track_id=_other)])
db.upsert_play_events([{"track_id": _other, "played_at": now - 3600_000, "duration_ms": 180000, "ms_played": 180000}])
check("… also when the hidden play was of another release of the song",
      _head not in [t for t, _ in rotation.due_queue(_lib, now_ms=now)])
with db.get_conn() as conn:
    conn.execute("DELETE FROM play_events WHERE track_id=?", (_other,))
    conn.execute("DELETE FROM track_cache WHERE track_id=?", (_other,))
# older's artist has 5 current favourites: core must not use up the combined cap first
current = [tid_(f"cur{i}", 0) for i in range(5)]
for i, t in enumerate(current):
    add_track(t, f"Current {i}", "artolder")
    play(t, now - 2 * 3600_000); play(t, now - DAY - 2 * 3600_000)
scores, _ = scorer.compute_affinity(now_ms=now, use_signals=False)
_cap, composer.MAX_PER_ARTIST_COMBINED = composer.MAX_PER_ARTIST_COMBINED, 3


def compose():
    pl = composer.compose_playlist(scores, dry_run=True, library=rotation.library(now))
    return pl, composer.LAST_INFO.get("reserved")


_, got = compose()
check("nothing approved → no reserved song", got == [], got)
out = rotation.approve([older, "nosuchtrack"], now)
check("ok records the approval and names unknown IDs", out[0].startswith("ok: older") and "unknown" in out[1], out)
pl, got = compose()
row = [t for t in pl if t["track_id"] == older]
check("the approved song takes the slot as a throwback", got == [older] and row
      and row[0]["source"] == "throwback", got)
check("…even when its artist's current songs would fill the cap",
      sum(1 for t in pl if t["artist_ids"] == ["artolder"] and t["source"] == "core") == 2)
rotation.approve([oldest], now)
_, got = compose()
check("one slot: the longest-waiting approved song", got == [oldest], got)
_load = rotation.load_config
rotation.load_config = lambda: dict(_load(), reserved_slots=0)
_, got = compose()
check("reserved_slots: 0 = off", got == [], got)
rotation.load_config = _load
_tb, composer._BASE["throwback"] = composer._BASE["throwback"], 0
_, got = compose()
check("no throwback slots → no reserved slot", got == [], got)
composer._BASE["throwback"] = _tb
song_label.mark_slow([meta[oldest]], now)
pl, got = compose()
check("a slow song leaves the slot to the next one", got == [older] and oldest not in {t["track_id"] for t in pl}, got)
listing = rotation._due_list()
check("due lists the queue with IDs and marks", f"{oldest}  slow" in listing and f"{older}  ok" in listing
      and f"{beyond}  -" in listing, listing)
db.add_to_blocklist(older, "test")
_, got = compose()
check("a blocklisted song never takes it", got == [] and older not in rotation._due_list(), got)
check("ok lifts a slow mark", "was marked slow" in rotation.approve([oldest], now + 1)[0]
      and song_label.load().label(meta[oldest]) == "ok")
composer.MAX_PER_ARTIST_COMBINED = _cap

zero = os.path.join(tmpdir, "zero.yaml")
with open(zero, "w") as f:
    f.write("rotation:\n  reserved_slots: 0\n  reserved_after_days: 0\n  reserved_fav_days: 5\n")
_cfgp, rotation._CFG_PATH = rotation._CFG_PATH, zero
c = rotation.load_config()
check("the validator accepts 0 slots only", c["reserved_slots"] == 0 and c["reserved_after_days"] == 30
      and c["reserved_fav_days"] == 5, c)
with open(zero, "w") as f:
    f.write("rotation:\n  reserved_slots: -1\n")
check("a negative slot count falls back to 1", rotation.load_config()["reserved_slots"] == 1)
rotation._CFG_PATH = _cfgp
c = rotation.load_config()
check("config.yaml: 1 slot, 30 days, 10 days",
      (c["reserved_slots"], c["reserved_after_days"], c["reserved_fav_days"]) == (1, 30, 10))

# ── 8. skips kept past the signal window (v2.30) ─────────────────────────────
print("8. stored skips")


def stored():
    with db.get_conn() as conn:
        return conn.execute("SELECT track_id, at_ms FROM rotation_skip ORDER BY at_ms").fetchall()


def keep(as_of):
    rotation.library(as_of)
    rotation.persist_verdicts()


fresh_db("skips.db")
k = fav("keep", 2, last=129)
signal(k, at(100), "skip"); signal(k, at(99), "skim")          # Spotify recorded neither
signal(k, at(98), "early_exit")                                # left late: not a skip
keep(at(50))                                                   # a refresh while they were in the window
check("sampler skips and skims are stored, a late exit is not", stored() == [(k, at(100)), (k, at(99))], stored())
SIGNALS.clear(); db.replace_skip_signals([])                   # 90 days on: the signals are gone
signal(k, at(3), "skip")
lib = rotation.library(now)
check("stored skips still count", len({skip_signals._listening_day(a) for a in lib[k]["skips"]}) == 3, lib[k]["skips"])
with db.get_conn() as conn:
    conn.execute("INSERT INTO profiling_pause (start_ms, end_ms, created_at) VALUES (?,?,?)",
                 (at(100.5), at(99.5), now))
check("…unless a later pause hides them", len(rotation.library(now)[k]["skips"]) == 2)
with db.get_conn() as conn:
    conn.execute("DELETE FROM profiling_pause")
r = rotation.update_retirements(rotation.library(now), now)
check("3 skip days across 100 days retire", k in r["retired"], r)
rotation.unretire(k, now)
rotation.update_retirements(rotation.library(now), now)
check("…and stay forgiven after unretire", k not in rotation.retired_ids())
keep(now)
check("the window is mirrored beside the history", [a for _, a in stored()] == [at(100), at(99), at(3)], stored())
SIGNALS.clear(); db.replace_skip_signals([])                   # judged again: no longer a skip
keep(now)
check("a skip judged again does not linger; older ones stay", [a for _, a in stored()] == [at(100), at(99)], stored())

skip_signals.enabled = _real_signals_enabled
shutil.rmtree(tmpdir, ignore_errors=True)
print(f"\n{'✓ PASS' if not fails else '✗ FAIL'}: {checks - len(fails)}/{checks} checks")
if fails:
    print("failed:", ", ".join(fails))
sys.exit(1 if fails else 0)
