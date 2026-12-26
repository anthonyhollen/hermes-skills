#!/usr/bin/env python3
"""
Greyed-out song regression suite (v2.30.0, src/playability.py).

User 2026-12-26: songs Spotify shows greyed out kept landing on the playlist.
The refresh now reads the written playlist back and swaps dead rows. Covers:
  1. judging a read: clean, dead, blank, relinked, short / mismatched / no flag
  2. swaps and the second write: accepted, refused, applied-but-timed-out,
     unknown, stale re-read, rounds, no spare — the record matches the playlist
  3. deadlines: a timed-out PUT is still checked; the check's time is bounded
  4. memory (retry_days) and config
  5. composer: held-out IDs; spares never change the composed 40
  6. refresh end to end: ok whatever the check does; playlist_version, run_log,
     banner

Run:  python3 scripts/test_playability.py     (exit 0 on success)
Needs only the stdlib + PyYAML; no network, no live DB (a temp DB is created).
"""
import contextlib
import io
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
tmpdir = tempfile.mkdtemp(prefix="playability-")
db.DB_PATH = os.path.join(tmpdir, "test.db")
db.init_db()

import client, composer, playability, poller, refresher, rotation  # noqa: E402

fails, checks = [], 0


def check(name, cond, detail=""):
    global checks
    checks += 1
    print(f"  [{'✓' if cond else '✗'}] {name}" + (f"  ({detail})" if detail else ""))
    if not cond:
        fails.append(name)


def quiet(fn, *a, **k):
    """Run fn with its stderr warnings swallowed."""
    with contextlib.redirect_stderr(io.StringIO()):
        return fn(*a, **k)


def tid_(prefix, i):
    return f"{prefix}{i:03d}".ljust(22, "0")


def trk(tid, source="core", name=None):
    return {"track_id": tid, "uri": f"spotify:track:{tid}", "name": name or tid[:7], "source": source,
            "artist_ids": ["a" + tid[:7]], "artist_names": []}


def ids(tracks):
    return [t["uri"].split(":")[-1] for t in tracks]


class Spotify:
    """The playlist behind a fake client.get / client.put."""

    def __init__(self, uris=()):
        self.uris = list(uris)
        self.grey, self.blank, self.relinked, self.silent = set(), set(), {}, {}
        self.flag = True                 # send is_playable at all
        self.reads, self.writes = 0, []
        self.on_read, self.on_write = {}, {}     # call number → override

    def rows(self, uris=None):
        out = []
        for u in (self.uris if uris is None else uris):
            tid = u.split(":")[-1]
            if tid in self.blank:
                out.append({"item": None})
                continue
            item = {"id": tid, "uri": u, "name": tid[:7], "type": "track",
                    "artists": [{"id": "a" + tid[:7], "name": ""}]}
            if tid in self.silent:           # relinked without saying from what
                item["id"] = self.silent[tid]
            if tid in self.relinked:
                item.update(id=self.relinked[tid], linked_from={"id": tid})
            if self.flag:
                item["is_playable"] = tid not in self.grey
            out.append({"item": item, "is_local": False})
        return out

    def get(self, endpoint, token=None):
        if "/items?" not in endpoint:
            return {"snapshot_id": "before"}
        self.reads += 1
        self.endpoint = endpoint
        if self.reads in self.on_read:
            return self.on_read[self.reads](self)
        return {"items": self.rows(), "total": len(self.uris)}

    def put(self, endpoint, body=None, token=None):
        self.writes.append(list(body["uris"]))
        if len(self.writes) in self.on_write:
            return self.on_write[len(self.writes)](self, body["uris"])
        self.uris = list(body["uris"])
        return {"snapshot_id": f"s{len(self.writes)}"}


client.get_token = lambda: "fake-token"
client.get_user_market = lambda token=None: "SG"
_real_get, _real_put = client.get, client.put

LIST = [trk(tid_("song", i)) for i in range(40)]
SPARES = [trk(tid_("spare", i)) for i in range(20)]


def run(sp, tracks=LIST, spares=None, **kw):
    """verify_and_replace against the fake → (tracks, info, recorded lists)."""
    client.get, client.put = sp.get, sp.put
    sp.uris = [t["uri"] for t in tracks]
    with db.get_conn() as conn:
        conn.execute("DELETE FROM unplayable_track")
    left = list(SPARES if spares is None else spares)
    recorded = []
    out, info = quiet(playability.verify_and_replace, "tok", "PL", tracks,
                      lambda t: left.pop(0) if left else None,
                      on_write=lambda t, s: recorded.append((ids(t), s)), **kw)
    client.set_deadline(None)
    return out, info, recorded


def held():
    return playability.blocked_ids()


def on_list(sp, out):
    """The invariant: what we say is on the playlist is what is on it."""
    return [t["uri"] for t in out] == sp.uris


# ── 1. judging a read ────────────────────────────────────────────────────────
print("1. judging a read")
sp = Spotify()
out, info, rec = run(sp)
check("clean list: one read, no write", sp.reads == 1 and not sp.writes and info["checked"]
      and out == LIST and not info["error"] and not rec, (sp.reads, info["error"]))
check("the read asks for the user's market", "market=SG" in sp.endpoint and "limit=50" in sp.endpoint)
check("clean list: no banner line", playability.banner_line(info) is None)

sp = Spotify(); dead = {ids(LIST)[3], ids(LIST)[9]}; sp.grey = set(dead)
out, info, rec = run(sp)
check("two dead rows: swapped in place, one write, one confirm read",
      len(sp.writes) == 1 and sp.reads == 2 and [out[3], out[9]] == SPARES[:2], (len(sp.writes), sp.reads))
check("… the rest is untouched and the list stays 40 long",
      len(out) == 40 and [t for i, t in enumerate(out) if i not in (3, 9)]
      == [t for i, t in enumerate(LIST) if i not in (3, 9)])
check("… recorded at once, matching the playlist", on_list(sp, out) and rec == [(ids(out), "s1")])
check("… and remembered", held() == dead and info["snapshot_id"] == "s1"
      and [f[2] for f in info["found"]] == ["not playable"] * 2, info["found"])
line = playability.banner_line(info)
check("… banner names the swapped songs", line.startswith("🔇 Greyed out: swapped out ")
      and LIST[3]["name"] in line and "\n" not in line, line)

sp = Spotify(); sp.blank = {ids(LIST)[0]}
out, info, rec = run(sp)
check("a blank item is dead", out[0] == SPARES[0] and held() == {ids(LIST)[0]}
      and info["found"][0][2] == "blank", info["found"])

sp = Spotify(); sp.relinked = {ids(LIST)[1]: tid_("other", 1), ids(LIST)[2]: tid_("other", 2),
                               ids(LIST)[4]: tid_("other", 4), ids(LIST)[5]: tid_("other", 5)}
out, info, rec = run(sp)
check("relinked rows are ours (matched by linked_from)", not info["error"] and not sp.writes, info["error"])
sp = Spotify(); sp.relinked = {ids(LIST)[1]: tid_("other", 1)}; sp.grey = {ids(LIST)[1]}
out, info, rec = run(sp)
check("a dead relinked row is swapped and our ID is held out", out[1] == SPARES[0] and held() == {ids(LIST)[1]})

sp = Spotify(); sp.silent = {ids(LIST)[i]: tid_("other", i) for i in (1, 2, 4, 5)}
out, info, rec = run(sp)
check("relinked rows without linked_from are still ours (name + artists)", not info["error"] and not sp.writes,
      info["error"])
sp = Spotify(); sp.silent = {ids(LIST)[1]: tid_("other", 1)}; sp.grey = {ids(LIST)[1]}
out, info, rec = run(sp)
check("… and a dead one is swapped, our ID held out", out[1] == SPARES[0] and held() == {ids(LIST)[1]})
sp = Spotify(); sp.silent = {ids(SPARES)[0]: tid_("other", 9)}; sp.grey = {ids(LIST)[1]}
out, info, rec = run(sp)
check("… a silently relinked spare is not mistaken for a stale read", not info["error"] and on_list(sp, out),
      info["error"])
sp = Spotify(); sp.grey = {ids(LIST)[3]}; sp.blank = {ids(SPARES)[0]}
out, info, rec = run(sp)
check("a dead spare that comes back blank is seen and replaced", len(sp.writes) == 2 and out[3] == SPARES[1]
      and held() == {ids(LIST)[3], ids(SPARES)[0]} and on_list(sp, out) and not info["error"],
      (len(sp.writes), info["error"]))
# round 2's re-read returns the list from before round 1: its blank row must not condemn the good spare there
sp = Spotify(); sp.blank = {ids(LIST)[3]}; sp.grey = {ids(LIST)[9], ids(SPARES)[1]}
sp.on_read[3] = lambda s: {"items": s.rows([t["uri"] for t in LIST])}
out, info, rec = run(sp)
check("an older list on the re-read is not judged: the good spare is not held out",
      held() == {ids(LIST)[3], ids(LIST)[9], ids(SPARES)[1]} and info["error"] == "couldn't re-check after the swap"
      and on_list(sp, out), (sorted(h[:8] for h in held()), info["error"]))

sp = Spotify()
sp.on_read[1] = lambda s: {"items": [dict(r, item=dict(r["item"], is_playable=None,
                                                       restrictions={"reason": "market"})) if i == 7 else r
                                     for i, r in enumerate(s.rows())]}
out, info, rec = run(sp)
check("a restriction reason is dead", out[7] == SPARES[0] and info["found"][0][2] == "market", info["found"])


def untouched(name, sp, want):
    out, info, rec = run(sp)
    check(name, out == LIST and not sp.writes and not rec and held() == set() and not info["checked"]
          and want in (info["error"] or ""), info["error"])
    check(f"… and the banner says it could not check",
          (playability.banner_line(info) or "").startswith("ℹ️ Couldn't check for greyed-out songs"),
          playability.banner_line(info))


sp = Spotify(); sp.grey = {ids(LIST)[3]}
sp.on_read[1] = lambda s: {"items": s.rows()[:39]}
untouched("short read: nothing changed or remembered", sp, "39 of 40")
sp = Spotify(); sp.grey = {ids(LIST)[3]}
sp.on_read[1] = lambda s: {"items": s.rows(list(reversed(s.uris)))}
untouched("mismatched list: nothing changed or remembered", sp, "didn't match")
sp = Spotify(); sp.flag = False; sp.blank = {ids(LIST)[3]}
untouched("no is_playable anywhere: nothing changed or remembered", sp, "no playability data")
sp = Spotify(); sp.grey = set(ids(LIST)[:9])
untouched("9 dead rows: not trusted", sp, "too many")
sp = Spotify(); sp.on_read[1] = lambda s: {"error": {"status": 500, "message": "secret body"}}
untouched("failed read", sp, "read failed")
sp = Spotify(); sp.on_read[1] = lambda s: {"items": [{"item": "nonsense"}, None, 3]}
untouched("junk rows", sp, "3 of 40")

sp = Spotify(); sp.grey = set(ids(LIST)[:8])
out, info, rec = run(sp)
check("8 dead rows are swapped", out[:8] == SPARES[:8] and on_list(sp, out) and not info["error"], info["error"])

# a row holding a song we didn't write is never judged, so its slot's song is not held out
sp = Spotify(); stranger = tid_("strange", 0); sp.grey = {stranger}
sp.on_read[1] = lambda s: {"items": [{"item": {"id": stranger, "is_playable": False}} if i == 6 else r
                                     for i, r in enumerate(s.rows())]}
out, info, rec = run(sp)
check("a mismatched dead row is left alone", not sp.writes and held() == set() and info["checked"])

# ── 2. swaps and the second write ────────────────────────────────────────────
print("2. the replacement write")
GREY = {ids(LIST)[3], ids(LIST)[9]}


def refused(s, uris):
    return {"error": {"status": 0, "message": "run deadline reached"}}


def applied_but_timed_out(s, uris):
    s.uris = list(uris)
    return {"error": {"status": 0, "message": "max retries exceeded"}}


def raises(s, uris):
    s.uris = list(uris)
    raise OSError("curl vanished")


sp = Spotify(); sp.grey = set(GREY); sp.on_write[1] = refused
out, info, rec = run(sp)
check("refused write: old list kept, matches the playlist", out == LIST and on_list(sp, out) and not rec
      and info["replaced"] == [] and info["error"] == "the replacement write failed", info["error"])
check("… the dead IDs are still held out from tomorrow", held() == GREY and len(info["left"]) == 2)
line = playability.banner_line(info)
check("… banner: still on the playlist", "still on the playlist" in line and "write failed" in line, line)

for label, fn in (("timed out but applied", applied_but_timed_out), ("raised but applied", raises)):
    sp = Spotify(); sp.grey = set(GREY); sp.on_write[1] = fn
    out, info, rec = run(sp)
    check(f"write {label}: the new list is recorded", [out[3], out[9]] == SPARES[:2] and on_list(sp, out)
          and rec and rec[-1][0] == ids(out) and len(info["replaced"]) == 2 and not info["error"], info["error"])

sp = Spotify(); sp.grey = set(GREY); sp.on_write[1] = applied_but_timed_out
sp.on_read[2] = lambda s: {"error": {"status": 0}}
out, info, rec = run(sp)
check("write unknown and unreadable: keep the recorded list, say so", out == LIST and not rec
      and info["error"] == "couldn't confirm the replacement write" and len(info["unconfirmed"]) == 2
      and info["left"] == [], info)
line = playability.banner_line(info)
check("… banner: may still be there", "may still be there" in line, line)

sp = Spotify(); sp.grey = set(GREY)
sp.on_read[2] = lambda s: {"error": {"status": 500}}
out, info, rec = run(sp)
check("write accepted, re-read fails: the new list stands", [out[3], out[9]] == SPARES[:2]
      and on_list(sp, out) and rec[-1][0] == ids(out) and "re-check" in info["error"], info["error"])

sp = Spotify(); sp.grey = set(GREY); old_uris = [t["uri"] for t in LIST]
sp.on_read[2] = lambda s: {"items": s.rows(old_uris)}
out, info, rec = run(sp)
check("stale re-read: new list stands, nothing more swapped or held out", len(sp.writes) == 1
      and on_list(sp, out) and held() == GREY and "re-check" in info["error"], (len(sp.writes), held() - GREY))

sp = Spotify(); sp.grey = GREY | {ids(SPARES)[0]}
out, info, rec = run(sp)
check("a dead spare is swapped in round 2", len(sp.writes) == 2 and on_list(sp, out) and out[3] == SPARES[2]
      and out[9] == SPARES[1] and info["left"] == [] and rec[-1] == (ids(out), "s2"), ids(out)[3])
check("… all three are held out", held() == GREY | {ids(SPARES)[0]})

sp = Spotify(); sp.grey = GREY | set(ids(SPARES))
out, info, rec = run(sp)
check("never more than 2 replacement writes", len(sp.writes) == 2 and sp.reads == 3 and len(info["left"]) == 2
      and on_list(sp, out), (len(sp.writes), sp.reads, info["left"]))

sp = Spotify(); sp.grey = GREY | {ids(SPARES)[0]}; sp.on_write[2] = refused
out, info, rec = run(sp)
check("round 2 refused: round 1 stays recorded", on_list(sp, out) and out[3] == SPARES[0]
      and rec[-1][0] == ids(out) and info["left"] == [SPARES[0]["name"]], (info["left"], info["error"]))

sp = Spotify(); sp.grey = set(GREY)
out, info, rec = run(sp, spares=[])
check("no spare: nothing written, banner says what is left", not sp.writes and out == LIST
      and "still on the playlist" in playability.banner_line(info), info["left"])
sp = Spotify(); sp.grey = set(GREY)
out, info, rec = run(sp, spares=SPARES[:1])
check("one spare: one swapped, one left", out[3] == SPARES[0] and out[9] == LIST[9] and len(out) == 40
      and on_list(sp, out) and info["left"] == [LIST[9]["name"]], info["left"])

sp = Spotify(); sp.grey = set(GREY)
client.get, client.put = sp.get, sp.put
sp.uris = [t["uri"] for t in LIST]
left = list(SPARES)
out, info = quiet(playability.verify_and_replace, "tok", "PL", LIST, lambda t: left.pop(0),
                  on_write=lambda t, s: (_ for _ in ()).throw(RuntimeError("db locked")))
check("a failing record callback does not stop the swap", on_list(sp, out) and len(info["replaced"]) == 2)
sp.uris = [t["uri"] for t in LIST]
out, info = quiet(playability.verify_and_replace, "tok", "PL", LIST,
                  lambda t: (_ for _ in ()).throw(RuntimeError("boom")))
check("a crash inside the check never raises", isinstance(out, list) and len(out) == 40 and info["error"], info["error"])
client.set_deadline(None)

# ── 3. deadlines (real client.api over a fake transport and clock) ──────────
print("3. deadlines")
client.get, client.put = _real_get, _real_put


class Clock:
    t = 1000.0

    def monotonic(self):
        return self.t

    def sleep(self, s):
        self.t += s

    def __getattr__(self, name):
        return getattr(time, name)


def timed(put_s, get_s, apply=True, put_fails=True, grey=GREY):
    """get_s: seconds per read, or a list (one per read, the last repeating)."""
    sp, clock = Spotify([t["uri"] for t in LIST]), Clock()
    sp.grey = set(grey)

    def transport(method, endpoint, token, body=None, max_time=30):
        if method == "PUT":
            clock.t += put_s
            if apply:
                sp.put(endpoint, body)
            if put_fails:
                return {"error": {"status": 0, "message": "request timed out"}}, 0, None
            return {"snapshot_id": "s1"}, 200, None
        clock.t += get_s if not isinstance(get_s, list) else get_s[min(sp.reads, len(get_s) - 1)]
        return sp.get(endpoint), 200, None

    saved = client.time, playability.time, client._do_request
    client.time = playability.time = clock
    client._do_request = transport
    try:
        left = list(SPARES)
        t0 = clock.t
        out, info = quiet(playability.verify_and_replace, "tok", "PL", LIST, lambda t: left.pop(0),
                          budget_s=60, confirm_s=45)
        return sp, out, info, clock.t - t0
    finally:
        client.time, playability.time, client._do_request = saved
        client.set_deadline(None)


sp, out, info, took = timed(put_s=35, get_s=1)
check("a timed-out PUT that applied is still confirmed and recorded", on_list(sp, out) and out[3] == SPARES[0]
      and not info["error"], (info["error"], took))
check("… within budget + confirm", took <= 105, took)
sp, out, info, took = timed(put_s=35, get_s=1, apply=False)
check("a timed-out PUT that did not apply keeps the old list", on_list(sp, out) and out == LIST
      and info["error"] == "the replacement write failed", info["error"])
sp, out, info, took = timed(put_s=35, get_s=24, apply=True)
check("slow reads: the check still ends within budget + confirm", took <= 105 and on_list(sp, out), took)
sp, out, info, took = timed(put_s=1, get_s=30, put_fails=False)
check("no time for a write: nothing written, the list stands", on_list(sp, out) and not sp.writes
      and info["error"] == "ran out of time" and took <= 60, (took, len(sp.writes), info["error"]))
# round 1 fits, its re-read is slow and shows a dead spare: round 2 must not start a write (or its confirm read)
sp, out, info, took = timed(put_s=1, get_s=[1, 30, 30], put_fails=False, grey=GREY | {ids(SPARES)[0]})
check("a slow re-read leaves no time for round 2: one write, within budget + confirm", len(sp.writes) == 1
      and sp.reads == 2 and on_list(sp, out) and took <= 105 and info["left"] == [SPARES[0]["name"]]
      and info["error"] == "ran out of time", (len(sp.writes), sp.reads, took, info["left"], info["error"]))
saved_get, sp = client.get, Spotify()
client.get = sp.get
out, info = quiet(playability.verify_and_replace, "tok", "PL", LIST, lambda t: None, budget_s=20)
check("no time left in the run: not even read", sp.reads == 0 and "no time left" in info["error"], info["error"])
client.get = saved_get
check("stage budgets fit the watchdog with the confirm read",
      refresher.POLL_BUDGET_S + refresher.COMPOSE_BUDGET_S + refresher.SNAPSHOT_BUDGET_S
      + refresher.WRITE_BUDGET_S + refresher.VERIFY_BUDGET_S <= refresher.RUN_CEILING_S < 600
      and refresher.RUN_CEILING_S - refresher.CONFIRM_BUDGET_S - refresher.VERIFY_BUDGET_S > 0)

# ── 4. memory and config ─────────────────────────────────────────────────────
print("4. memory and config")
with db.get_conn() as conn:
    conn.execute("DELETE FROM unplayable_track")
old, fresh = tid_("memold", 0), tid_("memnew", 0)
playability.remember([(old, "Old", "market")], 14, now - 15 * DAY)
playability.remember([(fresh, "New", "market")], 14, now - 13 * DAY)
check("held out for retry_days, then may return", held() == {fresh}, held())
playability.remember([(old, "Old", "market")], 14, now)
check("seen dead again → held out again", held() == {old, fresh})

cfg_file = os.path.join(tmpdir, "cfg.yaml")
_cfgp, playability._CFG_PATH = playability._CFG_PATH, cfg_file


def cfg_from(text):
    with open(cfg_file, "w") as f:
        f.write(text)
    return playability.load_config()


for off in ("off", "false", "no", "'off'", "0"):
    check(f"enabled: {off} switches it off", cfg_from(f"playability:\n  enabled: {off}\n")["enabled"] is False)
check("off: nothing is held out", held() == set())
sp = Spotify()
client.get = sp.get
out, info = playability.verify_and_replace("tok", "PL", LIST, lambda t: None)
check("off: no read, no banner", sp.reads == 0 and out == LIST and playability.banner_line(info) is None)
check("missing block → on with the defaults", cfg_from("rotation: {}\n") == playability.DEFAULTS)
c = cfg_from("playability:\n  retry_days: soon\n  max_rounds: -1\n  max_bad: .inf\n")
check("bad values fall back to the defaults", c == playability.DEFAULTS, c)
check("unreadable config → defaults", cfg_from("playability: [\n") == playability.DEFAULTS)
playability._CFG_PATH = _cfgp
check("shipped config: on", playability.load_config() == playability.DEFAULTS)

# ── 5. composer ──────────────────────────────────────────────────────────────
print("5. composer")
with db.get_conn() as conn:
    conn.execute("DELETE FROM unplayable_track")


def add_track(tid, name, artist):
    db.upsert_track_cache([{"track_id": tid, "name": name, "artist_ids": [artist],
                            "duration_ms": 180000, "album_name": "Album"}])


fav = [tid_("fav", i) for i in range(60)]
for i, t in enumerate(fav):
    add_track(t, f"Fav {i}", f"artFav{i}")
    db.upsert_play_events([{"track_id": t, "played_at": now - d * DAY - 2 * 3600_000, "duration_ms": 180000,
                            "ms_played": 180000} for d in (0, 1)])
scores = {t: 3.0 - i * 0.01 for i, t in enumerate(fav)}


def new_song(prefix, i, source):
    return dict(trk(tid_(prefix, i), source, f"{prefix} {i}"), duration_ms=180000, album_name="New")


SUPPLY = lambda *a, **k: {"picks": [new_song("pick", i, "llm") for i in range(20)],
                          "releases": [new_song("rel", i, "wildcard") for i in range(8)],
                          "encores": [new_song("enc", i, "encore") for i in range(4)],
                          "encore_slots": 3, "more_from_slots": 0, "status": {"status": "ok", "age_h": 1.0}}
_supply, composer._llm_candidates = composer._llm_candidates, SUPPLY


def compose(seed=7):
    random.seed(seed)
    return composer.compose_playlist(scores, dry_run=True)


def key(pl):
    return [(t["track_id"], t["source"]) for t in pl]


pl = compose()
before = key(pl)
in_pool = {t["track_id"] for t in pl}
spares = {}
for src in ("llm", "wildcard", "encore", "core", "throwback", "fallback", "llm"):
    got = composer.substitute({"source": src})
    spares.setdefault(src, []).append(got)
handed = [t for v in spares.values() for t in v if t]
check("asking for spares leaves the composed list alone", key(pl) == before and len(pl) == 40)
check("… and the next compose too", key(compose()) == before)
compose()
check("spares are never on the playlist or handed out twice",
      not in_pool & {t["track_id"] for t in handed} and len(handed) == len({t["track_id"] for t in handed}))
check("same section first", [spares[s][0]["source"] for s in ("llm", "wildcard", "encore", "core")]
      == ["llm", "wildcard", "encore", "core"], {s: v[0] and v[0]["source"] for s, v in spares.items()})
check("no throwback spare → a favourite", spares["throwback"][0]["source"] == "core")

dead_fav, dead_pick = pl[0]["track_id"], next(t["track_id"] for t in pl if t["source"] == "llm")
playability.remember([(dead_fav, "x", "market"), (dead_pick, "y", "market")], 14)
pl2 = compose()
check("held-out IDs are not composed", not {dead_fav, dead_pick} & {t["track_id"] for t in pl2} and len(pl2) == 40)
info = {"core": 0, "llm": 0, "scouted": 0, "note": None}
composer.recount(info, [{"source": "core"}, {"source": "llm"}, {"source": "wildcard", "origin": "scout"}])
check("recount updates only the counts it has", info == {"core": 1, "llm": 1, "scouted": 1, "note": None}, info)

# ── 6. refresh end to end ────────────────────────────────────────────────────
print("6. refresh")
poller.poll_listening_events = lambda: None
with db.get_conn() as conn:
    conn.execute("DELETE FROM unplayable_track")


def refresh(grey_at=(), setup=None):
    """One refresh against the fake; the rows at grey_at (0-based) are dead."""
    sp = Spotify()
    with db.get_conn() as conn:
        conn.execute("DELETE FROM unplayable_track")

    def first_write(s, uris):
        s.uris = list(uris)
        s.written = list(uris)
        s.grey = {uris[i].split(":")[-1] for i in grey_at}
        return {"snapshot_id": "s0"}

    sp.on_write[1] = first_write
    if setup:
        setup(sp)
    client.get, client.put = sp.get, sp.put
    random.seed(7)
    result = quiet(refresher.refresh_playlist)
    version = db.get_playlist_versions(0)[-1]
    row = db.get_last_runs("refresh", 50)
    row = max(row, key=lambda r: r["run_id"])
    return sp, result, version, json.loads(row["detail"]), row


def matches(sp, version):
    return [f"spotify:track:{t}" for t in version["tracks"]] == sp.uris


def run_id_of(version):
    with db.get_conn() as conn:
        return conn.execute("SELECT run_id FROM playlist_version WHERE version_id=?",
                            (version["version_id"],)).fetchone()[0]


n0 = len(db.get_playlist_versions(0))
sp, result, version, detail, row = refresh()
check("clean refresh: ok, one write, one read", result["status"] == "ok" and len(sp.writes) == 1 and sp.reads == 1)
check("… one version stored, linked to the run", len(db.get_playlist_versions(0)) == n0 + 1
      and run_id_of(version) == row["run_id"] and matches(sp, version) and version["snapshot_id"] == "s0")

sp, result, version, detail, row = refresh(grey_at=(3, 9))
gone = {sp.written[3], sp.written[9]}
check("two dead songs: ok, swapped, record = playlist", result["status"] == "ok" and len(sp.writes) == 2
      and matches(sp, version) and not gone & set(sp.uris) and len(version["tracks"]) == 40)
check("… one version per refresh", len(db.get_playlist_versions(0)) == n0 + 2 and run_id_of(version) == row["run_id"])
check("… snapshot is the replacement write's", version["snapshot_id"] == "s2"
      and detail["snapshot_id_after"] == "s2", version["snapshot_id"])
check("… run_log and result carry what happened", len(detail["playability"]["replaced"]) == 2
      and result["playability"]["replaced"] and len(detail["playability"]["found"]) == 2)
check("… section counts follow the final list", detail["llm"]["llm"] == version["sources"].count("llm")
      and detail["llm"]["core"] == version["sources"].count("core"),
      (detail["llm"]["llm"], version["sources"].count("llm")))
check("… 'new since yesterday' counts the final list",
      result["changed"] == len(set(version["tracks"]) - set(db.get_playlist_versions(0)[-2]["tracks"])),
      result["changed"])
check("… only the dead positions changed", [i for i, (a, b) in enumerate(zip(sp.written, sp.uris)) if a != b]
      == [3, 9])

sp, result, version, detail, row = refresh(grey_at=(3,), setup=lambda s: s.on_write.update({2: refused}))
check("second write fails: still ok, record = the first write", result["status"] == "ok" and matches(sp, version)
      and sp.uris == sp.written and row["status"] == "ok")
sp, result, version, detail, row = refresh(grey_at=(3,),
                                           setup=lambda s: s.on_write.update({2: applied_but_timed_out}))
check("second write times out but applies: record = the new list", result["status"] == "ok" and matches(sp, version)
      and sp.uris != sp.written)

_verify = playability.verify_and_replace
playability.verify_and_replace = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("bug"))
sp, result, version, detail, row = refresh(grey_at=(3,))
playability.verify_and_replace = _verify
check("a crashing check: still ok, record stands", result["status"] == "ok" and matches(sp, version)
      and result["playability"]["error"] == "the check crashed")


seen = []


def cut_off(s):
    def die(_):
        raise KeyboardInterrupt        # stands in for the watchdog killing the run
    seen.append(s)
    s.on_read[2] = die


before_n = len(db.get_playlist_versions(0))
try:
    refresh(grey_at=(3,), setup=cut_off)
    interrupted = False
except KeyboardInterrupt:
    interrupted = True
client.set_deadline(None)
version = db.get_playlist_versions(0)[-1]
check("cut off after a swap: the swapped list is already recorded", interrupted
      and len(db.get_playlist_versions(0)) == before_n + 1 and matches(seen[0], version)
      and seen[0].uris != seen[0].written, version["snapshot_id"])

_save = db.save_playlist_version
calls = []


def save_once_locked(*a, **k):
    calls.append(1)
    if len(calls) == 1:
        raise RuntimeError("database is locked")
    return _save(*a, **k)


db.save_playlist_version = save_once_locked
sp, result, version, detail, row = refresh(grey_at=(3,))
db.save_playlist_version = _save
check("first record fails: stored after the check, matching", result["status"] == "ok" and matches(sp, version)
      and run_id_of(version) == row["run_id"])

# a swap that changes section: the recorded counts and the note follow the final list
composer._llm_candidates = lambda *a, **k: dict(SUPPLY(), picks=[new_song("pick", i, "llm") for i in range(12)],
                                                releases=[], encores=[])


def grey_first_pick(s):
    def write(s_, uris):
        s_.uris = list(uris)
        s_.written = list(uris)
        s_.grey = {next(u.split(":")[-1] for u in uris if u.split(":")[-1].startswith("pick"))}
        return {"snapshot_id": "s0"}
    s.on_write[1] = write


sp, result, version, detail, row = refresh(setup=grey_first_pick)
check("a pick swapped for a favourite: counts and note follow", version["sources"].count("llm") == 11
      and detail["llm"]["llm"] == 11 and "favourites filled" in (detail["llm"]["note"] or ""),
      (version["sources"].count("llm"), detail["llm"]["llm"], detail["llm"]["note"]))
composer._llm_candidates = SUPPLY

_update, calls = db.update_playlist_version, []


def update_once_locked(*a, **k):
    calls.append(1)
    if len(calls) == 1:
        raise RuntimeError("database is locked")
    return _update(*a, **k)


db.update_playlist_version = update_once_locked
sp, result, version, detail, row = refresh(grey_at=(3,))
db.update_playlist_version = _update
check("mid-check record fails: the end-of-run record still matches", result["status"] == "ok"
      and matches(sp, version) and len(calls) == 2, len(calls))

_verify, budgets = playability.verify_and_replace, []
playability.verify_and_replace = lambda *a, **k: (budgets.append(k["budget_s"]), (a[2], {}))[1]
refresher._check_playable("tok", LIST, None, int((time.time() - 480) * 1000))
refresher._check_playable("tok", LIST, None, int(time.time() * 1000))
playability.verify_and_replace = _verify
check("a slow run shortens the check; a quick one gets the full budget", budgets[0] < 20
      and budgets[1] == refresher.VERIFY_BUDGET_S, budgets)

composer._llm_candidates = _supply
client.get, client.put = _real_get, _real_put
shutil.rmtree(tmpdir, ignore_errors=True)
print(f"\n{'✓ PASS' if not fails else '✗ FAIL'}: {checks - len(fails)}/{checks} checks")
if fails:
    print("failed:", ", ".join(fails))
sys.exit(1 if fails else 0)
