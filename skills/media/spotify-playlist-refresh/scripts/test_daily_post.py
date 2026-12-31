#!/usr/bin/env python3
"""
03:00 Discord post regression suite (v2.31.0, src/daily_post.py + src/post_call.py).

User 2026-12-30: the bare link and throwback count told them nothing. Covers:
  1. main post: groups, positions, headline (first listens only), back after a break
  2. yesterday: finished / skipped / probably, finished on a later go, nothing heard
  3. the thread: report card, then "your call"; what is left out when empty
  4. which favourites are offered, rotation of asks
  5. /profiling ok | slow <letters>, and the older slow forms still work
  6. sending: thread fallbacks, retries, nothing confirmed → plain banner
  7. the wrapper: [SILENT] after a card, the plain banner otherwise
  8. names from the read-back, post_meta, config

Run:  python3 scripts/test_daily_post.py     (exit 0 on success)
Needs only the stdlib + PyYAML; no network, no live DB (a temp DB is created);
Discord is faked.
"""
import atexit
import contextlib
import importlib.util
import io
import json
import os
import shutil
import socket
import sys
import tempfile
import time
import types
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path

SKILL = Path(__file__).resolve().parents[1]
SRC = SKILL / "spotify-refresh" / "src"
sys.path.insert(0, str(SRC))

import db  # noqa: E402

tmpdir = tempfile.mkdtemp(prefix="daily-post-")
atexit.register(shutil.rmtree, tmpdir, True)
db.DB_PATH = os.path.join(tmpdir, "test.db")
db.init_db()

import daily_post, playability, post_call, profiling_pause as profiling  # noqa: E402
import refresher, rotation, skip_signals, song_label  # noqa: E402


def _no_net(*a, **k):
    raise RuntimeError("the test tried to use the network")


socket.socket.connect = _no_net
urllib.request.urlopen = _no_net
REAL_SLEEP = time.sleep            # section 6 stubs it
_CFG = dict(rotation.DEFAULTS, loved_min_days=3)
rotation.load_config = lambda: dict(_CFG)          # not the live config.yaml
skip_signals.enabled = lambda: True

HOUR, DAY = 3_600_000, 86_400_000
AT = int(datetime(2026, 12, 30, 3, 0, tzinfo=daily_post.SGT).timestamp() * 1000)   # the new playlist
PREV = AT - DAY

fails, checks = [], 0


def check(name, cond, detail=""):
    global checks
    checks += 1
    print(f"  [{'✓' if cond else '✗'}] {name}" + (f"  ({detail})" if detail and not cond else ""))
    if not cond:
        fails.append(name)


def quiet(fn, *a, **k):
    with contextlib.redirect_stderr(io.StringIO()):
        return fn(*a, **k)


def tid(name):
    return name.ljust(22, "0")


# ── data ─────────────────────────────────────────────────────────────────────
def add(name, title, artist, version_artists=True):
    t = tid(name)
    db.upsert_track_cache([{"track_id": t, "name": title, "artist_ids": [tid("art" + name)],
                            "duration_ms": 180000, "album_name": "Album"}])
    db.upsert_artist_names([(tid("art" + name), artist, "test")])
    SONGS[t] = (title, artist if version_artists else None)
    return t


SONGS: dict[str, tuple] = {}
EVENTS, SIGNALS = [], []


def finished_days(t, n, newest_ago_days):
    """t heard to the end on n different days, the newest newest_ago_days before AT."""
    for i in range(n):
        EVENTS.append({"track_id": t, "played_at": AT - (newest_ago_days + i) * DAY + 9 * HOUR,
                       "duration_ms": 180000, "ms_played": 180000})


def signal(t, at, kind, source="sampler", **extra):
    SIGNALS.append(dict({"track_id": t, "at_ms": at, "kind": kind, "source": source, "duration_ms": 180000,
                         "score_ms": 180000 if kind == "completed" else 20000,
                         "exposure_ms": 20000, "exposure_hi_ms": 20000}, **extra))


def version(rows, applied):
    return db.save_playlist_version([(t, s, *SONGS[t]) for t, s in rows], applied_at=applied)


old = [add(f"old{i}", f"Old Song {i}", f"Old Artist {i}") for i in range(1, 6)]
for i, t in enumerate(old):
    finished_days(t, 10, 100 - 10 * i)             # old1 has waited longest
old_blocked = add("blocked", "Blocked One", "B")
old_slow = add("slowed", "Already Slow", "S")
old_ok = add("oked", "Already Approved", "K")
for t in (old_blocked, old_slow, old_ok):
    finished_days(t, 10, 200)
db.add_to_blocklist(old_blocked, "test")
song_label.mark_slow([song_label.describe([old_slow])[old_slow]], AT - 9 * DAY)
song_label.mark_ok(song_label.describe([old_ok])[old_ok], AT - 9 * DAY)

# yesterday's playlist and what happened on it
encore_a = add("encorea", "Encore A", "Ena")
llm_done = add("llmdone", "Deep Done", "Dee")
llm_skip = add("llmskip", "Deep Skip", "Dee")
wild_skip = add("wildskip", "Wild Skip", "Wil")
core_done = add("coredone", "Core Done", "Cor")
fav_skip = add("favskip", "Fav Skipped", "Fay", version_artists=False)
core_skip = add("coreskip", "Core Skipped", "Cee")
unreached = add("unreached", "Unreached", "Unn")
llm_maybe = add("llmmaybe", "Deep Maybe", "Dee")
finished_days(encore_a, 3, 2)
vid = version([(encore_a, "encore"), (llm_done, "llm"), (llm_skip, "llm"), (wild_skip, "wildcard"),
               (core_done, "core"), (fav_skip, "throwback"), (core_skip, "core"), (llm_maybe, "llm"),
               (unreached, "llm")], PREV)
for i, (t, kind) in enumerate([(encore_a, "completed"), (llm_done, "completed"), (llm_skip, "skip"),
                               (wild_skip, "skip"), (core_done, "completed"), (fav_skip, "skip"),
                               (core_skip, "skip")]):
    signal(t, PREV + 6 * HOUR + i * 200_000, kind)
signal(llm_maybe, PREV + 7 * HOUR, "inferred_skip", source="fallback", version_id=vid, position=8)
version([(llm_skip, "llm")], PREV + 9 * HOUR)       # a second run that day: finished this time
signal(llm_skip, PREV + 10 * HOUR, "completed")

# the new playlist
cur_again = add("curagain", "Again Song", "Ag")
cur_more = add("curmore", "More Song", "Mo")
cur_never = add("curnever", "Never *Heard* [x]", "Ne_v", version_artists=False)
cur_rel = add("currel", "Fresh Release", "Re")
cur_fan = add("curfan", "Fan Find", "Fa")
cur_graph = add("curgraph", "Graph Song", "Gr")
back_old = add("backold", "Back Old", "Ba")
back_recent = add("backrec", "Back Recent", "Br")
finished_days(back_old, 1, 100)
finished_days(back_recent, 1, 1)
db.upsert_play_events(EVENTS)
db.replace_skip_signals(SIGNALS)
CURRENT = [(cur_again, "encore"), (cur_more, "llm"), (cur_never, "llm"), (cur_rel, "wildcard"),
           (cur_fan, "wildcard"), (cur_graph, "discovery"), (core_done, "core"), (back_old, "throwback"),
           (back_recent, "throwback"), (old_ok, "throwback")]
version(CURRENT, AT)
META = {cur_more: {"mf": 1, "rd": "2022-01-01"}, cur_never: {"rd": "2023-05-02"},
        cur_rel: {"rd": "2026-12-25"}, cur_fan: {"sc": 1, "rd": "2026-12-20"}}
RESULT = {"applied_at": AT, "post_meta": META, "reserved": [old_ok], "inactive": None}


def card(post, word):
    cards = post["embeds"] + [e for r in post["replies"] for e in r["embeds"]]
    return next((e for e in cards if word in e["title"]), None)


# ── 1. main post ─────────────────────────────────────────────────────────────
print("1. main post")
post = daily_post.build(RESULT, ["⚠️ a warning"], record=True)
lines = post["content"].split("\n")
check("title comes first", lines[0] == "## 🎵 Spotify Playlist Refresh", lines[0])
check("headline counts first listens, not the repeat", lines[1] == "✨ 5 new songs today · 1 just released", lines[1])
check("says the thread needs a decision", lines[2] == "❓ 3 old favourites need your decision", lines[2])
check("warnings follow, after a blank line", post["content"].endswith(daily_post.SEP + "⚠️ a warning"))
new = card(post, "New today")
heads = [ln for ln in new["description"].split("\n") if ln.startswith("**")]
check("groups in order", [h.split(" ")[0] for h in heads] == ["**🔁", "**➕", "**🆕", "**✨", "**🎲", "**🧭"], heads)
check("card title and the new-to-you heading", new["title"] == "New today" and "**✨ New to you - DeepSeek picks**" in heads,
      (new["title"], heads))
check("title links the playlist", skip_signals.PLAYLIST_ID in new["url"])
check("release date, year, and no date for 'more from'",
      "Fresh Release · Re · 25 Dec" in new["description"] and "· 2023" in new["description"]
      and "2022" not in new["description"], new["description"])
check("positions match the playlist", "` 4` Fresh Release" in new["description"])
check("markdown in a title is escaped; name found without stored artists",
      "Never \\*Heard\\* \\[x\\] · Ne\\_v" in new["description"], new["description"])
back = card(post, "Back after")["description"]
check("back after a break: idle one with how long", "#8 Back Old · last played 3 mo ago" in back, back)
check("recently played throwback left out", "Back Recent" not in back)
check("approved song says so", "#10 Already Approved · you approved it" in back, back)
many = daily_post.back_after_break({"tracks": [tid(f"t{i}") for i in range(5)], "sources": ["throwback"] * 5},
                                   {tid(f"t{i}"): "x" for i in range(5)}, {}, set(), AT)
check("more than three are counted", many[0].endswith("*+ 2 more further down*"), many)
check("only repeats", daily_post.headline({"again": 2}) == "🔁 No new songs today · 2 repeats")
check("nothing new at all", daily_post.headline({}) == "🎧 Playlist updated · no new songs today")
long = daily_post._card("t", ["\n".join("x" * 80 for _ in range(60))])["description"]
check("a long card is cut on a line", len(long) <= daily_post.DESC_MAX + 2 and long.endswith("\n…"))

# ── 2. yesterday ─────────────────────────────────────────────────────────────
print("2. yesterday")
y = daily_post.yesterday(db.get_playlist_versions(0)[-1])
done = {s["track_id"] for s in y["songs"] if s["done"]}
missed = {s["track_id"] for s in y["songs"] if not s["done"]}
check("finished", done == {encore_a, llm_done, llm_skip, core_done}, done)
check("skipped", missed == {wild_skip, fav_skip, core_skip, llm_maybe}, missed)
check("unreached song not judged", unreached not in done | missed)
check("how far, and the label", y["reached"] == 8 and y["label"] == "Yesterday", y)
check("nothing heard → None", daily_post.yesterday({"applied_at": AT + 10 * DAY}) is None)

# ── 3. thread ────────────────────────────────────────────────────────────────
print("3. thread")
check("thread name", post["thread"] == "30 Dec · yesterday + your call", post["thread"])
check("report first, then your call", [r["kind"] for r in post["replies"]] == ["report", "call"])
report = card(post, "you got to")
text = report["description"]
check("report title and totals", report["title"] == "Yesterday · you got to #8" and text.startswith("4 finished · 4 skipped"), text)
check("a repeat is marked, a favourite gets the cap",
      "🔁 Encore A · Ena 🎓" in text and "*🔁 = a repeat · 🎓 = now a favourite*" in text, text)
check("inferred skip says probably", "Deep Maybe · Dee *(probably)*" in text, text)
check("skipped favourites are pointed at, not listed",
      "+ 2 favourites skipped: see next message" in text and "Fav Skipped" not in text, text)
check("core song finished is not called new", "Core Done" not in text)
bring, slow = card(post, "Bring these back"), card(post, "Too slow")
check("asks: three longest-waiting, lettered",
      all(f"`{ch}` Old Song {i}" in bring["description"] for ch, i in zip("ABC", (1, 2, 3))), bring["description"])
check("blocked / slow / approved never offered",
      not any(w in bring["description"] for w in ("Blocked One", "Already Slow", "Already Approved")))
check("example commands use its letters",
      "`/profiling ok A C`" in bring["description"] and "`/profiling slow B`" in bring["description"])
check("too slow: skipped favourites continue the letters, with when",
      "`D` Fav Skipped · Fay" in slow["description"] and "`E` Core Skipped" in slow["description"]
      and slow["description"].count("out for at least") == 2, slow["description"])
rows = slow["description"].split("\n")
waits = {rows[i].split(" ", 1)[1].split(" ·")[0]: rows[i + 1].strip() for i in range(len(rows) - 1)
         if rows[i].startswith("`D`") or rows[i].startswith("`E`")}
check("a skipped throwback rests two weeks, a core song three days",
      waits == {"Fav Skipped": "out for at least 13 days", "Core Skipped": "out for at least 3 days"}, waits)
check("asked = the three offered", post["asked"] == old[:3])
check("letters stored", post_call.lookup(["A", "E"], AT)[0][1]["track_id"] == core_skip)
everything = json.dumps(post["embeds"])
check("nothing listed twice between the cards", everything.count("Already Approved") == 1)

before = db.get_sampler_state(post_call.KEY)
daily_post.build(RESULT)
check("a preview stores nothing", db.get_sampler_state(post_call.KEY) == before)
away = daily_post.build(dict(RESULT, inactive=True))
check("away: no thread, no asks", away["thread"] is None and not away["replies"] and not away["asked"])
try:
    daily_post.build(dict(RESULT, applied_at=AT - 1))
    check("an unrecorded playlist is refused", False)
except RuntimeError:
    check("an unrecorded playlist is refused", True)
real = daily_post.too_slow
daily_post.too_slow = lambda *a: 1 / 0
partial = quiet(daily_post.build, RESULT)
daily_post.too_slow = real
check("a broken section is left out, the rest stays",
      card(partial, "Too slow") is None and card(partial, "Bring these") is not None and partial["embeds"])

# ── 4. asks ──────────────────────────────────────────────────────────────────
print("4. asks")
post_call.delivered(post["asked"], AT)
second = daily_post.build(RESULT)
check("unasked songs come first, then the oldest asks", second["asked"] == [old[3], old[4], old[0]], second["asked"])
for day in range(1, 31):
    nth = daily_post.build(RESULT)
    post_call.delivered(nth["asked"], AT + day * DAY)
times = [post_call.load()["asked"][t][0] for t in old]
check("a month without a reply: still asking, taking turns through the queue",
      len(nth["asked"]) == 3 and max(times) - min(times) <= 1, times)

# ── 5. replies ───────────────────────────────────────────────────────────────
print("5. /profiling replies")


def say(text, now=AT + HOUR):
    return profiling.run(text.split(), now_ms=now, origin="discord")


daily_post.build(RESULT, record=True)
letters = post_call.load()["letters"]
by_name = {v["name"]: k for k, v in letters.items()}
current = daily_post.build(RESULT, record=True)
first = [ln.split("`")[1] for ln in card(current, "Bring these")["description"].split("\n") if ln.startswith("`") and "/" not in ln]
songs, _ = post_call.lookup(first, AT)
post_call.delivered(current["asked"], AT)
rc, out = say(f"ok {first[0]} {first[2].lower()}")
marks = {r["track_id"]: r["label"] for r in song_label.rows()}
check("ok marks exactly those", rc == 0 and marks.get(songs[0]["track_id"]) == "ok"
      and marks.get(songs[2]["track_id"]) == "ok" and songs[1]["track_id"] not in marks, out)
check("approved songs are not offered again",
      not {songs[0]["track_id"], songs[2]["track_id"]} & set(daily_post.build(RESULT)["asked"]))
n = len(song_label.rows())
rc, out = say(f"ok {first[1]} Z")
check("one unknown letter → nothing changes", rc == 2 and "Z" in out and len(song_label.rows()) == n, out)
rc, out = say(f"ok {first[1]}", now=AT + 31 * DAY)
check("an old letter no longer resolves", rc == 2 and len(song_label.rows()) == n, out)
check("ok without letters explains", say("ok")[0] == 2 and say("ok 3")[0] == 2)
rc, out = say(f"slow {first[1]},{first[0]}")
marks = {r["track_id"]: r["label"] for r in song_label.rows()}
check("slow by letter", rc == 0 and marks[songs[1]["track_id"]] == marks[songs[0]["track_id"]] == "slow", out)
rc, out = say("slow undo")
marks = {r["track_id"]: r["label"] for r in song_label.rows()}
check("undo reverses them together",
      rc == 0 and marks.get(songs[0]["track_id"]) == "ok" and songs[1]["track_id"] not in marks
      and songs[0]["name"] in out and songs[1]["name"] in out, out)
check("letters are not mistaken for the older forms",
      post_call.parse_letters(["3"]) is None and post_call.parse_letters(["undo"]) is None
      and post_call.parse_letters([]) is None and post_call.parse_letters(["off"]) is None
      and post_call.parse_letters(["a", "C,ad", "a"]) == ["A", "C", "AD"])
state = {"next": 25}
check("after Z come AA, AB", post_call.assign(state, [{"track_id": "x"}, {"track_id": "y"}], AT) == ["Z", "AA"])
state = {"next": len(post_call.LETTERS) - 1}
check("then round to A", post_call.assign(state, [{"track_id": "x"}, {"track_id": "y"}], AT) == ["ZZ", "A"]
      and state["next"] == 1)

state = {}
old_post = post_call.assign(state, [{"track_id": f"s{i}"} for i in range(8)], AT)
later = [x for day in range(1, 41) for x in
         post_call.assign(state, [{"track_id": f"d{day}-{i}"} for i in range(8)], AT + day * DAY)]
check("40 days of new songs never reuse an old post's letter", not set(old_post) & set(later) and None not in later)
check("a song asked again keeps its letter",
      post_call.assign(state, [{"track_id": "d40-3"}], AT + 41 * DAY) == [later[-5]])
post_call.save(state)
check("a letter resolves for 30 days", post_call.lookup(old_post[:1], AT + 29 * DAY)[1] == []
      and post_call.lookup(old_post[:1], AT + 31 * DAY)[1] == old_post[:1])
post_call.save({"next": 0, "letters": {}})
daily_post.build(RESULT, record=True)
kinds = {k: v["kind"] for k, v in post_call.load()["letters"].items()}
bring_l = sorted(k for k, v in kinds.items() if v == "bring")
slow_l = sorted(k for k, v in kinds.items() if v == "slow")
n = len(song_label.rows())
rc, out = say(f"ok {slow_l[0]}")
check("ok on a 'too slow' letter is refused", rc == 2 and "nothing to approve" in out and len(song_label.rows()) == n, out)
rc, out = say(f"slow {bring_l[0]}")
rc, out = say(f"slow {slow_l[0]}")
rc, again = say(f"slow {bring_l[0]}")
check("slow twice writes nothing and offers no undo",
      rc == 0 and again.startswith("🐢 Already marked slow") and "undo" not in again, again)
say("slow undo")
say("slow undo")

# ── 5b. what the reviewers caught: the report must be true ───────────────────
print("5b. honest reporting")
keep = [dict(r) for r in SIGNALS]
signal(core_done, PREV + 6 * HOUR + 4 * 200_000 + 1000, "skip")     # finished, then replayed and skipped
signal(fav_skip, PREV + 8 * HOUR, "completed")                       # skipped, then heard out
signal(unreached, PREV + 8 * HOUR, "skip", context_uri="spotify:album:x")
for row in SIGNALS:
    row.setdefault("context_uri", skip_signals.PLAYLIST_URI)
db.replace_skip_signals(SIGNALS)
y = daily_post.yesterday(db.get_playlist_versions(0)[-1])
done = {x["track_id"] for x in y["songs"] if x["done"]}
check("finished once is finished, whatever order", {core_done, fav_skip} <= done, done)
check("a play from an album says nothing about the playlist",
      y["reached"] == 8 and unreached not in {x["track_id"] for x in y["songs"]}, y["reached"])
for row in SIGNALS:
    row["context_uri"] = "spotify:album:x"
    row.pop("version_id", None)
db.replace_skip_signals([r for r in SIGNALS if r["source"] == "sampler"])
with db.get_conn() as conn:
    conn.execute("UPDATE play_events SET context_uri='spotify:album:x'")
check("playlist never played → no report card", daily_post.yesterday(db.get_playlist_versions(0)[-1]) is None)
with db.get_conn() as conn:
    conn.execute("UPDATE play_events SET context_uri=NULL")
SIGNALS[:] = [dict(r) for r in keep]
db.replace_skip_signals(SIGNALS)

signal(unreached, PREV + 8 * HOUR, "stopped", context_uri=skip_signals.PLAYLIST_URI)
db.replace_skip_signals(SIGNALS)
y = daily_post.yesterday(db.get_playlist_versions(0)[-1])
check("stopping partway counts towards how far, without a verdict",
      y["reached"] == 9 and unreached not in {x["track_id"] for x in y["songs"]}, y["reached"])
SIGNALS[:] = [dict(r) for r in keep]
db.replace_skip_signals(SIGNALS)

db.upsert_play_events([{"track_id": wild_skip, "played_at": PREV + 8 * HOUR, "duration_ms": 180000,
                        "ms_played": 180000, "context_uri": skip_signals.PLAYLIST_URI}])
y = daily_post.yesterday(db.get_playlist_versions(0)[-1])
check("a full play the Pi missed counts as finished", next(x for x in y["songs"] if x["track_id"] == wild_skip)["done"])
with db.get_conn() as conn:
    conn.execute("DELETE FROM play_events WHERE track_id=? AND played_at=?", (wild_skip, PREV + 8 * HOUR))
y = daily_post.yesterday(db.get_playlist_versions(0)[-1])
since = {fav_skip: {"last_full_ms": PREV + 12 * HOUR}}
check("a favourite played to the end since isn't offered for a ban",
      fav_skip not in [x["track_id"] for x in daily_post.too_slow(y, since, AT)]
      and fav_skip in [x["track_id"] for x in daily_post.too_slow(y, {}, AT)])
late = dict(y, songs=[dict(x, served=x["served"] + 64_000) for x in y["songs"]])   # a refresh ends past 03:00
when = {x["track_id"]: x["when"] for x in daily_post.too_slow(late, {}, AT)}
check("a minute past 03:00 doesn't add a day to the rest", when[fav_skip] == "out for at least 13 days", when[fav_skip])
card9 = daily_post.report_card(y, set(), None, 9)["description"]
check("the pointer counts every skipped favourite", "+ 9 favourites skipped: see next message" in card9, card9)

week = daily_post.week_line(AT)
check("the week line judges like the card (a 'probably' skip counts)",
      week == "**This week:** finished 2 of 4 new songs (50%)", week)
y = daily_post.yesterday(db.get_playlist_versions(0)[-1])
guess = dict(next(x for x in y["songs"] if x["track_id"] == core_skip), sure=False)
listed = daily_post.too_slow(dict(y, songs=[guess]), {}, AT)
text = daily_post.slow_card(listed, ["A"], "Yesterday")["description"]
check("a guessed skip says so and promises no duration",
      "Core Skipped · Cee *(probably)*" in text and "out for" not in text, text)
db.add_to_blocklist(core_skip, "test")
check("a banned song is not offered", daily_post.too_slow(dict(y, songs=[guess]), {}, AT) == [])
with db.get_conn() as conn:
    conn.execute("DELETE FROM blocklist WHERE track_id=?", (core_skip,))
text = daily_post.slow_card(listed, ["A"], "Yesterday", more=3)["description"]
check("a capped list says how many more", "*+ 3 more not listed*" in text, text)
signal(core_skip, PREV - DAY, "skip")                                  # a second skip within the window
db.replace_skip_signals(SIGNALS)
text = daily_post.too_slow(y, {}, AT)
when = next(x["when"] for x in text if x["track_id"] == core_skip)
check("demotion states its limit", when == "2nd skip · out until you finish it, 30 days at most", when)
SIGNALS[:] = [dict(r) for r in keep]
db.replace_skip_signals(SIGNALS)

# ── 6. sending ───────────────────────────────────────────────────────────────
print("6. sending")


class Discord:
    """urlopen: `plan` maps a call number to what to raise."""

    def __init__(self, plan=None):
        self.calls, self.plan = [], plan or {}

    def __call__(self, req, timeout=None):
        self.calls.append((req.full_url.replace(daily_post.API, ""), json.loads(req.data)))
        planned = self.plan.get(len(self.calls))
        if planned:
            raise planned
        class Reply(io.BytesIO):
            pass
        return Reply(json.dumps({"id": str(100 + len(self.calls))}).encode())


def refused(code, body=None):
    return urllib.error.HTTPError("u", code, "no", {}, io.BytesIO(json.dumps(body or {}).encode()))


daily_post._token = lambda: "fake"
daily_post.time.sleep = lambda s: None
base = daily_post.load_config()
daily_post.load_config = lambda: dict(base, channel_id="1")


def deliver(plan=None, budget=40):
    post_call.save({})
    d = Discord(plan)
    urllib.request.urlopen = d
    out = quiet(daily_post.deliver, RESULT, [], budget)
    urllib.request.urlopen = _no_net
    return d, out


d, out = deliver()
paths = [p for p, _ in d.calls]
check("message, thread, two replies",
      paths == ["/channels/1/messages", "/channels/1/messages/101/threads",
                "/channels/102/messages", "/channels/102/messages"] and out == "posted the card; 2 of 2 thread messages confirmed", paths)
check("no pings; nonce on every message",
      all(b["allowed_mentions"] == {"parse": []} and b["enforce_nonce"] for p, b in d.calls if p.endswith("messages")))
check("what was asked is recorded", len(post_call.load()["asked"]) == 3)
check("Discord's size limits", all(sum(len(e["title"]) + len(e["description"]) for e in b.get("embeds", [])) <= 6000
                                   and len(b.get("content") or "") <= 2000 for _, b in d.calls))
d, out = deliver({1: refused(403)})
check("refused → plain banner", out is None and len(d.calls) == 1 and "asked" not in post_call.load())
d, out = deliver({i: urllib.error.URLError(socket.gaierror("x")) for i in (1, 2, 3)})
check("never reached Discord → plain banner", out is None and len(d.calls) == 3)
d, out = deliver({1: TimeoutError()})
check("a timeout is retried with the same nonce",
      out and d.calls[0][1]["nonce"] == d.calls[1][1]["nonce"] and len(d.calls) == 5)
d, out = deliver({i: TimeoutError() for i in (1, 2, 3)})
check("unanswered → plain banner rather than silence", out is None and len(d.calls) == 3)
d, out = deliver({2: refused(400, {"code": 160004})})
check("thread already there → reply into it", d.calls[2][0] == "/channels/101/messages")
d, out = deliver({2: refused(403)})
check("no thread → replies in the channel", [p for p, _ in d.calls[2:]] == ["/channels/1/messages"] * 2)
d, out = deliver({4: refused(403), 5: refused(403)})
check("the ask that never arrived is not counted", out and "asked" not in post_call.load())
d, out = deliver({i: urllib.error.URLError(socket.gaierror("x")) for i in range(2, 20)})
check("lost thread messages are not claimed", out == "posted the card; 0 of 2 thread messages confirmed", out)
d, out = deliver(budget=10)
check("no time left → no call", out is None and not d.calls)
daily_post.load_config = lambda: dict(base, cards=False)
d, out = deliver()
check("cards: false → plain banner", out is None and not d.calls)
daily_post.load_config = lambda: dict(base, channel_id="1")

# ── 7. wrapper ───────────────────────────────────────────────────────────────
print("7. wrapper")
spec = importlib.util.spec_from_file_location("wrap", SKILL.parents[2] / "scripts" / "spotify_refresh_wrapper.py")
wrap = importlib.util.module_from_spec(spec)
spec.loader.exec_module(wrap)
wrap.SKILL_SRC, wrap.DB_PATH = str(SRC), db.DB_PATH
wrap._update_auth_token = lambda t: None
auth = types.ModuleType("hermes_cli.auth")
auth.resolve_spotify_runtime_credentials = lambda force_refresh=False: {"access_token": "t"}
sys.modules["hermes_cli"], sys.modules["hermes_cli.auth"] = types.ModuleType("hermes_cli"), auth
OK_RUN = {"status": "ok", "tracks": 39, "target": 40,
          "llm_note": "DeepSeek picks 3, new releases 2 today; favourites filled 4 of 16 new-song slots",
          "playability": {"enabled": True, "checked": 40, "replaced": [("Old Grey", "New One")], "left": ["Still Grey"]}}
refresher.refresh_playlist = lambda: OK_RUN


def run_wrapper(fake):
    real = daily_post.deliver
    daily_post.deliver = fake
    out = io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
        rc = wrap.main()
    daily_post.deliver = real
    return rc, out.getvalue()


seen = {}


def posted(result, notes, budget):
    print("chatter that must not reach stdout")
    seen.update(notes=notes, budget=budget)
    return "posted"


rc, out = run_wrapper(posted)
check("card out → [SILENT]", rc == 0 and out == "[SILENT]\nposted\n", repr(out))
check("warnings and a time budget are passed on",
      any("39/40" in x for x in seen["notes"]) and 0 < seen["budget"] <= wrap.CARD_BUDGET_S, seen)
check("no DeepSeek counts or greyed-out list", not any("DeepSeek" in x or "Grey" in x for x in seen["notes"]), seen)
unchecked = wrap._banner(dict(OK_RUN, playability={"enabled": True, "checked": 0, "error": "timeout"}))[1]
check("a greyed-out check that could not run is still said",
      "ℹ️ Couldn't check for greyed-out songs (timeout)." in unchecked, unchecked)
for label, fake in (("card not sent", lambda *a: None), ("card code raises", lambda *a: 1 / 0)):
    rc, out = run_wrapper(fake)
    check(f"{label} → the plain banner",
          rc == 0 and out.startswith("## 🎵 DJ Hermes - Hot Hits Updated!") and "39/40" in out
          and "[SILENT]" not in out, repr(out))

def hangs(*a):
    time.sleep(30)


wrap.CARD_BUDGET_S = 1
real_sleep, daily_post.time.sleep = daily_post.time.sleep, REAL_SLEEP
began = time.monotonic()
rc, out = run_wrapper(hangs)
daily_post.time.sleep = real_sleep
check("a hung send cannot hold the banner back",
      rc == 0 and out.startswith("## 🎵 DJ Hermes") and time.monotonic() - began < 10,
      f"{time.monotonic() - began:.1f}s")

# ── 8. odds and ends ─────────────────────────────────────────────────────────
print("8. names, post_meta, config")
names = {}
playability._collect_names({"item": {"id": "new", "linked_from": {"id": "old"},
                                     "artists": [{"name": "A"}, {"name": "B"}, {"name": "C"}]}}, names)
playability._collect_names({"item": None}, names)
playability._collect_names(None, names)
check("read-back names, under both IDs", names == {"new": ["A", "B"], "old": ["A", "B"]}, names)
tracks = [{"uri": "spotify:track:new", "artist_names": [], "source": "core"},
          {"uri": "spotify:track:old", "artist_names": ["Kept"], "source": "llm", "_more_from": True,
           "origin": "scout", "release_date": "2026-12-01"}]
check("fills only the missing names",
      refresher._fill_artists(tracks, names) and tracks[0]["artist_names"] == ["A", "B"]
      and tracks[1]["artist_names"] == ["Kept"] and not refresher._fill_artists(tracks, None))
check("post_meta for new songs only",
      refresher._post_meta(tracks) == {"old": {"mf": 1, "sc": 1, "rd": "2026-12-01"}})
spec = importlib.util.spec_from_file_location("dp2", SRC / "daily_post.py")
fresh = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fresh)
check("shipped config", fresh.load_config() == fresh.DEFAULTS, fresh.load_config())
fresh._CFG_PATH = os.path.join(tmpdir, "c.yaml")
with open(fresh._CFG_PATH, "w") as f:
    f.write("post:\n  cards: 'off'\n  ask_songs: 99\n")
cfg = fresh.load_config()
check("bad values fall back", cfg["cards"] is False and cfg["ask_songs"] == 5, cfg)
with open(fresh._CFG_PATH, "w") as f:
    f.write("post: [1, 2\n")
check("unreadable config → defaults", quiet(fresh.load_config) == fresh.DEFAULTS)

print(f"\n{checks - len(fails)}/{checks} passed")
if fails:
    print("FAILED: " + ", ".join(fails))
sys.exit(1 if fails else 0)
