"""
daily_post.py — the 03:00 Discord post (v2.31, user 2026-12-30: the bare link
and throwback count told them nothing).

  channel  today's new songs grouped by why they are there, the throwbacks back
           after a break, and any warnings
  thread   "Yesterday": what was finished / skipped, this week's new-song share
           "Your call": buried favourites to approve, skipped favourites to mark
           slow — answered with /profiling ok|slow <letters> (post_call.py)

Built from spotify.db only: no Spotify or DeepSeek calls. The refresh wrapper
calls deliver(); whatever goes wrong here costs only the card, and the wrapper
then prints the plain banner.

From src/:  python3 daily_post.py                   print the post (writes nothing)
            python3 daily_post.py --send <channel>  send it as a sample (don't reply: letters not recorded)
"""
import hashlib
import json
import math
import os
import re
import socket
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

import db
import post_call
import song_label

SGT = timezone(timedelta(hours=8))
DAY_MS = 86400 * 1000
COLOR = 0x1DB954
SEP = "\n\u2800\n"                  # a blank line between card sections that shows on iOS
INDENT = "\u2003\u2003"             # em spaces: Discord strips ordinary leading spaces
NEW_SOURCES = ("encore", "llm", "wildcard", "discovery")
SKIPPED = ("skip", "skim", "leave", "inferred")       # skip_signals._outcome sections
SLOW_MAX = 5                        # skipped favourites listed in "too slow?" (3 days of letters fit A–Z)
BACK_SHOWN = 3
BACK_IDLE_DAYS = 7                  # a throwback heard more recently isn't "back after a break"
DESC_MAX = 2900                     # two cards stay under Discord's 6000 per message
CONTENT_MAX = 2000

_CFG_PATH = os.path.join(os.path.dirname(__file__), "..", "config.yaml")
DEFAULTS = {"cards": True, "channel_id": "1499972245437550602", "ask_songs": 3, "ask_stop_after": 7}

API = "https://discord.com/api/v10"
USER_AGENT = "DiscordBot (https://github.com/NousResearch/hermes-agent, 1.0)"


def _warn(msg: str):
    # stderr, not stdout: the wrapper's stdout is what the scheduler delivers
    print(f"⚠️  daily post: {msg}", file=sys.stderr)


def load_config() -> dict:
    live = {}
    try:
        if os.path.exists(_CFG_PATH):
            import yaml
            with open(_CFG_PATH) as f:
                live = (yaml.safe_load(f) or {}).get("post") or {}
    except Exception as e:
        _warn(f"config unreadable ({type(e).__name__}); using defaults")
    cfg = dict(DEFAULTS)
    if isinstance(live, dict):
        cfg.update({k: v for k, v in live.items() if v is not None})
    cfg["cards"] = str(cfg["cards"]).strip().lower() not in ("false", "no", "off", "0")
    cfg["channel_id"] = str(cfg["channel_id"]).strip()
    for k in ("ask_songs", "ask_stop_after"):
        try:
            v = int(cfg[k])
            cfg[k] = v if v > 0 or (v == 0 and k == "ask_songs") else DEFAULTS[k]
        except (TypeError, ValueError):
            cfg[k] = DEFAULTS[k]
    cfg["ask_songs"] = min(cfg["ask_songs"], 5)
    return cfg


# ── text ─────────────────────────────────────────────────────────────────────

def _esc(text, limit: int) -> str:
    """One line of a song / artist name, safe inside Discord markdown."""
    s = " ".join(str(text or "").split())
    if len(s) > limit:
        s = s[:limit - 1].rstrip() + "…"
    return re.sub(r"([\\*_~`|<>\[\]])", r"\\\1", s)


def _song(name, artists) -> str:
    return f"{_esc(name, 34)} · {_esc(artists, 24)}" if artists else _esc(name, 40)


def _plural(n: int, word: str) -> str:
    return f"{n} {word}{'' if n == 1 else 's'}"


def _ago(ms: int, now: int) -> str:
    days = max(0, int((now - ms) // DAY_MS))
    if days < 14:
        return f"{days} days ago"
    return f"{days // 7} wk ago" if days < 60 else f"{days // 30} mo ago"


def _date(ms: int, now: int) -> str:
    return datetime.fromtimestamp(ms / 1000, SGT).strftime("%-d %b" if now - ms < 330 * DAY_MS else "%b %Y")


def _released(value: str) -> str:
    try:
        return datetime.strptime(value, "%Y-%m-%d").strftime("%-d %b")
    except (TypeError, ValueError):
        return str(value or "")[:4]


def _card(title: str, sections: list[str], url: str | None = None) -> dict:
    text = SEP.join(s for s in sections if s)
    if len(text) > DESC_MAX:
        text = text[:DESC_MAX].rsplit("\n", 1)[0] + "\n…"
    card = {"title": title, "description": text, "color": COLOR}
    if url:
        card["url"] = url
    return card


# ── what's stored ────────────────────────────────────────────────────────────

def _artist_lookup() -> dict:
    """{artist_id: name} from everything stored (artist_name, the sampler's
    segments, artist_cache) — track_cache keeps only IDs."""
    import llm_discovery
    return llm_discovery._artist_names()


def _add_artists(song: dict, known: dict) -> dict:
    if not song.get("artist_names"):
        song["artist_names"] = [known[a] for a in song.get("artist_ids") or [] if a in known]
    return song

def _run_detail() -> dict:
    for run in db.get_last_runs("refresh", 5):
        if run["status"] == "ok":
            return json.loads(run["detail"] or "{}")
    return {}


def _facts(result: dict | None) -> dict:
    """What the refresh knows beyond the stored playlist: from its result, else
    (a preview) from the last run_log row."""
    if result is not None:
        return {k: result.get(k) for k in ("applied_at", "post_meta", "reserved", "inactive")}
    d = _run_detail()
    return {"applied_at": None, "post_meta": d.get("post_meta"), "inactive": d.get("inactive"),
            "reserved": (d.get("llm") or {}).get("reserved")}


def _names(version: dict) -> tuple[dict, dict]:
    """({track_id: title}, {track_id: "Artist, Artist"}) for one playlist version."""
    import skip_signals
    cached = db.get_cached_tracks(version["tracks"])
    titles = {tid: (cached.get(tid) or {}).get("name") or tid for tid in version["tracks"]}
    titles.update({tid: n for tid, n in zip(version["tracks"], version.get("names") or []) if n})
    artists = skip_signals._artists_by_track(version, version["applied_at"] - 7 * DAY_MS)
    missing = [t for t in version["tracks"] if not artists.get(t) and t in cached]
    if missing:
        known = _artist_lookup()
        for t in missing:
            got = [known[a] for a in cached[t]["artist_ids"] if a in known]
            if got:
                artists[t] = ", ".join(got[:2])
    return titles, artists


# ── main post ────────────────────────────────────────────────────────────────

_GROUPS = (("again", "🔁 Again (you finished these)"),
           ("more", "➕ More from artists you finished"),
           ("released", "📅 Just released"),
           ("never", "✨ Never heard (DeepSeek)"),
           ("fan", "🎲 Fan playlists (not DeepSeek)"),
           ("graph", "🧭 From your top artists"))


def _group(source: str, meta: dict) -> str | None:
    if source == "encore":
        return "again"
    if source == "llm":
        return "more" if meta.get("mf") else "never"
    if source == "wildcard":
        return "fan" if meta.get("sc") else "released"
    return "graph" if source == "discovery" else None


def new_today(version: dict, titles: dict, artists: dict, meta: dict) -> tuple[list[str], dict]:
    """(card sections, {group: count}) — every new song with its position."""
    found: dict[str, list[str]] = {}
    for pos, (tid, source) in enumerate(zip(version["tracks"], version["sources"]), 1):
        m = meta.get(tid) or {}
        group = _group(source, m)
        if not group:
            continue
        line = f"`{pos:>2}` {_song(titles[tid], artists.get(tid))}"
        if group == "released" and m.get("rd"):
            line += f" · {_released(m['rd'])}"
        elif group == "never" and m.get("rd"):
            line += f" · {str(m['rd'])[:4]}"
        found.setdefault(group, []).append(line)
    sections = [f"**{head}**\n" + "\n".join(found[g]) for g, head in _GROUPS if g in found]
    return sections, {g: len(v) for g, v in found.items()}


def headline(counts: dict) -> str:
    """Only first listens are counted as new; repeats are listed, not counted."""
    new = sum(n for g, n in counts.items() if g != "again")
    if new:
        released = counts.get("released", 0)
        return (f"✨ {_plural(new, 'new song')} today"
                + (f" · {released} just released" if released else ""))
    if counts.get("again"):
        return f"🔁 No new songs today · {_plural(counts['again'], 'repeat')}"
    return "🎧 Playlist updated · no new songs today"


def back_after_break(version: dict, titles: dict, lib: dict, reserved: set, now: int) -> list[str]:
    rows = []
    for pos, (tid, source) in enumerate(zip(version["tracks"], version["sources"]), 1):
        if source != "throwback":
            continue
        last = (lib.get(tid) or {}).get("last_play_ms")
        if tid in reserved:
            tail = " · you approved it"
        elif last and now - last < BACK_IDLE_DAYS * DAY_MS:
            continue
        else:
            tail = f" · last played {_ago(last, now)}" if last else ""
        rows.append(f"#{pos} {_esc(titles[tid], 30)}{tail}")
    if not rows:
        return []
    more = len(rows) - BACK_SHOWN
    return ["\n".join(rows[:BACK_SHOWN] + ([f"*+ {more} more further down*"] if more > 0 else []))]


# ── yesterday ────────────────────────────────────────────────────────────────

def _full_play(e: dict) -> bool:
    ms, dur = e.get("ms_played"), e.get("duration_ms")
    return ms is not None and bool(dur) and ms / dur >= 0.9


def _judge(lo: int, hi: int) -> tuple[dict, int]:
    """({track_id: verdict}, furthest position) for the playlists live between lo
    and hi. Finished once = finished, whatever else happened to it; a song played
    from an album or another playlist says nothing about this one; the furthest
    position counts only listening that names this playlist (or a fallback
    inference, which is made from it)."""
    import rotation, skip_signals
    judge = skip_signals.load_config()["judge"]
    mine = (None, skip_signals.PLAYLIST_URI)            # None: the player didn't say
    songs: dict[str, dict] = {}
    reached = 0
    for v in db.get_playlist_versions(lo):
        if v["applied_at"] >= hi or v.get("origin") == "bootstrap":
            continue
        outcomes = skip_signals.day_outcomes(dict(v, applied_at=max(v["applied_at"], lo)), hi)
        for pos, (tid, source) in enumerate(zip(v["tracks"], v["sources"]), 1):
            o = outcomes["positions"][pos]
            rows = [r for r in o["sampler"] if r.get("context_uri") in mine]
            played = [e for e in o["recorded"] if e.get("context_uri") in mine]
            claimed = {r.get("played_at") for r in o["sampler"] + o["unknown"]}
            o = dict(o, sampler=rows, recorded=played,
                     predicted_sampler=any(skip_signals._is_cooldown_evidence(r, judge) for r in rows))
            if any(rotation._sampler_full(r) for r in rows) or any(          # or a play the Pi missed
                    _full_play(e) for e in played if e["played_at"] not in claimed):
                section = "done"
            else:
                section = skip_signals._outcome(o)[0]
            done = section == "done"
            if section != "none" and (section == "inferred" or any(
                    r.get("context_uri") == skip_signals.PLAYLIST_URI for r in rows + played)):
                reached = max(reached, pos)                 # stopping partway still got there
            if section == "none" or (not done and section not in SKIPPED):
                continue
            if not done and (songs.get(tid) or {}).get("done"):
                continue                                # finished on another go
            songs[tid] = {"track_id": tid, "pos": pos, "source": source, "done": done,
                          "sure": section != "inferred", "served": v["applied_at"], "version": v}
    return songs, reached


def yesterday(current: dict) -> dict | None:
    """What was finished / skipped in the listening day (04:00→04:00) before this
    playlist. None = the playlist wasn't listened to."""
    import llm_report
    applied = current["applied_at"]
    start = llm_report.day_start(applied)
    songs, reached = _judge(start, applied)
    if not reached:
        return None
    looked: dict[int, tuple] = {}
    for tid, s in songs.items():
        v = s.pop("version")
        if v["version_id"] not in looked:
            looked[v["version_id"]] = _names(v)
        titles, artists = looked[v["version_id"]]
        s["name"], s["artists"] = titles[tid], artists.get(tid)
    same_day = datetime.fromtimestamp(start / 1000, SGT).date() == datetime.fromtimestamp(applied / 1000, SGT).date()
    return {"label": "Earlier today" if same_day else "Yesterday", "reached": reached,
            "songs": sorted(songs.values(), key=lambda s: s["pos"])}


def week_line(applied: int) -> str | None:
    """First listens finished, the last 7 listening days against the 7 before,
    judged exactly as the report card above it."""
    import llm_report
    today = llm_report.day_start(applied)
    totals = [[0, 0], [0, 0]]                           # [finished, judged]: this week, the one before
    for back in range(14):
        lo = today - back * DAY_MS
        for s in _judge(lo, min(lo + DAY_MS, applied))[0].values():
            if s["source"] in NEW_SOURCES and s["source"] != "encore":
                totals[back // 7][0] += s["done"]
                totals[back // 7][1] += 1
    (f, n), (pf, pn) = totals
    if not n:
        return None
    before = f", last week {round(100 * pf / pn)}%" if pn >= 5 else ""
    return f"**This week:** finished {f} of {n} new songs ({round(100 * f / n)}%{before})"


def report_card(y: dict, loved: set, week: str | None, favourites: int) -> dict:
    songs = y["songs"]
    done = [s for s in songs if s["done"]]
    sections = [f"{len(done)} finished · {len(songs) - len(done)} skipped"]
    new_done = [s for s in done if s["source"] in NEW_SOURCES]
    new_skipped = [s for s in songs if not s["done"] and s["source"] in NEW_SOURCES]

    def line(s):
        return (("🔁 " if s["source"] == "encore" else "") + _song(s["name"], s["artists"])
                + (" 🎓" if s["done"] and s["track_id"] in loved else "")
                + ("" if s["sure"] else " *(probably)*"))

    if new_done:
        sections.append("**✅ New songs you finished**\n" + "\n".join(map(line, new_done)))
    pointer = f"*{'+ ' if new_skipped else ''}{_plural(favourites, 'favourite')} skipped: see next message*"
    if new_skipped:
        sections.append("**⏭️ New songs you skipped**\n"
                        + "\n".join([line(s) for s in new_skipped] + ([pointer] if favourites else [])))
    elif favourites:
        sections.append(pointer)
    key = (["🔁 = a repeat"] if any(s["source"] == "encore" for s in new_done + new_skipped) else []) \
        + (["🎓 = now a favourite"] if any(s["track_id"] in loved for s in new_done) else [])
    if key:
        sections.append(f"*{' · '.join(key)}*")
    sections.append(week)
    title = f"{y['label']} · you got to #{y['reached']}"
    return _card(title, sections)


# ── your call ────────────────────────────────────────────────────────────────

def bring_back(version: dict, lib: dict, now: int) -> list[dict]:
    """Buried favourites an OK would actually bring back, longest wait first —
    empty when the reserved slot is off."""
    import composer, playability, rotation
    cfg = rotation.load_config()
    if not rotation.enabled(cfg) or int(cfg["reserved_slots"]) <= 0 or composer._BASE["throwback"] <= 0:
        return []
    on_now = set(version["tracks"])
    blocked = set(db.get_blocklist()) | rotation.retired_ids() | playability.blocked_ids()
    marks = song_label.load()
    queue = [tid for tid, _ in rotation.due_queue(lib, on_now, now, cfg)]
    cached = db.get_cached_tracks(queue)
    described = song_label.describe(queue)
    seen = {song_label.track_sig(c) for c in db.get_cached_tracks(list(on_now)).values()} - {None}
    known = _artist_lookup()
    out = []
    for tid in queue:
        c, d = cached.get(tid), described.get(tid)
        if not c or not d or tid in blocked:
            continue
        track = dict(d, duration_ms=c.get("duration_ms"), album_name=c.get("album_name") or "")
        sig = song_label.track_sig(track)
        if (sig is not None and sig in seen) or marks.label(track) \
                or not composer._passes_output_filters(track, blocked):
            continue
        seen.add(sig)
        out.append(dict(_add_artists(track, known), days=len(lib[tid]["full_days"]), last=lib[tid]["last_play_ms"]))
    return out


def too_slow(y: dict | None, lib: dict, now: int) -> list[dict]:
    """Favourites skipped yesterday that could come round again, with how long
    the skip keeps each out (nothing is claimed for a guessed skip). One played to
    the end since, from anywhere, isn't listed: it clearly isn't too slow, and the
    finish shortens its rest."""
    if not y:
        return []
    import rotation, skip_signals
    skipped = [s for s in y["songs"] if not s["done"] and s["source"] not in NEW_SOURCES]
    if not skipped:
        return []
    described = song_label.describe([s["track_id"] for s in skipped])
    marks = song_label.load()
    state = skip_signals.cooldown_state(now) if skip_signals.enabled() else {"cooldown": {}, "demoted": {}}
    retired, blocked = rotation.retired_ids(), set(db.get_blocklist())
    rot, cool = rotation.load_config(), skip_signals.load_config()["cooldown"]
    demote = int(cool["demote_skips"])
    known = _artist_lookup()
    out = []
    for s in skipped:
        tid = s["track_id"]
        d = described.get(tid) or {"track_id": tid, "name": s["name"], "artist_ids": [], "artist_names": []}
        if not d.get("artist_names") and s["artists"]:
            d["artist_names"] = s["artists"].split(", ")
        d = _add_artists(d, known)
        if (tid in blocked or marks.label(d) == song_label.SLOW
                or ((lib.get(tid) or {}).get("last_full_ms") or 0) > s["served"]):
            continue
        days = 0
        if tid in state["cooldown"]:
            days = math.ceil((state["cooldown"][tid] - now) / DAY_MS)
        if s["source"] == "throwback" and rotation.enabled(rot):      # a skipped throwback also rests
            days = max(days, math.ceil((s["served"] + float(rot["rest_days"]) * DAY_MS - now) / DAY_MS))
        if tid in retired:
            when = "retired until you finish it"
        elif not s["sure"]:
            when = ""
        elif tid in state["demoted"]:
            when = (f"{'2nd skip' if demote == 2 else f'{demote} skips'} · out until you finish it, "
                    f"{cool['demote_max_days']} days at most")
        else:
            when = f"out for at least {_plural(days, 'day')}" if days > 0 else ""
        out.append(dict(d, when=when, sure=s["sure"]))
    return out


def bring_card(songs: list[dict], letters: list[str], now: int) -> dict:
    import rotation
    cfg = rotation.load_config()
    wait = int(cfg["reserved_after_days"])
    lines = [f"*Finished on {cfg['reserved_fav_days']}+ days each, not heard in "
             f"{'a month' if wait == 30 else f'{wait} days'}*"]
    for letter, s in zip(letters, songs):
        sub = f"{s['days']} days finished" + (f" · last heard {_date(s['last'], now)}" if s["last"] else "")
        lines.append(f"`{letter}` {_song(s['name'], ', '.join(s['artist_names'][:2]))}\n{INDENT}{sub}")
    yes = " ".join(letters[::2]) if len(letters) > 1 else letters[0]
    no = letters[1] if len(letters) > 1 else letters[0]
    commands = f"`/profiling ok {yes}` bring back, one a day\n`/profiling slow {no}` never play again"
    return _card("🕰️ Bring these back?", ["\n".join(lines), commands])


def slow_card(songs: list[dict], letters: list[str], label: str, more: int = 0) -> dict:
    lines = [f"*Favourites you skipped {'earlier today' if label == 'Earlier today' else 'yesterday'}*"]
    for letter, s in zip(letters, songs):
        lines.append(f"`{letter}` {_song(s['name'], ', '.join(s['artist_names'][:2]))}"
                     + ("" if s["sure"] else " *(probably)*")
                     + (f"\n{INDENT}{s['when']}" if s["when"] else ""))
    if more > 0:
        lines.append(f"*+ {more} more not listed*")
    return _card("🐢 Too slow for the car?",
                 ["\n".join(lines), f"`/profiling slow {' '.join(letters[:2])}` never play again"])


# ── building ─────────────────────────────────────────────────────────────────

def build(result: dict | None = None, notes: list[str] | None = None, record: bool = False) -> dict:
    """The whole post for the newest playlist: {content, embeds, thread, replies,
    asked, stop_told, applied_at}. record=True stores the letters it hands out.
    A failing extra section is left out; a failing main post raises."""
    import skip_signals
    cfg = load_config()
    facts = _facts(result)
    versions = db.get_playlist_versions(int(time.time() * 1000) - 2 * DAY_MS)
    if not versions:
        raise RuntimeError("no playlist is recorded")
    current = versions[-1]
    applied = current["applied_at"]
    if facts["applied_at"] is not None and facts["applied_at"] != applied:
        raise RuntimeError("the new playlist wasn't recorded")
    url = f"https://open.spotify.com/playlist/{skip_signals.PLAYLIST_ID}"

    def part(name, fn, default):
        try:
            return fn()
        except Exception as e:
            _warn(f"{name} left out ({type(e).__name__}: {e})")
            return default

    titles, artists = _names(current)
    sections, counts = new_today(current, titles, artists, facts["post_meta"] or {})

    def library():
        import rotation
        return rotation.library(applied)
    lib = part("the loved-songs library", library, {})

    embeds = [_card("New today (number = position)", sections, url)] if sections else []
    back = part("back after a break", lambda: back_after_break(
        current, titles, lib, set(facts["reserved"] or []), applied), [])
    if back:
        embeds.append(_card("↩️ Back after a break", back, None if embeds else url))

    away = bool(facts["inactive"])
    y = None if away else part("yesterday", lambda: yesterday(current), None)
    skipped = [] if away else part("too slow", lambda: too_slow(y, lib, applied), [])
    slow = skipped[:SLOW_MAX]
    state = part("the last post's state", post_call.load, {})
    bring, stop_told = [], False
    if not away and lib and cfg["ask_songs"]:
        def asks():
            queue = bring_back(current, lib, applied)
            asked = state.get("asked") or {}
            queue.sort(key=lambda s: tuple(asked.get(s["track_id"]) or (0, 0)))   # stable: longest wait first
            return queue[:cfg["ask_songs"]]
        bring = part("bring these back", asks, [])
        if bring and int(state.get("unanswered") or 0) >= cfg["ask_stop_after"]:
            bring, stop_told = [], not state.get("stop_told")

    asked = [dict(s, kind="bring") for s in bring] + [dict(s, kind="slow") for s in slow]
    got = list(zip(asked, post_call.assign(state, asked, applied)))
    bring = [s for s, letter in got if letter and s["kind"] == "bring"]      # no free letter → not asked
    slow = [s for s, letter in got if letter and s["kind"] == "slow"]
    bring_letters = [letter for s, letter in got if letter and s["kind"] == "bring"]
    slow_letters = [letter for s, letter in got if letter and s["kind"] == "slow"]
    calls = []
    if bring:
        card = part("the bring-back card", lambda: bring_card(bring, bring_letters, applied), None)
        if card:
            calls.append(card)
        else:
            bring = []
    if slow:
        card = part("the too-slow card",
                    lambda: slow_card(slow, slow_letters, y["label"], len(skipped) - len(slow)), None)
        if card:
            calls.append(card)
        else:
            slow = []

    replies = []
    if y:
        def loved_songs():
            import rotation
            return rotation.loved_ids(lib)
        loved = part("loved songs", loved_songs, set()) if lib else set()
        week = part("this week", lambda: week_line(applied), None)
        card = part("the report card",
                    lambda: report_card(y, loved, week, len(skipped) if slow else 0), None)
        if card:
            replies.append({"kind": "report", "embeds": [card]})
    if calls:
        replies.append({"kind": "call", "embeds": calls})
        if record:
            part("saving the letters", lambda: post_call.save(state), None)

    lines = [headline(counts)]
    if bring:
        n = len(bring)
        lines.append(f"🧵 {_plural(n, 'old favourite')} need{'s' if n == 1 else ''} your OK")
    elif slow:
        lines.append(f"🧵 {_plural(len(slow), 'skipped favourite')}: too slow for the car?")
    elif replies:
        done = sum(1 for s in y["songs"] if s["done"])
        lines.append(f"🧵 {y['label']}: {done} finished · {len(y['songs']) - done} skipped")
    extra = [n for n in (notes or []) if n]
    if stop_told:
        extra.append(f"ℹ️ No reply to the last {cfg['ask_stop_after']} asks, so I've stopped asking about old "
                     "favourites. /profiling ask turns it back on.")
    if not embeds:
        extra.append(f"<{url}>")
    content = "\n".join(lines) + (SEP + "\n".join(extra) if extra else "")

    thread = None
    if replies:
        kinds = [{"report": y["label"].lower() if y else "yesterday", "call": "your call"}[r["kind"]] for r in replies]
        thread = f"{datetime.fromtimestamp(applied / 1000, SGT).strftime('%-d %b')} · {' + '.join(kinds)}"
    return {"content": content[:CONTENT_MAX], "embeds": embeds, "thread": thread, "replies": replies,
            "asked": [s["track_id"] for s in bring], "stop_told": stop_told, "applied_at": applied}


# ── sending ──────────────────────────────────────────────────────────────────

def _token() -> str | None:
    """DISCORD_BOT_TOKEN from ~/.hermes/.env (cron doesn't export it to scripts)."""
    home = os.path.expanduser(os.environ.get("HERMES_HOME") or "~/.hermes")
    value = None
    try:
        with open(os.path.join(home, ".env"), encoding="utf-8", errors="replace") as f:
            for line in f:
                key, sep, v = re.sub(r"^export\s+", "", line.strip()).partition("=")
                if sep and key.strip() == "DISCORD_BOT_TOKEN":
                    value = v.strip().strip("\"'") or None
    except OSError:
        return None
    return value


def _api(token: str, path: str, body: dict, deadline: float) -> tuple[str, dict]:
    """POST to Discord → (outcome, reply). outcome: 'ok' | 'rejected' (Discord said
    no) | 'unsent' (never reached it) | 'unknown' (it may have landed). A message
    carries a nonce, so it is safe to send again; anything else is sent once."""
    retry_safe = bool(body.get("enforce_nonce"))
    maybe_landed = False
    for attempt in range(3):
        left = deadline - time.monotonic()
        if left < 3:
            break
        req = urllib.request.Request(
            API + path, data=json.dumps(body).encode(), method="POST",
            headers={"Authorization": f"Bot {token}", "Content-Type": "application/json",
                     "User-Agent": USER_AGENT})
        wait = 2.0
        try:
            with urllib.request.urlopen(req, timeout=min(12.0, left)) as resp:
                raw = resp.read()
            try:
                reply = json.loads(raw or b"{}")
            except ValueError:
                reply = {}
            return "ok", reply if isinstance(reply, dict) else {}
        except urllib.error.HTTPError as e:
            try:
                reply = json.loads(e.read() or b"{}")
            except Exception:
                reply = {}
            reply = reply if isinstance(reply, dict) else {}
            if e.code == 429:
                try:
                    wait = float(reply.get("retry_after") or 1) + 0.25
                except (TypeError, ValueError):
                    wait = 2.0
                if not 0 <= wait <= 10:
                    return "rejected", reply
            elif e.code < 500:
                _warn(f"Discord refused it: HTTP {e.code} {str(reply)[:200]}")
                return "rejected", reply
            else:
                maybe_landed = True
                if not retry_safe:
                    break
        except Exception as e:                    # timeout / network / TLS
            _warn(f"Discord request failed: {type(e).__name__}: {e}")
            if not isinstance(getattr(e, "reason", None), (socket.gaierror, ConnectionRefusedError)):
                maybe_landed = True
                if not retry_safe:
                    break
        if attempt < 2 and time.monotonic() + wait + 3 < deadline:
            time.sleep(wait)
        else:
            break
    return ("unknown" if maybe_landed else "unsent"), {}


def send(post: dict, channel: str, budget_s: float) -> dict:
    """Post the channel message, open a thread on it and post the replies there
    (in the channel if the thread can't be used). Returns {main, call}: main is
    _api's outcome; call = the "your call" message may be out; replies = how many
    thread messages Discord confirmed."""
    out = {"main": "unsent", "call": False, "replies": 0}
    deadline = time.monotonic() + budget_s
    token = _token()
    if not token:
        _warn("DISCORD_BOT_TOKEN not found")
        return out

    def message(target, content, embeds, kind):
        nonce = "sp" + hashlib.sha256(f"{post['applied_at']}:{kind}:{target}".encode()).hexdigest()[:22]
        body = {"embeds": embeds, "allowed_mentions": {"parse": []}, "nonce": nonce, "enforce_nonce": True}
        if content:
            body["content"] = content
        return _api(token, f"/channels/{target}/messages", body, deadline)

    out["main"], reply = message(channel, post["content"], post["embeds"], "main")
    message_id = reply.get("id")
    if out["main"] != "ok" or not post["replies"]:
        return out
    target = channel
    if message_id:
        made, thread = _api(token, f"/channels/{channel}/messages/{message_id}/threads",
                            {"name": post["thread"], "auto_archive_duration": 1440}, deadline)
        if made == "ok" and thread.get("id"):
            target = thread["id"]
        elif made == "unknown" or thread.get("code") == 160004:    # it exists: a thread's id is its message's
            target = message_id
    for r in post["replies"]:
        sent, _ = message(target, None, r["embeds"], r["kind"])
        if sent == "rejected" and target != channel:
            sent, _ = message(channel, None, r["embeds"], r["kind"])
        out["replies"] += sent == "ok"
        if r["kind"] == "call" and sent in ("ok", "unknown"):
            out["call"] = True
    return out


def deliver(result: dict, notes: list[str], budget_s: float) -> str | None:
    """Build and send this refresh's post. None = Discord didn't confirm it
    (switched off, no time, refused or unanswered): the caller prints the plain
    banner — after a timeout that can double up, which beats a silent 03:00.
    Otherwise a line for the cron log."""
    cfg = load_config()
    if not cfg["cards"]:
        return None
    end = time.monotonic() + budget_s
    if budget_s < 15:
        _warn("no time left in this run for the card")
        return None
    post = build(result, notes, record=True)
    sent = send(post, cfg["channel_id"], end - time.monotonic())
    if sent["main"] != "ok":
        return None
    try:
        post_call.delivered(post["asked"] if sent["call"] else [], post["stop_told"], post["applied_at"])
    except Exception as e:
        _warn(f"couldn't record what was asked: {type(e).__name__}: {e}")
    return f"posted the card; {sent['replies']} of {len(post['replies'])} thread messages confirmed"


def main(argv: list[str]) -> int:
    venv = os.path.expanduser("~/.hermes/scripts/.venv-scripts/lib/python3.11/site-packages")
    if venv not in sys.path:
        sys.path.append(venv)                     # PyYAML, as in the cron wrappers
    db.init_db()
    post = build()
    if argv[:1] == ["--send"] and len(argv) == 2 and argv[1].isdigit():
        print(send(post, argv[1], 60))
    elif not argv:
        print(json.dumps(post, ensure_ascii=False, indent=2))
    else:
        raise SystemExit(__doc__)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
