#!/usr/bin/env python3
"""
Auto-tuner + new-song supply suite (v2.28).

Covers src/tuner.py (decisions only move on clear evidence, one lever at a time,
bounds, cooldown, shadow vs auto, revert) and the v2.28 supply changes in
src/llm_discovery.py (liked artists' new releases skip the known-artist cool-off,
release-scan order, the ALREADY_HEARD_ARTISTS prompt list and its trimming, the
fan-playlist scout with a fake Spotify) and src/rotation.py's depth-aware
never-reached rule.

Run:  python3 scripts/test_tuner_supply.py     (exit 0 on success)
Stdlib + PyYAML; temp DB; no network (Spotify calls are stubbed, DeepSeek never called).
"""
import atexit
import json
import os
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
tmpdir = tempfile.mkdtemp(prefix="tuner-supply-")
atexit.register(shutil.rmtree, tmpdir, ignore_errors=True)
db.DB_PATH = os.path.join(tmpdir, "test.db")
db.init_db()

import tuner  # noqa: E402
import llm_discovery as L  # noqa: E402

fails, checks = [], 0


def check(name, cond, detail=""):
    global checks
    checks += 1
    print(("  [✓] " if cond else "  [✗] ") + name + (f"  ({detail})" if detail else ""))
    if not cond:
        fails.append(name)


tuner._paused = lambda now_ms: False
CFG = tuner.load_config({})               # DEFAULTS, independent of the live config.yaml
CUR = {"new": 16, "throwback": 6, "front_window": 22, "spacing": 1}
SUP = {"avg_new": 16}


def recs(n_days, new=(0, 0), tb=(0, 0), deepest=25):
    """n_days listening records; new / tb = (finished, skipped) PER DAY."""
    today = tuner._day_start(now)
    return [{"ds": today - i * DAY, "deepest": deepest, "new_in_pl": 16,
             "counts": {"new": list(new), "throwback": list(tb), "fav": [20, 1]}} for i in range(n_days)]


print("tuner: decisions")
d = tuner.decide(recs(3, new=(0, 5)), CUR, CFG, SUP, {}, now)
check("too few listening days → no change", d["lever"] is None and "too little" in d["reason"], d["reason"])

d = tuner.decide(recs(7, new=(0, 1)), CUR, CFG, SUP, {}, now)
check("7 of 7 skipped is not enough evidence (min_judged 12): new unchanged", d["lever"] != "new", str(d))

d = tuner.decide(recs(7, new=(1, 3)), CUR, CFG, SUP, {}, now)          # 21/28 = 75%, range ~57–87%
check("new songs clearly over 50% → new 16 → 14", d["lever"] == "new" and d["new"] == 14, str(d))

d = tuner.decide(recs(7, new=(1, 3)), dict(CUR, new=8), CFG, SUP, {}, now)
check("at the minimum → spacing 1 → 2 instead", d["lever"] == "spacing" and d["new"] == 2, str(d))

d = tuner.decide(recs(7, new=(2, 2)), CUR, CFG, SUP, {}, now)          # 50%: range straddles the target
check("inside the band → new unchanged", d["lever"] != "new", str(d))

d = tuner.decide(recs(7, new=(4, 0)), dict(CUR, new=12), CFG, {"avg_new": 4}, {}, now)
check("few skips but supply is the limit → no more new songs", d["lever"] != "new", str(d))

d = tuner.decide(recs(7, new=(4, 0)), dict(CUR, new=12), CFG, {"avg_new": 14}, {}, now)
check("few skips and supply → new 12 → 14", d["lever"] == "new" and d["new"] == 14, str(d))

d = tuner.decide(recs(7, new=(2, 2), tb=(1, 2)), CUR, CFG, SUP, {}, now)   # tb 14/21 = 67%
check("throwbacks clearly over 25% → throwback 6 → 4", d["lever"] == "throwback" and d["new"] == 4, str(d))

d = tuner.decide(recs(7, new=(2, 2), tb=(1, 2)), dict(CUR, throwback=2), CFG, SUP, {}, now)
check("throwback at its minimum → not below 2", d["lever"] != "throwback", str(d))

d = tuner.decide(recs(7, new=(2, 2), tb=(5, 0), deepest=25), CUR, CFG, SUP, {}, now)
check("only one lever per night (throwback +2 wins before the window)",
      d["lever"] == "throwback" and d["new"] == 8, str(d))

d = tuner.decide(recs(8, new=(2, 2), tb=(3, 1), deepest=14), CUR, CFG, SUP, {}, now)
check("window follows reach: deepest 14 → window 22 → 18 (≤ 4 a night)", d["lever"] == "front_window" and d["new"] == 18
      and "position 14" in d["reason"], str(d))

d = tuner.decide(recs(8, new=(2, 2), tb=(3, 1), deepest=40), dict(CUR, front_window=26), CFG, SUP, {}, now)
check("window capped at 30", d["lever"] == "front_window" and d["new"] == 30, str(d))

since = {"new": now - 2 * DAY}
d = tuner.decide(recs(7, new=(1, 3)), CUR, CFG, SUP, since, now)
check("cooldown: new changed 2 days ago → waits", d["lever"] != "new", str(d))

c2 = dict(CFG, evidence_since="2026-12-11")
check("evidence_since → 04:00 SGT that day", tuner._since_ms(c2) == int(tuner.datetime(2026, 12, 11, 4, tzinfo=tuner.SGT).timestamp() * 1000))
check("no evidence_since → no floor", tuner._since_ms(CFG) == 0)
lo, hi = tuner.wilson(9, 12)
check("wilson: 9 of 12 skipped (75%) is still not clearly over 50%", lo < 0.5 < hi, f"{lo:.2f}–{hi:.2f}")
d = tuner.decide(recs(6, new=(1, 1)), CUR, dict(CFG, min_judged=12), SUP, {}, now)   # 6/12
check("6 of 12 → new unchanged", d["lever"] != "new", str(d))

print("\ntuner: modes, state, revert")
real_cfg = tuner.load_config
tuner.load_config = lambda full=None: dict(CFG, mode="shadow")
check("shadow: levers() is empty", tuner.levers() == {})
tuner._put("levers", {"throwback": 4}, now)
check("shadow: stored levers still not applied", tuner.levers() == {})
tuner.load_config = lambda full=None: dict(CFG, mode="auto")
check("auto: stored levers applied", tuner.levers() == {"throwback": 4})
with db.get_conn() as conn:
    conn.execute("INSERT INTO tuner_log (at_ms, mode, lever, old_value, new_value, applied, reason) "
                 "VALUES (?,?,?,?,?,?,?)", (now, "auto", "throwback", 6, 4, 1, "test"))
real_base = tuner.base_levers
tuner.base_levers = lambda full=None: {"new": 16, "throwback": 6, "front_window": 22, "spacing": 1}
msg = tuner.revert(now)
check("revert restores the old value (config value → override removed)",
      "4 → 6" in msg and "throwback" not in tuner.state(), msg)
check("revert twice → nothing to revert", tuner.revert(now) == "nothing to revert")
tuner._put("last_run", {"at": now, "mode": "shadow", "decision": {"lever": "throwback", "old": 6, "new": 4,
                                                                   "reason": "39% skipped"}, "alarm": "Only 3 new"}, now)
lines = tuner.report_lines(now)
check("shadow report line says trial / not applied + alarm",
      any("trial run, not applied" in l and "6 → 4" in l for l in lines) and any(l.startswith("⚠️") for l in lines),
      str(lines))
tuner.load_config, tuner.base_levers = real_cfg, real_base

print("\nsupply: liked artists, release order, prompt list")
ctx = {"known": {"A", "B", "C"}, "positive": {"B"}, "liked": {"C"}, "liked_ranked": ["C", "B", "D"],
       "now": now, "cfg": dict(L.DEFAULTS), "last_heard": {"A": now - DAY, "C": now - DAY}}
check("known non-positive artist heard recently → release blocked", L.release_blocked_artist("A", ctx))
check("liked artist → release NOT blocked (v2.28)", not L.release_blocked_artist("C", ctx))
src = L.release_sources([], [], ctx, dict(L.DEFAULTS, liked_release_max=5, positive_release_max=0), now)
check("liked artists (not positive) are scanned", [a for a, _ in src] == ["C", "D"], str(src))

prof = {"favourite_artists": [], "worked": [], "didnt_work": [], "more_from": [], "library_artists": ["X"] * 5,
        "already_heard": [f"Artist {i}" for i in range(150)], "do_not_suggest": [], "feedback_summary": {}}
info = {}
msgs = L.build_messages(prof, dict(L.DEFAULTS, prompt_chars_max=3500), "angle", 0.7, info)
user = msgs[1]["content"]
check("prompt carries ALREADY_HEARD_ARTISTS", "ALREADY_HEARD_ARTISTS" in user)
check("system rule names ALREADY_HEARD_ARTISTS", "ALREADY_HEARD_ARTISTS" in msgs[0]["content"])
left = len(json.loads(user.split("DATA (json):\n", 1)[1])["ALREADY_HEARD_ARTISTS"])
check("over prompt_chars_max → already_heard trimmed, never below 20",
      info["trimmed"].get("already_heard", 0) > 0 and left >= 20, f"{info} left={left}")

print("\nsupply: fan-playlist scout (fake Spotify)")
cfg = dict(L.DEFAULTS, scout_searches_per_night=1, scout_playlists_per_night=2, scout_max_tracks=5, search_gap_s=0,
           major_bsides_only=["BLACKPINK"])
check("girl-group playlist name accepted", L._scout_word_ok("KPOP Girl group Hits 2026", cfg))
check("boy group / ballad names rejected", not L._scout_word_ok("Kpop boy groups 2025", cfg)
      and not L._scout_word_ok("girl group ballads", cfg))
check("'gg' is a whole word: 'Biggest K-pop Hits' rejected", not L._scout_word_ok("Biggest K-pop Hits 2025", cfg))
check("'male' does not match 'female': 'Female K-pop Bangers' accepted", L._scout_word_ok("Female K-pop Bangers", cfg))
check("'(girls + bgs)' rejected", not L._scout_word_ok("kpop (girls + bgs) 2025", cfg))
check("Korean girl-group word accepted", L._scout_word_ok("2025 걸그룹 노래", cfg))


def tr(tid, artist, aid, date, name=None):
    return {"item": {"id": tid, "uri": f"spotify:track:{tid}", "name": name or f"Song {tid}", "duration_ms": 200000,
                     "is_playable": True, "artists": [{"id": aid, "name": artist}],
                     "album": {"name": "Album", "release_date": date, "album_type": "single"}}}


PL = "P" * 22
fake = {
    "search": {"playlists": {"items": [
        {"id": PL, "name": "KPOP Girl Groups 2025", "owner": {"id": "fan1"}, "tracks": {"total": 60}},
        {"id": "Q" * 22, "name": "Kpop boy groups", "owner": {"id": "fan2"}, "tracks": {"total": 80}},
        {"id": "R" * 22, "name": "Girl group editorial", "owner": {"id": "spotify"}, "tracks": {"total": 90}},
        None]}},
    "items": {"items": [tr("t" + "1" * 21, "NewGirls", "n" + "1" * 21, "2025-06-01"),
                        tr("t" + "2" * 21, "OldGirls", "o" + "2" * 21, "2023-01-01"),            # too old
                        tr("t" + "3" * 21, "KnownGirls", "A" * 22, "2025-08-01"),                # known artist
                        tr("t" + "4" * 21, "NewGirls", "n" + "1" * 21, "2025-07-01"),            # same artist again
                        tr("t" + "5" * 21, "Fresh", "f" + "5" * 21, "2026-02-02", name="Song (Inst.)"),  # version
                        tr("t" + "6" * 21, "Fresh2", "f" + "6" * 21, "2026-03-03"),
                        tr("t" + "7" * 21, "BLACKPINK", "b" + "7" * 21, "2025-07-11", name="JUMP"),   # major act
                        tr("t" + "8" * 21, "Rookies", "r" + "8" * 21, "2025-09-09", name="Night Sky (Piano Ver.)"),
                        {"item": None}]},
}
calls = []


def fake_get(endpoint, token, gap):
    calls.append(endpoint)
    return fake["search"] if endpoint.startswith("search") else fake["items"]


real_get = L._paced_get
L._paced_get = fake_get
sctx = {"cfg": cfg, "now": now, "known": {"A" * 22}, "positive": set(), "heard_ids": set(), "heard_sigs": set(),
        "heard_base": set(), "blocked": set(), "blocked_names": set(), "taken_ids": set(), "taken_sigs": set(),
        "taken_artists": set()}
try:
    rows, info = L.scout_new_songs("tok", "SG", sctx, L._Budget(600))
finally:
    L._paced_get = real_get
names = [r["title"] for r in rows]
check("scout keeps only the lane playlist (not boy groups / editorial)", info.get("found") == 1, str(info))
check("scout: 2025+ unheard artists only, one per artist, no versions",
      names == [f"Song t{'1' * 21}", f"Song t{'6' * 21}"], str(names))
check("scout rows are new_release / origin scout / taste-gated",
      all(r["kind"] == "new_release" and r["track"]["origin"] == "scout" and r["track"]["taste_gate"] for r in rows))
check("scout filtered reasons counted", info["filtered"].get("old") == 1 and info["filtered"].get("known_artist") == 1,
      str(info["filtered"]))
with db.get_conn() as conn:
    r = conn.execute("SELECT reads, yielded, last_read_at FROM scout_playlist WHERE playlist_id=?", (PL,)).fetchone()
check("scout skips MAJOR_BSIDES_ONLY acts", info["filtered"].get("major_act") == 1, str(info["filtered"]))
check("scout drops slow / OST title markers", info["filtered"].get("slow_word") == 1, str(info["filtered"]))
check("scout playlist marked read", r and r[0] == 1 and r[1] == 2 and r[2] == now, str(r))
check("playlist read asks for the market (region-blanked items skipped)", any("market=SG" in c for c in calls))

print("\ntuner: reviewer fixes")
d = tuner.decide(recs(7, new=(4, 0)), dict(CUR, new=12), CFG, {"avg_new": 11}, {}, now)
check("supply 11 < target 12 → no raise", d["lever"] != "new", str(d))
d = tuner.decide(recs(8, new=(2, 2), tb=(3, 1), deepest=40), CUR, CFG, SUP, {}, now)
check("window moves at most 4 a night (22 → 26)", d["lever"] == "front_window" and d["new"] == 26, str(d))
ch = tuner._day_start(now) - 2 * DAY + 19 * 3600 * 1000           # a change 2 days ago, 23:00
r = [x for x in recs(7) if x["ds"] > ch]
check("evidence starts the day AFTER a change", len(r) == 2, len(r))
d = tuner.decide(recs(7, new=(1, 3)), dict(CUR, new=8), CFG, SUP, {"spacing": now - DAY}, now)
check("spacing has its own cooldown", d["lever"] != "spacing", str(d))
with db.get_conn() as conn:
    conn.execute("DELETE FROM tuner_log")
    conn.execute("INSERT INTO tuner_log (at_ms, mode, lever, old_value, new_value, applied, reason, reverted_at) "
                 "VALUES (?,?,?,?,?,?,?,?)", (now - 3 * DAY, "auto", "throwback", 6, 4, 1, "t", now - DAY))
check("a revert restarts the cooldown (last change = the revert)", tuner._last_change("throwback", "auto") == now - DAY)
tuner.load_config = lambda full=None: dict(CFG, mode="auto")
tuner.base_levers = lambda full=None: {"new": 16, "throwback": 8, "front_window": 22, "spacing": 1}
tuner._put("levers", {"throwback": 4}, now)
tuner._put("levers_base", {"throwback": 6}, now)
check("config edited since the step → override dropped", tuner.levers() == {}, tuner.levers())
tuner._put("levers_base", {"throwback": 8}, now)
check("config unchanged → override applied", tuner.levers() == {"throwback": 4})
real_dr, real_sup = tuner.day_records, tuner.supply
tuner.day_records = lambda now_ms, days: recs(7, new=(1, 3))
tuner.supply = lambda now_ms, cfg: {"new_in_playlist": [2, 2, 2], "avg_new": 2.0, "picks_usable": 1, "releases": 0,
                                    "scouted": 0, "known_artist_share": 0.5}
with db.get_conn() as conn:
    conn.execute("DELETE FROM tuner_log")
o1 = tuner.run_nightly(now)
o2 = tuner.run_nightly(now + 60000)
check("first run tonight moves one lever (auto)", o1["decision"].get("lever") is not None, str(o1["decision"]))
check("a rerun the same night moves nothing", o2["decision"].get("lever") is None and "tonight" in o2["decision"]["reason"],
      str(o2["decision"]))
check("supply alarm while listening", bool(o1.get("alarm")))
tuner.day_records = lambda now_ms, days: [dict(x, ds=x["ds"] - 6 * DAY) for x in recs(7, new=(1, 3))]
o3 = tuner.run_nightly(now + 2 * DAY)
check("no supply alarm when away (no listening in 3 days)", not o3.get("alarm"), str(o3.get("alarm")))
tuner.day_records, tuner.supply = real_dr, real_sup
tuner.load_config, tuner.base_levers = real_cfg, real_base

print("\nrepeats are not new songs (v2.30)")
with db.get_conn() as conn:
    conn.execute("DELETE FROM playlist_version_track")
    conn.execute("DELETE FROM playlist_version")
    conn.execute("DELETE FROM tuner_log")
heavy = ["core"] * 24 + ["llm"] * 6 + ["wildcard"] * 1 + ["encore"] * 9       # 21 Dec: 7 new + 9 repeats
for n in range(3):
    db.save_playlist_version([(f"rep{n}{i:018d}", s) for i, s in enumerate(heavy)], now - (3 - n) * DAY)
s = tuner.supply(now, CFG)
check("supply counts first listens only", s["new_in_playlist"] == [7, 7, 7] and s["avg_new"] == 7.0
      and s["repeats_in_playlist"] == [9, 9, 9] and s["avg_filled"] == 16.0, s)
check("day records: repeats are not counted as new in the playlist",
      [r["new_in_pl"] for r in tuner.day_records(now - DAY + 3600_000, 1)] in ([], [7]))
real_dr = tuner.day_records
tuner.day_records = lambda now_ms, days: recs(7, new=(1, 3))
tuner.load_config = lambda full=None: dict(CFG, mode="shadow")
o = tuner.run_nightly(now)
tuner.day_records, tuner.load_config = real_dr, real_cfg
check("an encore-heavy list raises the supply alarm", "Only 7 new songs" in (o.get("alarm") or ""), o.get("alarm"))
d = tuner.decide(recs(7, new=(4, 0)), dict(CUR, new=12), CFG, {"avg_new": 9, "avg_filled": 12}, {}, now)
check("planned repeats don't read as a supply limit", d["lever"] == "new" and d["new"] == 14, str(d))
d = tuner.decide(recs(7, new=(4, 0)), dict(CUR, new=12), CFG, {"avg_new": 9, "avg_filled": 11}, {}, now)
check("favourites in new slots do", d["lever"] != "new", str(d))
import llm_report
_sup = tuner.supply
tuner.supply = lambda now_ms, cfg: {"new_in_playlist": [13], "repeats_in_playlist": [3], "picks_usable": 9,
                                    "releases": 4, "scouted": 0, "known_artist_share": None}
line = llm_report.supply_and_tuner_lines(now)[0]
tuner.supply = _sup
check("the report's supply line shows repeats apart", "has 13 new songs (+3 repeats)" in line, line)

print(f"\n{checks - len(fails)}/{checks} checks passed")
if fails:
    print("FAILED: " + ", ".join(fails))
    sys.exit(1)
