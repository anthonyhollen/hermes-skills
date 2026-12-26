"""
song_label.py — the listener's own marks on songs (v2.30): 'slow' and 'ok'.

User 2026-12-26: slow songs make the driver sleepy. `/profiling slow` marks one;
a 'slow' song is never composed again, by any path, under its track ID or the
same song on another release ID (name + artists). `rotation.py ok` records an
'ok': an approved song may take the buried-favourite slot. Only the listener
writes here, never a score or a screen. Table song_label (db.SCHEMA).

Stdlib + db only: composer, rotation and the /profiling command (no PyYAML)
all import it.
"""

import json
import re
import sqlite3

import db

SLOW, OK = "slow", "ok"
_COLS = ("track_id", "label", "prev_label", "name", "artist_ids", "artist_names", "marked_at", "origin")


# ── "the same song" (also composer's duplicate check) ────────────────────────

def norm_name(name: str) -> str:
    """Lowercase + collapse whitespace; enough to catch case/space variants
    without merging distinct versions ('Song' vs 'Song (Sped Up)')."""
    return re.sub(r"\s+", " ", (name or "").strip().lower())


def track_sig(track: dict):
    """
    Signature identifying 'the same song by the same artist(s)'.
    Two tracks sharing a sig are duplicates even with different track IDs.
    Returns None when the track has no usable name or no artist info —
    such tracks (local files / regional entries) are never sig-matched.
    """
    name = norm_name(track.get("name", ""))
    if not name:
        return None
    artist_ids = [a for a in (track.get("artist_ids") or []) if a]
    if artist_ids:
        return (name, frozenset(artist_ids))
    artist_names = frozenset(norm_name(a) for a in (track.get("artist_names") or []) if a)
    if not artist_names:
        return None
    return (name, artist_names)


def _sigs(track: dict) -> set:
    """By artist IDs and by artist names: a candidate without IDs still matches."""
    return {s for s in (track_sig(track), track_sig(dict(track, artist_ids=None))) if s}


# ── reading ──────────────────────────────────────────────────────────────────

def rows() -> list[dict]:
    """Every mark, oldest first ([] on a database from before v2.30)."""
    try:
        with db.get_conn() as conn:
            got = conn.execute(f"SELECT {', '.join(_COLS)} FROM song_label ORDER BY marked_at, rowid").fetchall()
    except sqlite3.OperationalError as e:
        if "no such table" not in str(e):
            raise
        return []
    out = [dict(zip(_COLS, r)) for r in got]
    for r in out:
        r["artist_ids"] = json.loads(r["artist_ids"] or "[]")
        r["artist_names"] = json.loads(r["artist_names"] or "[]")
    return out


class Marks:
    """The marks, loaded once per caller."""

    def __init__(self, marked: list[dict]):
        self.ids = {SLOW: set(), OK: set()}
        self.sigs = {SLOW: set(), OK: set()}
        for r in marked:
            if r["label"] in self.ids:
                self.ids[r["label"]].add(r["track_id"])
                self.sigs[r["label"]] |= _sigs(r)

    def label(self, track: dict) -> str | None:
        """'slow' | 'ok' | None for a track dict (track_id, name, artist_ids / artist_names).
        'slow' wins."""
        sig = track_sig(track)
        for lab in (SLOW, OK):
            if track.get("track_id") in self.ids[lab] or (sig is not None and sig in self.sigs[lab]):
                return lab
        return None


def load() -> Marks:
    return Marks(rows())


def describe(track_ids: list[str]) -> dict[str, dict]:
    """{track_id: {track_id, name, artist_ids, artist_names}} for stored tracks:
    track_cache, else the newest playlist that carried it."""
    cached = db.get_cached_tracks(track_ids)
    names = db.get_artist_names(sorted({a for c in cached.values() for a in c["artist_ids"]}))
    out = {tid: {"track_id": tid, "name": c.get("name") or "", "artist_ids": c["artist_ids"],
                 "artist_names": [names[a] for a in c["artist_ids"] if a in names]}
           for tid, c in cached.items()}
    unnamed = [t for t in dict.fromkeys(track_ids) if not (out.get(t) or {}).get("artist_names")]
    if unnamed:
        with db.get_conn() as conn:
            for tid in unnamed:
                r = conn.execute("SELECT name, artists FROM playlist_version_track WHERE track_id = ? "
                                 "AND name IS NOT NULL ORDER BY version_id DESC LIMIT 1", (tid,)).fetchone()
                if r:
                    t = out.setdefault(tid, {"track_id": tid, "name": r[0], "artist_ids": [], "artist_names": []})
                    t["artist_names"] = [a for a in (r[1] or "").split(", ") if a]
    return out


# ── writing (the listener's commands only) ───────────────────────────────────

def _put(conn, track: dict, label: str, prev: str | None, now_ms: int, origin: str):
    conn.execute(f"INSERT OR REPLACE INTO song_label ({', '.join(_COLS)}) VALUES ({','.join('?' * len(_COLS))})",
                 (track["track_id"], label, prev, track.get("name"),
                  json.dumps([a for a in (track.get("artist_ids") or []) if a]),
                  json.dumps([a for a in (track.get("artist_names") or []) if a]), now_ms, origin))


def mark_slow(tracks: list[dict], now_ms: int, origin: str = "cli") -> bool:
    """One mark: `tracks` = the song under each ID it answers to (a relinked track
    has two). False = already marked slow: nothing is written, so 'undo' still
    reverses the real last mark."""
    marked = rows()
    marks = Marks(marked)
    if all(marks.label(t) == SLOW for t in tracks):
        return False
    old = {r["track_id"]: r["label"] for r in marked}
    with db.get_conn() as conn:
        for t in tracks:
            if old.get(t["track_id"]) != SLOW:
                _put(conn, t, SLOW, old.get(t["track_id"]), now_ms, origin)
    return True


def undo_slow() -> list[dict]:
    """Reverse the newest slow mark: its rows go back to what they were.
    Returns them ([] = no song is marked slow)."""
    slow = [r for r in rows() if r["label"] == SLOW]
    last = [r for r in slow if r["marked_at"] == slow[-1]["marked_at"]] if slow else []
    with db.get_conn() as conn:
        for r in last:
            if r["prev_label"]:
                conn.execute("UPDATE song_label SET label = ?, prev_label = NULL WHERE track_id = ?",
                             (r["prev_label"], r["track_id"]))
            else:
                conn.execute("DELETE FROM song_label WHERE track_id = ?", (r["track_id"],))
    return last


def mark_ok(track: dict, now_ms: int, origin: str = "cli") -> str | None:
    """The listener approves a song. This also lifts a slow mark on it, under any
    release ID. Returns what it was marked before."""
    marked = rows()
    was = Marks(marked).label(track)
    with db.get_conn() as conn:
        for r in marked:
            if r["label"] == SLOW and (r["track_id"] == track["track_id"] or _sigs(r) & _sigs(track)):
                conn.execute("UPDATE song_label SET label = ?, prev_label = NULL WHERE track_id = ?",
                             (OK, r["track_id"]))
        _put(conn, track, OK, None, now_ms, origin)
    return was
