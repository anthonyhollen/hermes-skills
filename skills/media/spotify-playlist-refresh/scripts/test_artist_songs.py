#!/usr/bin/env python3
"""v2.33 — new songs by artists the listener nearly always finishes.

Temp database, fake Spotify, no network. Run: python3 scripts/test_artist_songs.py
"""
import json, os, sys, tempfile, time
from pathlib import Path

SKILL = Path(__file__).resolve().parents[1]
SRC = SKILL / "spotify-refresh" / "src"
sys.path.insert(0, str(SRC))

import db  # noqa: E402

_TMP = tempfile.TemporaryDirectory(prefix="artist-songs-test-")
db.DB_PATH = os.path.join(_TMP.name, "test.db")
db.init_db()

import client, composer, daily_post, llm_discovery as L  # noqa: E402
import urllib.error  # noqa: E402


def _no_network(*a, **k):
    raise urllib.error.URLError("network disabled in tests")


L._OPENER.open = _no_network
client._do_request = lambda *a, **k: ({"error": {"status": 500, "message": "no network in tests"}}, 500, None)
composer.client.get_token = lambda: "tok"

FAILS: list[str] = []
PASSES = [0]


def check(name: str, cond, detail=""):
    if cond:
        PASSES[0] += 1
    else:
        FAILS.append(f"{name}: {detail}")


DAY = 86400000
NOW = int(time.time() * 1000)
CFG = dict(L.load_config())


def sid(tag: str) -> str:
    return (tag + "x" * 22)[:22]


ALPHA, BRAVO, CHARLIE, DELTA, ECHO, FOXTROT, GUEST = (sid("art" + c) for c in "ABCDEFG")
NAMES = {ALPHA: "Alpha", BRAVO: "Bravo", CHARLIE: "Charlie", DELTA: "Delta", ECHO: "Echo",
         FOXTROT: "Foxtrot", GUEST: "Guest"}
_clock = [NOW - 2 * DAY]


def cache(conn, tid, name, artists, album="Album"):
    conn.execute("INSERT OR REPLACE INTO track_cache VALUES (?,?,?,?,?,?)",
                 (tid, name, json.dumps(artists), 200000, NOW, album))


def plays(artist, tag, name, full, skips=0):
    tid = sid(tag)
    with db.get_conn() as conn:
        cache(conn, tid, name, [artist])
        for i in range(full + skips):
            _clock[0] -= 600000
            conn.execute("INSERT INTO play_events (track_id, played_at, ms_played, duration_ms) VALUES (?,?,?,?)",
                         (tid, _clock[0], 200000 if i < full else 20000, 200000))
        for i in range(skips):
            conn.execute("INSERT INTO skip_signal (track_id, at_ms, kind, source) VALUES (?,?,'skip','sampler')",
                         (tid, NOW - DAY - i * 1000))
    return tid


plays(FOXTROT, "f1", "Fox One", 20)
plays(FOXTROT, "f2", "Fox Two", 10)
plays(ALPHA, "a1", "Alpha One", 7)
plays(ALPHA, "a2", "Alpha Two", 5)
plays(BRAVO, "b1", "Bravo One", 5)
plays(BRAVO, "b2", "Bravo Two", 4)
plays(CHARLIE, "c1", "Same Song", 6)
plays(CHARLIE, "c2", "same  song", 6)
plays(DELTA, "d1", "Delta One", 10, skips=3)
plays(DELTA, "d2", "Delta Two", 10, skips=2)
plays(ECHO, "e1", "Echo One", 6)
banned = plays(ECHO, "e2", "Echo Two", 6)
db.add_to_blocklist(banned, "not liked")
plays(GUEST, "g1", "Guest Solo", 1)                       # known, not liked enough for anything
with db.get_conn() as conn:
    for aid, nm in NAMES.items():
        conn.execute("INSERT OR REPLACE INTO artist_cache (artist_id, name, cached_at) VALUES (?,?,?)", (aid, nm, NOW))

# ── 1. who qualifies ─────────────────────────────────────────────────────────
got = L.finished_artists(CFG, NOW)
check("≥10 finished of ≥2 songs at ≥90%, most finished first", got == [FOXTROT, ALPHA],
      [NAMES.get(a, a) for a in got])
check("a lower bar lets Bravo in", BRAVO in L.finished_artists(dict(CFG, artist_min_finished=9), NOW))
check("one song on two releases is one song (Charlie)", CHARLIE not in got)
check("an approved artist needs only the lower finished share (Delta, 80%)",
      DELTA in L.finished_artists(dict(CFG, artist_approved=[DELTA]), NOW) and DELTA not in got)
check("an approved artist still needs the finished plays (Bravo, 9)",
      BRAVO not in L.finished_artists(dict(CFG, artist_approved=[BRAVO]), NOW))
check("the shipped list is the 31 approved artists", len(set(CFG["artist_approved"])) == 31
      and all(L._BASE62_22.match(a) for a in CFG["artist_approved"]), len(CFG["artist_approved"]))

# a skip within 30 s leaves no track_cache row — it still counts against the artist
with db.get_conn() as conn:
    conn.execute("INSERT INTO play_segment (track_id, data, first_seen, exit_hi, end_reason) VALUES (?,?,?,?,?)",
                 (sid("quick"), json.dumps({"track_id": sid("quick"), "artist_ids": [ALPHA]}), NOW, NOW, "early"))
    for i in range(3):
        conn.execute("INSERT INTO skip_signal (track_id, at_ms, kind, source) VALUES (?,?,'skim','sampler')",
                     (sid("quick"), NOW - 7200000 - i))
check("quick skips of a never-cached song count", ALPHA not in L.finished_artists(CFG, NOW))
with db.get_conn() as conn:
    conn.execute("DELETE FROM skip_signal WHERE track_id = ?", (sid("quick"),))
    last = conn.execute("SELECT MAX(played_at) FROM play_events WHERE track_id = ?", (sid("a1"),)).fetchone()[0]
    for i in range(3):
        conn.execute("INSERT INTO skip_signal (track_id, at_ms, kind, source) VALUES (?,?,'skip','sampler')",
                     (sid("a1"), last + 60000 + i))
check("a wrap-around replay skip doesn't count", ALPHA in L.finished_artists(CFG, NOW))
with db.get_conn() as conn:
    conn.execute("DELETE FROM skip_signal WHERE track_id = ?", (sid("a1"),))

# ── 2. their songs ───────────────────────────────────────────────────────────
this_year = time.gmtime().tm_year


def album(tag, name, year, tracks):
    return {"id": sid("al" + tag), "name": name, "release_date": f"{year}-03-01", "album_type": "single"}, tracks


def track(tag, name, artists):
    return {"id": sid("t" + tag), "uri": f"spotify:track:{sid('t' + tag)}", "name": name, "duration_ms": 200000,
            "artists": [{"id": a, "name": NAMES[a]} for a in artists], "is_playable": True}


FOX = [album("new", "New One", this_year, [track("new", "New One", [FOXTROT])]),
       album("bal", "Night Ballad", this_year - 1, [track("bal", "Night Ballad", [FOXTROT])]),
       album("old", "Old Song", 2015, [track("old", "Old Song", [FOXTROT])]),
       album("fea", "Feature", this_year - 2, [track("fea", "Feature", [BRAVO, FOXTROT])]),
       album("hrd", "Fox One", this_year - 3, [track("bsd", "B Side", [FOXTROT]), track("hrd", "Fox One", [FOXTROT])]),
       album("thd", "Third", this_year - 4, [track("thd", "Third", [FOXTROT])])]
FOX.insert(1, album("tv", "Show (Original Television Soundtrack)", this_year, [track("tv", "Show Theme", [FOXTROT])]))
ALP = [album("gst", "Guest Jam", this_year, [track("gst", "Guest Jam", [ALPHA, GUEST])])]
CATALOGUE = {FOXTROT: FOX, ALPHA: ALP}
TRACKS = {a["id"]: t for lst in CATALOGUE.values() for a, t in lst}
calls: list[str] = []


def paced(endpoint, token, gap_s):
    calls.append(endpoint)
    aid = endpoint.split("/")[1]
    if "include_groups=single" in endpoint:
        return {"items": [a for a, _ in CATALOGUE.get(aid, [])]}
    return {"items": []}


def album_tracks(album_id, market, token):
    calls.append(f"albums/{album_id}/tracks")
    return TRACKS.get(album_id, [])


L._paced_get, composer._fetch_album_tracks = paced, album_tracks


def run_finder(dry=False, **over):
    calls.clear()
    ctx = L._context(dict(CFG, **over), NOW)
    ctx["dry_run"] = dry
    return L.artist_songs("tok", "SG", ctx, L._Budget(500))


rows, info = run_finder(dry=True, artist_calls_per_night=2)
check("call allowance: 2 calls = one artist's lists and no track reads", info["calls"] == 2 and not rows, info)

rows, info = run_finder()
titles = {a: [r["title"] for r in rows if r["artist_id"] == a] for a in (FOXTROT, ALPHA)}
check("title track first, newest first, then a b-side when the title is heard",
      titles[FOXTROT] == ["New One", "B Side"], titles)
check("slow word, soundtrack, pre-2018 and feature-only releases are left out",
      not {"Night Ballad", "Show Theme", "Old Song", "Feature"} & set(titles[FOXTROT]), titles)
check("a featured guest doesn't block a finished artist's song", titles[ALPHA] == ["Guest Jam"], titles)
check("rows are kind artist, marked origin artist",
      all(r["kind"] == "artist" and r["track"]["origin"] == "artist" and r["status"] == "resolved" for r in rows), rows)
check("calls = what was actually requested", info["calls"] == len(calls), (info["calls"], len(calls)))

rows2, info2 = run_finder()
check("second night: all from cache", info2["calls"] == 0 and len(rows2) == len(rows), info2)

with db.get_conn() as conn:
    conn.execute("DELETE FROM artist_catalogue")
_ok = L._paced_get
L._paced_get = lambda *a, **k: {"error": {"status": 429, "message": "local guard: hourly cap (120 catalogue calls)"}}
rows3, info3 = run_finder()
check("guard refusal stops the stage quietly", info3["stopped"] and info3["calls"] == 1 and not rows3, info3)
L._paced_get = _ok
check("switched off → nothing, no calls", run_finder(artist_songs_enabled=False)[0] == [] and not calls, calls)

with db.get_conn() as conn:
    conn.execute("DELETE FROM artist_catalogue")
    conn.execute("DELETE FROM album_tracks_cache")
_tr = composer._fetch_album_tracks
def bad_tracks(album_id, market, token):
    if album_id == FOX[0][0]["id"]:       # what the real parser does with a null item
        raise AttributeError("'NoneType' object has no attribute 'get'")
    return album_tracks(album_id, market, token)


composer._fetch_album_tracks = bad_tracks
L._paced_get = lambda e, t, g: {"items": [None, dict(FOX[-1][0], release_date=None, name=None)] + paced(e, t, g)["items"]}
rows4, info4 = run_finder()
check("a null item / date costs that release only",
      {r["artist_id"] for r in rows4} == {FOXTROT, ALPHA} and info4["errors"] >= 1, (info4, [r["title"] for r in rows4]))
composer._fetch_album_tracks, L._paced_get = _tr, _ok

calls.clear()
ctx = L._context(CFG, NOW)
ctx["dry_run"] = False
L.artist_songs("tok", "SG", ctx, L._Budget(500))
check("the release scan can still take the same songs", not ctx["taken_ids"] and not ctx["taken_sigs"],
      (ctx["taken_ids"], ctx["taken_sigs"]))

# ── 3. on the playlist ───────────────────────────────────────────────────────
rows, info = run_finder()
with db.get_conn() as conn:
    conn.execute("INSERT INTO llm_batch (created_at, status, detail) VALUES (?, 'ok', '{}')", (NOW,))
    bid = conn.execute("SELECT MAX(batch_id) FROM llm_batch").fetchone()[0]
L._save_rows(bid, rows, NOW)
liked = [sid(f"liked{i}") for i in range(40)]
with db.get_conn() as conn:
    for i, tid in enumerate(liked):
        cache(conn, tid, f"Fav {i}", [sid(f"lk{i}")])
    for tid in (sid("f1"), sid("f2")):
        cache(conn, tid, "Fox One" if tid == sid("f1") else "Fox Two", [FOXTROT])
scores = {tid: 3.0 - i * 0.01 for i, tid in enumerate(liked)}
scores.update({sid("f1"): 9.0, sid("f2"): 8.9})

pl = composer.compose_playlist(scores, dry_run=True)
art = [t for t in pl if t.get("origin") == "artist"]
check("one song per artist, as new-song (wildcard) entries marked more-from",
      sorted(t["artist_ids"][0] for t in art) == sorted([ALPHA, FOXTROT])
      and all(t["source"] == "wildcard" and t["_more_from"] for t in art), art)
check("40 songs", len(pl) == 40, len(pl))
check("banner counts them apart from new releases",
      "from artists you finish 2" in (composer.LAST_INFO.get("note") or "")
      and "new releases 0," in composer.LAST_INFO["note"].replace(" today", ","), composer.LAST_INFO.get("note"))
check("LAST_INFO counts", composer.LAST_INFO["artist_songs"] == 2 and composer.LAST_INFO["wildcard"] == 2,
      composer.LAST_INFO)

_cap = composer._artist_songs_max
composer._artist_songs_max = lambda: 1
pl = composer.compose_playlist(scores, dry_run=True)
check("the daily maximum holds", sum(1 for t in pl if t.get("origin") == "artist") == 1)
composer._artist_songs_max = _cap

rel = {"track_id": sid("release"), "uri": f"spotify:track:{sid('release')}", "name": "Comeback", "artist_ids": [BRAVO],
       "artist_names": ["Bravo"], "duration_ms": 200000, "album_name": "Comeback", "taste_gate": True,
       "release_date": time.strftime("%Y-%m-%d", time.gmtime(time.time() - DAY / 500)), "source": "wildcard"}
L._save_rows(bid, [{"kind": "new_release", "rank": 1, "artist": "Bravo", "title": "Comeback", "status": "resolved",
                    "track_id": rel["track_id"], "artist_id": BRAVO, "track": rel}], NOW)
with db.get_conn() as conn:      # Bravo unheard for a while: their new release is allowed
    conn.execute("UPDATE play_events SET played_at = played_at - ? WHERE track_id IN (?,?)",
                 (80 * DAY, sid("b1"), sid("b2")))
_counts = composer.WILDCARD_COUNT
composer.WILDCARD_COUNT = 1
pl = composer.compose_playlist(scores, dry_run=True)
check("a new release keeps its wildcard slot beside the artist songs",
      rel["track_id"] in {t["track_id"] for t in pl} and sum(1 for t in pl if t.get("origin") == "artist") == 2,
      [t["name"] for t in pl if t["source"] == "wildcard"])
composer.WILDCARD_COUNT = _counts

pl = composer.compose_playlist(scores, dry_run=True)
gone = next(t for t in pl if t["track_id"] == rel["track_id"])
spare = composer.substitute(gone)
check("a greyed-out release is not swapped for another artist song",
      spare is not None and spare.get("origin") != "artist", spare)
composer._artist_songs_max = lambda: 1       # leaves the other artist free to step in
pl = composer.compose_playlist(scores, dry_run=True)
lost = next(t for t in pl if t.get("origin") == "artist")
spare = composer.substitute(lost)
composer._artist_songs_max = _cap
check("a greyed-out artist song is swapped for an artist song first",
      spare is not None and spare.get("origin") == "artist" and spare["source"] == "wildcard", spare)

fox_song = next(r["track_id"] for r in rows if r["artist_id"] == FOXTROT)
db.save_playlist_version([(fox_song, "wildcard")], NOW - DAY)
check("the artist just served goes to the back", L.artist_turns([FOXTROT, ALPHA]) == [ALPHA, FOXTROT])

with db.get_conn() as conn:
    conn.execute("INSERT INTO skip_signal (track_id, at_ms, kind, source) VALUES (?,?,'skip','sampler')",
                 (sid("tgst"), NOW - 3600000))
cands = composer._artist_candidates(set(), set(), {sid("tgst")})
check("a skipped one is not offered again", sid("tgst") not in {c["track_id"] for c in cands})
cands = composer._artist_candidates({fox_song}, set(), None)
check("a heard one is not offered again", fox_song not in {c["track_id"] for c in cands})

_load = L.load_config
L.load_config = lambda: dict(_load(), artist_songs_enabled=False)
check("switched off → none composed", composer._artist_candidates(set(), set(), None) == [])
L.load_config = _load

with db.get_conn() as conn:
    conn.execute("INSERT INTO llm_pick (batch_id, kind, rank, status, track_id, fit, created_at) "
                 "VALUES (?, 'pick', 50, 'resolved', ?, 'close', ?)", (bid, fox_song, NOW))
    conn.execute("INSERT INTO llm_batch (created_at, status, detail) VALUES (?, 'ok', '{}')", (NOW,))
    later = conn.execute("SELECT MAX(batch_id) FROM llm_batch").fetchone()[0]
    conn.execute("INSERT INTO llm_pick (batch_id, kind, rank, status, track_id, created_at) "
                 "VALUES (?, 'artist', 1, 'resolved', ?, ?)", (later, fox_song, NOW))
check("a later artist row doesn't take over a pick's labels", L._pick_meta()[fox_song]["kind"] == "pick",
      L._pick_meta()[fox_song])

# ── 4. featured guests on DeepSeek picks ─────────────────────────────────────
ctx = L._context(CFG, NOW)
cand = {"track_id": sid("jenga"), "name": "Jenga", "artist_ids": [ALPHA, GUEST], "artist_names": ["Alpha", "Guest"],
        "duration_ms": 200000, "album_name": "Jenga", "uri": f"spotify:track:{sid('jenga')}"}
ctx.update(known={ALPHA, GUEST}, positive={ALPHA})
check("a liked main artist's pick passes despite a known guest", L._reject_reason(cand, ctx) is None,
      L._reject_reason(cand, ctx))
ctx.update(positive=set())
check("otherwise a known artist still blocks", L._reject_reason(cand, ctx) == "known_artist")

# ── 5. the post ──────────────────────────────────────────────────────────────
check("more-from wildcard entries sit under 'More from artists you finished'",
      daily_post._group("wildcard", {"mf": 1}) == "more")
check("other wildcard entries are unchanged", daily_post._group("wildcard", {}) == "released"
      and daily_post._group("wildcard", {"sc": 1}) == "fan")

print(f"{PASSES[0]} passed, {len(FAILS)} failed")
for f in FAILS:
    print("  FAIL", f)
sys.exit(1 if FAILS else 0)
