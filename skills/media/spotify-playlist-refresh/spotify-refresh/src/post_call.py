"""
post_call.py — what the 03:00 post asked, so a reply can be resolved (v2.31).

daily_post.py letters each song it asks about; `/profiling ok|slow <letters>`
looks them up here. A reply to an old post must never act on a different song,
so letters are not recycled day to day: they run A…Z, then AA…ZZ (702 in all,
months of posts) before A comes round again, a song asked again keeps its
letter, and one resolves for 30 days. Stdlib + db only: the /profiling command
runs under the system Python.

State (sampler_state 'post_call'):
  {"next": n, "letters": {"A": {track_id, name, artist_ids, artist_names, kind, at}},
   "asked": {track_id: [times, last_ms]},   # "bring these back?" rotation
   "unanswered": n, "stop_told": bool}      # delivered asks since the last reply
"""
import string

import db

KEY = "post_call"
LETTERS = list(string.ascii_uppercase) + [a + b for a in string.ascii_uppercase for b in string.ascii_uppercase]
TTL_MS = 30 * 86400 * 1000          # an older letter no longer resolves


def load() -> dict:
    state = db.get_sampler_state(KEY)
    return state if isinstance(state, dict) else {}


def save(state: dict):
    db.set_sampler_state(KEY, state)


def _live(entry: dict | None, now_ms: int) -> bool:
    return bool(entry) and now_ms - (entry.get("at") or 0) < TTL_MS


def assign(state: dict, songs: list[dict], now_ms: int) -> list[str | None]:
    """A letter per song, None if every letter is in use (updates `state`; the
    caller saves it)."""
    n = int(state.get("next") or 0)
    letters = state.setdefault("letters", {})
    held = {e["track_id"]: l for l, e in letters.items() if _live(e, now_ms)}
    out = []
    for song in songs:
        letter = held.get(song["track_id"])
        if letter is None:
            for step in range(len(LETTERS)):
                free = LETTERS[(n + step) % len(LETTERS)]
                if not _live(letters.get(free), now_ms):
                    letter, n = free, (n + step + 1) % len(LETTERS)
                    break
        if letter is not None:
            letters[letter] = {"track_id": song["track_id"], "name": song.get("name") or "",
                               "artist_ids": list(song.get("artist_ids") or []),
                               "artist_names": list(song.get("artist_names") or []),
                               "kind": song.get("kind") or "", "at": now_ms}
            held[song["track_id"]] = letter
        out.append(letter)
    state["next"] = n
    return out


def parse_letters(toks: list[str]) -> list[str] | None:
    """['a', 'C,ad'] → ['A', 'C', 'AD'] (repeats dropped); None when anything else is in there."""
    parts = [p for t in toks for p in t.split(",") if p]
    if not parts or not all(len(p) <= 2 and p.isascii() and p.isalpha() for p in parts):
        return None
    return list(dict.fromkeys(p.upper() for p in parts))


def lookup(letters: list[str], now_ms: int) -> tuple[list[dict], list[str]]:
    """(songs, letters that mean nothing now)."""
    known = load().get("letters") or {}
    songs, missing = [], []
    for letter in letters:
        song = known.get(letter)
        if _live(song, now_ms):
            songs.append(song)
        else:
            missing.append(letter)
    return songs, missing


def answered():
    """The listener replied (or asked to be asked again): start counting afresh."""
    state = load()
    state["unanswered"], state["stop_told"] = 0, False
    save(state)


def delivered(track_ids: list[str], stop_told: bool, now_ms: int):
    """A post went out: count its "bring these back?" songs, or remember that the
    "stopped asking" note has been shown."""
    state = load()
    if track_ids:
        asked = state.setdefault("asked", {})
        for tid in track_ids:
            asked[tid] = [(asked.get(tid) or [0, 0])[0] + 1, now_ms]
        state["unanswered"] = int(state.get("unanswered") or 0) + 1
    if stop_told:
        state["stop_told"] = True
    save(state)
