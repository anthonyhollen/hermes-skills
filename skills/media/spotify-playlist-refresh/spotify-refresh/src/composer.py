"""
composer.py — Playlist composition: core favorites + similar discoveries + wildcards.
Section counts (core/discovery/wildcard, v2.19 llm) and target size are read live from config.yaml → playlist.
v2.19: with llm_discovery.enabled the new-music slots come from stored DeepSeek
picks + similar artists' new releases (llm_discovery.py) instead of the artist graph.
Guardrails (filters, dedupe, per-section + combined per-artist caps) are applied
while picking (see _Picker), then a fallback fill tops the playlist up to size.
"""

import math, random, re, os, sys
from datetime import datetime, timezone
import db, client, scorer, exclusions, skip_signals, rotation, song_label

# ── composition params — read live from config.yaml (playlist block) ───────────
# (defaults below are the current production values; edit config.yaml to tune)
_cfg = {}
_llm_cfg = {}
_full: dict = {}
_cfg_path = os.path.join(os.path.dirname(__file__), "..", "config.yaml")
if os.path.exists(_cfg_path):
    import yaml
    with open(_cfg_path) as _f:
        _full = yaml.safe_load(_f) or {}
    _cfg = _full.get("playlist", {}) or {}
    _llm_cfg = _full.get("llm_discovery", {}) or {}

# "Last known liked" pool for the underfill fallback: affinity_snapshot keeps
# every refresh's scores for scoring.snapshot.retention_days (90).
HISTORY_LIKE_DAYS = int((((_full.get("scoring") or {}).get("snapshot") or {})
                         .get("retention_days", 90)))

_comp = _cfg.get("composition", {}) or {}
_cons = _cfg.get("constraints", {}) or {}
CORE_COUNT      = _comp.get("core", 12)
DISCOVERY_COUNT = _comp.get("discovery", 6)
WILDCARD_COUNT  = _comp.get("wildcard", 2)
LLM_COUNT       = _comp.get("llm", 0)           # v2.19 DeepSeek picks (llm_discovery.py)
THROWBACK_COUNT = _comp.get("throwback", 0)     # v2.26 loved songs not played lately (rotation.py)
TARGET_SIZE     = _cfg.get("target_size", CORE_COUNT + THROWBACK_COUNT + DISCOVERY_COUNT + WILDCARD_COUNT + LLM_COUNT)
MAX_PER_ARTIST          = _cons.get("max_tracks_per_artist", 3)            # per-section cap (core / discovery / wildcard independently)
MAX_PER_ARTIST_COMBINED = _cons.get("max_tracks_per_artist_combined", 4)   # combined-pool cap applied after sections are merged
WILDCARD_WINDOW_DAYS    = _cons.get("wildcard_release_window_days", 30)     # "new release" window for wildcards
TOP_ARTISTS_N   = 10   # how many liked artists to iterate for discovery/wildcard

# v2.19: llm_discovery.enabled switches the new-music sections to stored DeepSeek
# picks + similar artists' new releases (no artist-graph calls at refresh time).
# Off = exact v2.18 behaviour: the llm slots become artist-graph discovery,
# wildcards come from the top-10 artists, block order.
_llm_flag = _llm_cfg.get("enabled", False)
LLM_ENABLED = _llm_flag if isinstance(_llm_flag, bool) else str(_llm_flag).strip().lower() in ("true", "yes", "on", "1")
NEW_MUSIC_LAYOUT = _cfg.get("new_music_layout", "block")   # front | mix | block
MIX_LEAD_CORE    = 3      # mix layout: favourites before the first new song
# v2.28 front layout (user 2026-12-10): new songs where an in-order listener is
# fresh and actually gets to — positions FRONT_LEAD+1 … FRONT_WINDOW, one new song
# then FRONT_SPACING favourites; any left over are spread through the rest.
_front = _cfg.get("front_layout", {}) or {}
FRONT_LEAD    = int(_front.get("lead", 2))
FRONT_WINDOW  = int(_front.get("window", 22))
FRONT_SPACING = int(_front.get("spacing", 1))
# Config values; compose_playlist() re-derives the live counts from these plus any
# applied auto-tuner levers (src/tuner.py) on every run.
_BASE = {"core": CORE_COUNT, "throwback": THROWBACK_COUNT, "llm": LLM_COUNT, "wildcard": WILDCARD_COUNT,
         "front_window": FRONT_WINDOW, "spacing": FRONT_SPACING}
LEVERS: dict = {}         # the tuner levers the last compose applied ({} = config as is)


def _apply_levers() -> dict:
    """Set the section counts / front-layout knobs for this compose: config values,
    overridden by the auto-tuner's APPLIED levers (tuner.levers() is {} in shadow
    mode or off). The playlist size never changes: core absorbs the difference."""
    global CORE_COUNT, THROWBACK_COUNT, LLM_COUNT, WILDCARD_COUNT, FRONT_WINDOW, FRONT_SPACING, LEVERS
    CORE_COUNT, THROWBACK_COUNT = _BASE["core"], _BASE["throwback"]
    LLM_COUNT, WILDCARD_COUNT = _BASE["llm"], _BASE["wildcard"]
    FRONT_WINDOW, FRONT_SPACING = _BASE["front_window"], _BASE["spacing"]
    lv: dict = {}
    try:
        import tuner
        lv = tuner.levers() or {}
    except Exception as e:      # the tuner is a bonus — config values on any failure
        print(f"⚠️  auto-tuner levers unavailable ({type(e).__name__}: {e}); using config", file=sys.stderr)
        lv = {}
    if "new" in lv or "throwback" in lv:
        if "new" in lv:          # ≥ 1 while DeepSeek slots exist (0 would switch to the artist graph)
            LLM_COUNT = max(1 if _BASE["llm"] > 0 else 0, int(lv["new"]) - WILDCARD_COUNT)
        if "throwback" in lv:
            THROWBACK_COUNT = max(0, int(lv["throwback"]))
        CORE_COUNT = max(0, TARGET_SIZE - DISCOVERY_COUNT - WILDCARD_COUNT - LLM_COUNT - THROWBACK_COUNT)
    if "front_window" in lv:
        FRONT_WINDOW = int(lv["front_window"])
    if "spacing" in lv:
        FRONT_SPACING = int(lv["spacing"])
    LEVERS = dict(lv)
    return LEVERS
LAST_INFO: dict = {}      # the last compose_playlist's new-music counts / batch status (refresher logs it)

# ── Spares for greyed-out songs (v2.30, playability.py) ──────────────────────
# compose_playlist only notes where its candidates came from; nothing is drawn
# until substitute() is asked, so spares can't change what was composed.
_SPARES: dict = {}        # section → (picker, () → candidates, per-section cap, per-artist counts)
_NOTE_STATUS: dict = {}   # the batch status behind the last DeepSeek compose's banner note
_SPARE_ORDER = {"llm": ("llm", "wildcard", "core", "throwback"),
                "wildcard": ("wildcard", "llm", "core", "throwback"),
                "encore": ("encore", "llm", "wildcard", "core", "throwback"),
                "discovery": ("discovery", "wildcard", "core", "throwback"),
                "throwback": ("throwback", "core"),
                "core": ("core", "throwback"),
                "fallback": ("core", "throwback")}


def substitute(track: dict) -> dict | None:
    """A spare for a track of the last compose that turned out greyed out: same
    section first, under the same guardrails, never a song already on the
    playlist or handed out before. None = nothing left."""
    order = _SPARE_ORDER.get(track.get("source"), ("core", "throwback"))
    if track.get("origin") == "artist":       # v2.33: only an artist song is replaced by one (daily maximum)
        order = ("artist",) + order
    for section in order:
        if section in _SPARES:
            picker, candidates, cap, counts = _SPARES[section]
            got = picker.fill(candidates(), 1, section_cap=cap,
                              source="wildcard" if section == "artist" else section, counts=counts)
            if got:
                return got[0]
    return None


def recount(info: dict, tracks: list[dict]) -> dict:
    """LAST_INFO's section counts for the list actually on the playlist (after swaps)."""
    of = lambda src: [t for t in tracks if t.get("source") == src]
    counts = {src: len(of(src)) for src in ("core", "throwback", "llm", "encore", "wildcard")}
    counts["more_from"] = sum(1 for t in of("llm") if t.get("_more_from"))
    counts["scouted"] = sum(1 for t in of("wildcard") if t.get("origin") == "scout")
    counts["artist_songs"] = sum(1 for t in of("wildcard") if t.get("origin") == "artist")
    info.update({k: v for k, v in counts.items() if k in info})
    if "llm_target" in info:        # a DeepSeek compose: the note follows the final list
        info["note"] = _llm_note(info["llm"], info["wildcard"], _NOTE_STATUS, info["encore"],
                                 info.get("artist_songs", 0))
    return info


# ── Live version filter ──────────────────────────────────────────────────────
# Matches standard live-performance markers in track names:
#   (Live), (Live at Madison Square Garden), [Live], - Live, – Live
#   "Live at/from/@ ..." (no dash needed), a trailing "Live" right after a
#   closing quote, and "... (World) Tour ... Live" titles that end in the marker
#   (e.g. XG 'NEW DANCE - XG 1st WORLD TOUR "The first HOWL" Live').
# Does NOT match: "Live and Let Die", "Stayin' Alive", "Long Live", etc. —
# a bare trailing "Live" with no quote/tour/at-from context is kept.
_LIVE_VERSION_RE = re.compile(
    r'[\(\[]\s*live\b'       # (Live...) or [Live...] — parenthesized marker
    r'|\s*[\-\u2013\u2014]\s*live\b'              # - Live / – Live after dash separator
    r'|\blive\s+(?:at|from|@)\b'      # "Live at/from/@ ..." — strong live-album phrasing, no delimiter needed
    r'|["“”]\s*live\s*$'          # trailing "Live" right after a closing quote (tour-recording titles)
    r'|\b(?:world\s+)?tour\b.*\blive\s*$',  # "... (World) Tour ... Live" ending in the live marker
    re.IGNORECASE
)

def _is_live_version(name: str) -> bool:
    """Return True if track name indicates a live performance version."""
    return bool(_LIVE_VERSION_RE.search(name or ""))


# ── Instrumental filter ──────────────────────────────────────────────────────
# Matches instrumental / karaoke markers used by Spotify catalogue:
#   (Instrumental), [Instrumental], - Instrumental, – Instrumental
#   (Inst.), [Inst.], - Inst., – Inst.   ← the "Inst." abbreviation (e.g. izna "Psycho - Inst.")
#   "Instrumental Version" (Spotify-owned instrumental catalogue entries)
#   "Karaoke Version"
# Does NOT match prose where "Instrumental" is the song/band title itself —
# the parens/bracket/dash anchor + case-insensitive word boundary mirrors
# the live-version regex. The abbreviation branch requires the trailing period
# ("inst.") so it can't fire on words like "Instant"/"Instinct"/"Install".
# "Instrumental Version" / "Karaoke Version" are matched as terminator phrases
# after any leading separator the catalog uses.
_INSTRUMENTAL_RE = re.compile(
    r'[\(\[]\s*(?:instrumental\b|inst\.)'                  # (Instrumental...) or [Instrumental...] — parenthesized marker
    r'|\s*[\-\u2013\u2014]\s*(?:instrumental\b|inst\.)'          # - Instrumental... or – Instrumental... after dash separator
    r'|\binstrumental\s+version\b'              # "Instrumental Version" (Spotify-owned catalogue)
    r'|\bkaraoke\s+version\b',                  # "Karaoke Version"
    re.IGNORECASE
)

def _is_instrumental_version(name: str) -> bool:
    """Return True if track name indicates an instrumental or karaoke version."""
    return bool(_INSTRUMENTAL_RE.search(name or ""))


# ── Remix filter ──────────────────────────────────────────────────────────────
# Matches remix-version markers in track names (e.g. izna "SIGN (Remix)"):
#   (Remix), [Remix], (Club Remix), (Tiësto Remix), (Remixes), - Remix,
#   – Artist Remix, and a trailing "Remix"/"Remixes"/"Remixed" at end of title.
# "remix" is word-bounded so it can't fire mid-word ("Remixing", "premix" are
# kept), and IGNORECASE so case doesn't matter. Accepted tradeoff (mirrors the
# baby-sleep filter): a song titled exactly "Remix" would also be caught — remix
# titles are reliably version markers, so this errs toward excluding them.
_REMIX_RE = re.compile(
    r'[\(\[][^)\]]*\bremix(?:e[sd])?\b'          # (Remix) / (Club Remix) / [Remix] / (Remixes) — remix inside parens/brackets
    r'|[\-\u2013\u2014]\s.*\bremix(?:e[sd])?\b'        # - Remix / – Artist Remix after a dash separator
    r'|\bremix(?:e[sd])?\b\s*$',                 # trailing "Remix"/"Remixes"/"Remixed" at end of title
    re.IGNORECASE
)

def _is_remix_version(name: str) -> bool:
    """Return True if track name indicates a remix version."""
    return bool(_REMIX_RE.search(name or ""))


# ── Unplayable / region-locked filter ────────────────────────────────────────
# Spotify keeps tracks in the catalogue that are not licensed in the user's
# market. They appear greyed out in-app and error with "this content is not
# available" on play (reported: izna "Animal Fries", "PROUD CITIZEN").
#
# Unlike the name-based filters above, this is a DATA check, not a regex — the
# signal comes from the API response, so it can only be applied where a raw
# track object is in hand (discovery + wildcard live fetches). Note:
#   - `is_playable` is present ONLY when the request passed `market=` — every
#     composer fetch does, but a caller that forgets would silently see None.
#   - `restrictions` is returned with or without `market`, so it is checked too
#     rather than trusting `is_playable` alone.
# Absent BOTH fields the track is treated as playable (fail-open) — the vast
# majority of tracks carry neither, and failing closed would empty the pool.
def _is_unplayable(track: dict) -> bool:
    """
    Return True if a raw Spotify track object is known to be unplayable in the
    user's market (greyed out in-app).

    Fail-open by design: only an explicit `is_playable: false` or a present
    `restrictions.reason` marks a track unplayable. A track dict with neither
    field (e.g. one rebuilt from track_cache, which stores no playability
    column) is treated as playable.
    """
    if not isinstance(track, dict):
        return False
    if track.get("is_playable") is False:
        return True
    restrictions = track.get("restrictions") or {}
    return bool(isinstance(restrictions, dict) and restrictions.get("reason"))


# ── Same-song / same-artist duplicate detection ─────────────────────────────
# Track-ID dedupe alone cannot catch the same song released under DIFFERENT
# IDs — e.g. 'Shapeshifter' by Baby DONT Cry exists both as the standalone
# single (0kkqkpgbkLFpopZqPAH1CO) and on 'The 1st Mini Album [AFTER CRY]'
# (6ONjO8j2uE9Y9wPgbYR3fw). Discovery can surface the album copy while the
# liked single sits in core, and both pass the track-ID check. The (normalized
# name, artist set) signature lives in song_label.py, so a song marked slow and a
# duplicate mean the same "song"; first occurrence wins (core favorites precede
# discovery/wildcard in the combined pool, so the liked/heard release is kept).
_normalize_track_name = song_label.norm_name
_track_sig = song_label.track_sig


def _dedupe_tracks(pool: list[dict]) -> list[dict]:
    """Dedupe by track ID, then by same-song/same-artist signature."""
    seen_ids: set[str] = set()
    seen_sigs: set = set()
    out = []
    for t in pool:
        tid = t.get("track_id") or ""
        if tid and tid in seen_ids:
            continue
        sig = _track_sig(t)
        if sig is not None and sig in seen_sigs:
            continue
        if tid:
            seen_ids.add(tid)
        if sig is not None:
            seen_sigs.add(sig)
        out.append(t)
    return out



def _in_cooldown(t: dict, cooldown) -> bool:
    """cooldown = (track_ids, same-song signatures) from skip signals, or None."""
    if not cooldown:
        return False
    ids, sigs = cooldown
    if t.get("track_id") in ids:
        return True
    sig = _track_sig(t)
    return sig is not None and sig in sigs


def _cooldown_sets(track_ids: set[str]):
    """(ids, sigs) — the signature catches another release of the same song."""
    sigs = {s for s in (_track_sig(c) for c in db.get_cached_tracks(list(track_ids)).values())
            if s is not None}
    return set(track_ids), sigs


def _passes_output_filters(t: dict, blocked: set[str], cooldown=None) -> bool:
    """Every output guardrail except dedupe/caps: blocklist, live / instrumental /
    remix version filters, unplayable, category + album exclusions, and (skip
    signals on) the skip cooldown / demotion."""
    name = t.get("name") or ""
    return (t.get("track_id") not in blocked
            and not _in_cooldown(t, cooldown)
            and not _is_live_version(name)
            and not _is_instrumental_version(name)
            and not _is_remix_version(name)
            and not _is_unplayable(t)
            and not exclusions.is_output_excluded_track(
                name, t.get("artist_ids"), t.get("track_id", ""), t.get("album_name", "")))


def _primary_artist(t: dict) -> str:
    return t["artist_ids"][0] if t.get("artist_ids") else ""


class _Picker:
    """
    Shared composition state. Every accepted track has passed the output filters,
    is not a duplicate (track ID or same-song signature) of an accepted track, and
    keeps its primary artist within MAX_PER_ARTIST_COMBINED across the whole
    playlist (and within the per-section cap while filling a section).

    Guardrails are applied WHILE picking, not after sampling: a filtered/capped
    candidate is skipped and the next one tried, so a section is only short when
    its candidate supply is genuinely exhausted. (Sampling first and filtering
    after left discovery at ~3–8 of 12 — live/Inst./XDM picks were dropped with
    no refill.) Tracks with no known artist ID are never bucketed under the caps.
    """

    def __init__(self, blocked: set[str], cooldown=None, marks=None):
        self.blocked = blocked
        self.cooldown = cooldown          # (ids, sigs) with skip signals on, else None
        self.marks = marks                # song_label.Marks: 'slow' songs are never placed
        self.ids: set[str] = set()
        self.sigs: set = set()
        self.artist_counts: dict[str, int] = {}

    def try_add(self, t: dict, section_counts: dict | None = None, section_cap: int = 0) -> bool:
        tid = t.get("track_id") or ""
        if not tid or tid in self.ids:
            return False
        if self.marks and self.marks.label(t) == song_label.SLOW:
            return False  # every section, fallback, relax and spare goes through here
        sig = _track_sig(t)
        if sig is not None and sig in self.sigs:
            return False  # same song from same artist(s) already picked (different release ID)
        primary = _primary_artist(t)
        if primary:
            if self.artist_counts.get(primary, 0) >= MAX_PER_ARTIST_COMBINED:
                return False
            if section_counts is not None and section_counts.get(primary, 0) >= section_cap:
                return False
        if not _passes_output_filters(t, self.blocked, self.cooldown):
            return False
        self.ids.add(tid)
        if sig is not None:
            self.sigs.add(sig)
        if primary:
            self.artist_counts[primary] = self.artist_counts.get(primary, 0) + 1
            if section_counts is not None:
                section_counts[primary] = section_counts.get(primary, 0) + 1
        return True

    def fill(self, ordered: list[dict], n: int, section_cap: int | None = MAX_PER_ARTIST,
             source: str | None = None, counts: dict | None = None) -> list[dict]:
        """Take up to n tracks from `ordered` (best first) that pass every guardrail.
        `counts` shares one per-artist section count across several fills (v2.19:
        one song per new artist across the llm + wildcard sections)."""
        if section_cap is None:
            counts = None
        elif counts is None:
            counts = {}
        out = []
        for t in ordered:
            if len(out) >= n:
                break
            if self.try_add(t, counts, section_cap or 0):
                if source:
                    t["source"] = source
                out.append(t)
        return out


def _weighted_order(items: list, weights: list[float]) -> list:
    """
    Weighted-random permutation WITHOUT replacement (Efraimidis–Spirakis: sort by
    u^(1/w)). Taking the first n is an exact weighted sample of n; the rest is the
    ordered remainder a picker falls through to when a pick is filtered out.
    Non-positive weights go last, in random order.
    Keys are (log(u)/w, 0) for w > 0 and (-inf, u) otherwise, sorted descending.
    """
    keyed = []
    for item, w in zip(items, weights):
        u = 1.0 - random.random()          # (0, 1] — log() is safe
        # log(u)/w ranks identically to u**(1/w) but can't underflow to 0.0 for
        # tiny w (which would tie keys and fall back to input order).
        keyed.append(((math.log(u) / w, 0) if w > 0 else (float("-inf"), u), item))
    keyed.sort(key=lambda x: x[0], reverse=True)
    return [item for _, item in keyed]


def _spread(base: list, extra: list, lead_extra: bool = False) -> list:
    """Interleave `extra` evenly through `base`, keeping both orders (ties: base
    first). _spread(21 core, 16 new) ≈ every other song; lead_extra=True starts
    with an extra item (the mix layout's position 4)."""
    if not extra or not base:
        return list(base) + list(extra)
    keyed = [((i + 0.5) / len(base), 0, i, t) for i, t in enumerate(base)]
    keyed += [((i / len(extra)) if lead_extra else (i + 0.5) / len(extra), 1, i, t) for i, t in enumerate(extra)]
    keyed.sort(key=lambda x: x[:3])
    return [t for *_, t in keyed]


def _round_robin(items: list[dict], key) -> list[dict]:
    """Reorder so consecutive items rotate across key(item) groups (group order =
    first appearance) — one EP can't crowd the front of the wildcard list."""
    groups: dict = {}
    for t in items:
        groups.setdefault(key(t), []).append(t)
    out, queues = [], list(groups.values())
    while queues:
        queues = [q for q in queues if q]
        for q in queues:
            out.append(q.pop(0))
    return out


def _llm_candidates(heard_ids: set[str], heard_sigs: set, skipped: set[str] | None,
                    liked_ids: set[str] | None = None, unreached: set[str] | None = None) -> dict:
    """{picks, releases, encores, encore_slots, status} from the stored
    llm_discovery batches — DB only, no API calls. Re-checks what may have changed
    since the job ran: heard (ID + same-song signature), sampler-skipped, artists
    the listener now knows (unless their DeepSeek songs were finished), J-pop /
    version guards and the release window. Encores (v2.20) are finished,
    never-skipped DeepSeek songs offered again until they become favourites.
    Output filters, cooldown, blocklist and caps are applied by the picker. Never
    raises: any failure → empty lists, so a broken store can only cost the
    new-music slots, never the refresh."""
    empty = {"picks": [], "releases": [], "encores": [], "encore_slots": 0, "more_from_slots": 0}
    try:
        import llm_discovery as ld
        cfg = ld.load_config()
        status = ld.supply_status()
        known, positive = ld.known_artist_ids(), ld.positive_artist_ids()
        blocked_names = ld._blocked_names(cfg)
        cutoff = datetime.now(timezone.utc).timestamp() * 1000 - WILDCARD_WINDOW_DAYS * 86400 * 1000

        heard_base = ld.heard_base_sigs(heard_ids)
        rctx = {"known": known, "positive": positive, "cfg": cfg, "last_heard": ld.artist_last_heard(),
                "now": int(datetime.now(timezone.utc).timestamp() * 1000)}
        try:                    # v2.28: a liked artist's new release skips the known-artist cool-off
            rctx["liked"] = set(ld.liked_artists_ranked(rctx["now"], cfg))
        except Exception:
            rctx["liked"] = set()
        scout_min = _parse_release_ms(str(cfg.get("scout_min_release") or "2025-01-01"))

        def usable(c: dict, release: bool = False) -> bool:
            # a release by a known artist is OK once they have been unheard for the cool-off
            blocked_artist = (lambda a: ld.release_blocked_artist(a, rctx)) if release else \
                             (lambda a: a in known and a not in positive)
            own = _primary_artist(c) in positive        # their own song: a featured guest doesn't block it
            return not (_is_heard(c, heard_ids, heard_sigs) or ld.base_sig(c) in heard_base
                        or (skipped and c["track_id"] in skipped)
                        or (not own and any(blocked_artist(a) for a in (c.get("artist_ids") or [])))
                        or ld.is_japanese(c.get("name", ""), c.get("artist_names") or [],
                                          c.get("album_name", ""), blocked_names)
                        or ld.bad_version(c.get("name", ""), c.get("duration_ms"), cfg["min_duration_s"]))

        # v2.26: a pick placed on rotation.unreached_max listened playlists without
        # ever being reached leaves the pool (it would hold a slot for a week).
        picks = _dedupe_tracks([c for c in ld.load_candidates("pick", cfg["max_pick_age_days"])
                                if usable(c) and not (unreached and c["track_id"] in unreached)])
        # Newest batch first; within a batch "close" and "adjacent" picks are
        # interleaved and "major"-tier picks go last.
        by_batch: dict[int, list[dict]] = {}
        for c in picks:
            by_batch.setdefault(c.get("_batch_id") or 0, []).append(c)
        ordered = []
        for bid in sorted(by_batch, reverse=True):
            group = by_batch[bid]
            close = [c for c in group if c.get("fit") != "adjacent" and c.get("tier") != "major"]
            adjacent = [c for c in group if c.get("fit") == "adjacent" and c.get("tier") != "major"]
            ordered += _spread(close, adjacent) + [c for c in group if c.get("tier") == "major"]
        scout_on = ld._truthy(cfg.get("scout_enabled"))     # off → finds already stored stay out too
        releases = [c for c in ld.load_candidates("new_release", cfg["new_release_max_age_days"])
                    if usable(c, release=True) and (scout_on or c.get("origin") != "scout")
                    and _parse_release_ms(c.get("release_date", "")) >= (scout_min if c.get("origin") == "scout" else cutoff)
                    and (not c.get("_artist_id") or _primary_artist(c) == c["_artist_id"])]   # not a feature
        releases = _round_robin(_dedupe_tracks(releases), _primary_artist)
        try:
            # real skips are handled there (replay skips excused); the skip cooldown /
            # demotion still applies through the picker
            encores = ld.encore_candidates(liked_ids or set(), cfg=cfg)
        except Exception as e:      # encores are a bonus — never cost the picks
            print(f"⚠️  DeepSeek encores unavailable ({type(e).__name__}: {e})", file=sys.stderr)
            encores = []
        for c in ordered:      # more songs by artists whose DeepSeek songs were finished
            c["_more_from"] = any(a in positive for a in (c.get("artist_ids") or []))
        return {"picks": ordered, "releases": releases, "encores": encores,
                "encore_slots": min(int(cfg["encore_slots"]), LLM_COUNT),
                "more_from_slots": int(cfg["more_from_max_slots"]), "status": status}
    except Exception as e:
        print(f"⚠️  DeepSeek picks unavailable ({type(e).__name__}: {e}); "
              f"new-music slots fall back to favourites", file=sys.stderr)
        return dict(empty, status={"status": "error", "age_h": None, "error": f"{type(e).__name__}: {e}"})


def _llm_note(n_llm: int, n_wild: int, status: dict, n_encore: int = 0, n_artist: int = 0) -> str | None:
    """One honest line (run_log; not posted since v2.34) when favourites filled
    new-song slots, or when the DeepSeek picks are short because the batch failed or went stale (never any
    model text). Only first listens (picks, releases) count as new; repeats
    (encores) are shown apart."""
    slots = LLM_COUNT + WILDCARD_COUNT
    filled = max(0, slots - n_llm - n_encore - n_wild)      # new-song slots favourites took
    st, age = status.get("status"), status.get("age_h")
    healthy = st == "ok" and age is not None and age <= 30
    if not filled and (healthy or n_llm + n_encore >= LLM_COUNT):
        return None
    note = (f"DeepSeek picks {n_llm}, new releases {n_wild - n_artist}"
            + (f", from artists you finish {n_artist}" if n_artist else "")
            + (f", repeats {n_encore}" if n_encore else "") + " today")
    if not healthy:
        reason = {"none": "no DeepSeek run yet", "error": "the last DeepSeek run crashed",
                  "killed": "the last DeepSeek run was cut off",
                  "partial": ("the last DeepSeek run failed" if status.get("llm_failed")
                              else "the last DeepSeek run found no usable songs" if status.get("none_usable")
                              else "Spotify lookups failed in the last DeepSeek run")
                  }.get(st, "the DeepSeek picks could not be read")
        if st == "ok":
            reason = f"the last DeepSeek run is {age:.0f}h old"
        note += f" ({reason})"
    tail = f"favourites filled {filled} of {slots} new-song slots" if filled else "topped up with other new songs"
    return f"{note}; {tail}"


def _artist_candidates(heard_ids: set[str], heard_sigs: set, skipped: set[str] | None) -> list[dict]:
    """v2.33: stored unheard songs by artists the listener nearly always finishes
    (llm_discovery.finished_artists, re-checked today), one per artist in turn —
    the artist who has waited longest first. DB only; any failure → none."""
    try:
        import llm_discovery as ld
        cfg = ld.load_config()
        if not ld._truthy(cfg.get("artist_songs_enabled")):
            return []
        eligible = ld.finished_artists(cfg, int(datetime.now(timezone.utc).timestamp() * 1000))
        if not eligible:
            return []
        heard_base, blocked_names = ld.heard_base_sigs(heard_ids), ld._blocked_names(cfg)
        by_artist: dict[str, list] = {}
        for c in _dedupe_tracks(ld.load_candidates("artist", cfg["artist_songs_max_age_days"])):
            if (c.get("_artist_id") != _primary_artist(c) or _is_heard(c, heard_ids, heard_sigs)
                    or ld.base_sig(c) in heard_base or (skipped and c["track_id"] in skipped)
                    or ld.is_japanese(c.get("name", ""), c.get("artist_names") or [], c.get("album_name", ""),
                                      blocked_names)
                    or ld.bad_version(c.get("name", ""), c.get("duration_ms"), cfg["min_duration_s"])):
                continue
            c["_more_from"] = True
            by_artist.setdefault(c["_artist_id"], []).append(c)
        turns = ld.artist_turns([a for a in eligible if a in by_artist])
        return _round_robin([c for a in turns for c in by_artist[a]], _primary_artist)
    except Exception as e:
        print(f"⚠️  songs by finished artists unavailable ({type(e).__name__}: {e})", file=sys.stderr)
        return []


def _artist_songs_max() -> int:
    try:
        import llm_discovery as ld
        return max(0, int(ld.load_config()["artist_songs_max"]))
    except Exception:
        return 0


def _history_fill(pool: list, picker, hist_ids: list, history_filled: int):
    """Top up from the last known liked tracks (HISTORY_LIKE_DAYS) — (pool, hist_ids, filled)."""
    need = TARGET_SIZE - len(pool)
    hist = db.get_historical_likes(
        int(datetime.now(timezone.utc).timestamp() * 1000) - HISTORY_LIKE_DAYS * 86400 * 1000,
        scorer.LIKE_THRESHOLD)
    hist_ids = [h["track_id"] for h in hist if h["track_id"] not in picker.ids]
    added = picker.fill(_fetch_track_metadata(hist_ids), need, section_cap=None, source="fallback")
    return pool + added, hist_ids, history_filled + len(added)


def compose_playlist(affinity_scores: dict[str, float], dry_run: bool = False,
                     inactive: bool = False, library: dict | None = None) -> list[dict]:
    """
    Main entry point. Takes affinity scores dict {track_id: score}, returns up to
    TARGET_SIZE track dicts (track_id, name, artist_ids, uri, source, ...).
    dry_run=True makes the same read-only API calls but writes nothing to the DB
    (no artist_cache upserts); the playlist is never touched here either way.
    inactive=True (no play in the scoring window — the listener is away) fills
    every slot from the last known favourites: no discovery, no new music.
    v2.26 (rotation.py, config rotation.enabled): `throwback` slots come from the
    loved-songs library (`library` = rotation.library(), computed here when None);
    retired songs are hidden like the blocklist; never-reached DeepSeek picks are
    dropped; the fallback tops up from the library before the 90-day snapshot.
    """
    _apply_levers()
    liked    = scorer.get_liked_tracks(affinity_scores)
    neutral  = scorer.get_neutral_tracks(affinity_scores)
    blocked  = set(db.get_blocklist())

    # Skip signals (config.yaml → skip_signals.enabled; off = pre-v2.18 behaviour):
    # cooldown + demotion keep recently skipped tracks out; every observed
    # exposure counts as heard; skipped tracks never return as "heard" wildcards.
    use_signals = skip_signals.enabled()
    cool = skip_signals.cooldown_state() if use_signals else None
    cooldown = _cooldown_sets(set(cool["cooldown"]) | set(cool["demoted"])) if cool else None
    skipped = skip_signals.skipped_ids() if use_signals else None

    # v2.26 rotation: off = the throwback slots go back to core (exact v2.25.1).
    # Retirement / unreached apply whenever rotation is on (even with throwback: 0,
    # matching the refresher's ban exemption); the throwback section needs slots.
    rot_cfg = rotation.load_config()
    rot_on = rotation.enabled(rot_cfg)
    lib, retired, tb_order = {}, set(), []
    if rot_on:
        try:
            lib = library if library is not None else rotation.library()
            retired = rotation.retired_ids()
        except Exception as e:      # the rotation is a bonus — never cost the refresh
            print(f"⚠️  rotation unavailable ({type(e).__name__}: {e}); favourites only", file=sys.stderr)
            rot_on, lib, retired = False, {}, set()
    tb_on = rot_on and THROWBACK_COUNT > 0
    core_n = CORE_COUNT + (0 if rot_on else THROWBACK_COUNT)
    blocked |= retired              # retired = hidden everywhere until a full play
    try:
        import playability
        blocked |= playability.blocked_ids()    # greyed out lately (returns after retry_days)
    except Exception as e:
        print(f"⚠️  greyed-out memory unavailable ({type(e).__name__}: {e})", file=sys.stderr)
    marks    = song_label.load()    # v2.30 the listener's 'slow' / 'ok' marks
    picker   = _Picker(blocked, cooldown, marks)
    core_counts, tb_counts, new_artists, enc_counts = {}, {}, {}, {}   # per-artist, per section

    # v2.19: DeepSeek picks + similar artists' new releases replace the artist
    # graph (stored by the llm_discovery job — no API calls here). Disabled → the
    # llm slots go to artist-graph discovery, exactly as in v2.18.
    global LAST_INFO
    LAST_INFO = {}
    history_filled = 0
    hist_ids: list[str] = []
    due, reserved = [], []          # v2.30 the buried-favourite queue / its slot
    use_llm = LLM_ENABLED and LLM_COUNT > 0

    if inactive:
        # Away mode (user 2026-11-21): nothing played in the whole scoring window,
        # so refresher anchored the scores at the last listening day. Fill all
        # TARGET_SIZE slots from those last-known favourites — no new music while
        # away. The combined per-artist cap still applies; the history pool and
        # neutral tracks top up when the last active window is thin.
        core = picker.fill(_pick_core_favorites(liked), TARGET_SIZE, source="core")
        disc_cands, wild_cands, llm_cands, enc_cands = [], [], [], []
        wildcard, encore, llm, throwback = [], [], [], []
        unreached: set[str] = set()
        pool = list(core)           # a copy: the fallback fill must not grow `core`
    else:
        token = client.get_token()
        heard_ids = _get_heard_track_ids()
        if use_signals:
            heard_ids |= skip_signals.heard_ids()
        heard_sigs = {s for s in (_track_sig(c) for c in db.get_cached_tracks(list(heard_ids)).values())
                      if s is not None}
        artist_affinity = _aggregate_artist_affinity(liked)
        top_artists = sorted(artist_affinity.items(), key=lambda x: x[1], reverse=True)[:TOP_ARTISTS_N]
        artist_data: dict[str, dict] = {}   # per-run memo shared by discovery + wildcards
        disc_n = DISCOVERY_COUNT + (0 if use_llm else LLM_COUNT)

        # ── 1. Core favorites (CORE_COUNT) — weighted by affinity ───────────
        core_order = _pick_core_favorites(liked)

        # ── 1a. v2.30 buried favourite: the approved song that has waited longest
        #        takes one throwback slot, picked BEFORE core so its artist's
        #        current songs can't use up the combined cap first ─────────────
        n_res = min(int(rot_cfg["reserved_slots"]), THROWBACK_COUNT) if tb_on else 0
        if n_res > 0:
            try:
                due = [t for t, _ in rotation.due_queue(lib, {tid for tid, _ in liked}, cfg=rot_cfg)]
                ready = [t for t in _fetch_track_metadata(due) if rotation.reserved_pass(t, marks)]
                reserved = picker.fill(ready, n_res, section_cap=int(rot_cfg["per_artist"]),
                                       source="throwback", counts=tb_counts)
            except Exception as e:  # never cost the refresh: the lottery takes the slot
                print(f"⚠️  buried favourite unavailable ({type(e).__name__}: {e})", file=sys.stderr)

        # ── 1a2. v2.33 unheard songs by artists the listener nearly always finishes,
        #        also before core, so their favourites can't use up the artist cap.
        #        They fill new-song slots: the wildcard ones first ────────────────
        artist_cands, more = [], []
        if use_llm:
            artist_cands = _artist_candidates(heard_ids, heard_sigs, skipped)
            more = picker.fill(artist_cands, min(_artist_songs_max(), WILDCARD_COUNT + LLM_COUNT),
                               section_cap=1, source="wildcard", counts=new_artists)

        core = picker.fill(core_order, core_n, source="core", counts=core_counts)

        # ── 1b. Throwbacks (v2.26): loved songs that are not current favourites,
        #        rotated through the library (rotation.throwback_order). Either
        #        section short → the other takes its slots ──────────────────────
        throwback = []
        if tb_on:
            try:
                tb_order = rotation.throwback_order(lib, {tid for tid, _ in liked} | picker.ids, cfg=rot_cfg)
                throwback = picker.fill(_fetch_track_metadata(tb_order),
                                        THROWBACK_COUNT + max(0, core_n - len(core)) - len(reserved),
                                        section_cap=int(rot_cfg["per_artist"]), source="throwback", counts=tb_counts)
            except Exception as e:  # never cost the refresh: current favourites take the slots
                print(f"⚠️  throwbacks unavailable ({type(e).__name__}: {e})", file=sys.stderr)
                tb_order, throwback = [], []
            throwback = reserved + throwback
            if len(throwback) < THROWBACK_COUNT:
                core += picker.fill(core_order, THROWBACK_COUNT - len(throwback), source="core", counts=core_counts)
        unreached = rotation.unreached_pick_ids(cfg=rot_cfg) if rot_on and use_llm and use_signals else set()

        # ── 2. Candidate pools (filtered at ingestion) ──────────────────────
        disc_cands = _pick_discoveries(top_artists, disc_n, blocked, token,
                                       heard_ids, heard_sigs, artist_data, dry_run) if liked and disc_n > 0 else []
        llm_cands, enc_cands, enc_slots, mf_slots, llm_status = [], [], 0, 0, {}
        if use_llm:
            sup = _llm_candidates(heard_ids, heard_sigs, skipped, {tid for tid, _ in liked}, unreached)
            llm_cands, wild_cands, enc_cands = sup["picks"], sup["releases"], sup["encores"]
            enc_slots, mf_slots, llm_status = sup["encore_slots"], sup["more_from_slots"], sup["status"]
        else:
            wild_cands = _pick_wildcards(top_artists, token, heard_ids, heard_sigs,
                                         artist_data, dry_run, skipped) if liked else []

        # ── 3. Wildcards before discovery in cap accounting (they are scarce —
        #       appended last they always lost the combined per-artist cap) ───
        if use_llm:
            # new_artists: one song per new artist across wildcard + llm
            wildcard = picker.fill(wild_cands, min(WILDCARD_COUNT, WILDCARD_COUNT + LLM_COUNT - len(more)),
                                   section_cap=1, source="wildcard", counts=new_artists)
            over = max(0, len(more) + len(wildcard) - WILDCARD_COUNT)    # from DeepSeek's slots
            # Encores (finished DeepSeek songs coming back) take up to encore_slots of
            # the llm slots; their artist may also get a new pick (a liked new artist).
            encore = picker.fill(enc_cands, min(enc_slots, LLM_COUNT - over), section_cap=1, source="encore",
                                 counts=enc_counts)
            # At most more_from_max_slots go to more songs by artists already finished;
            # the rest are artists the listener has never heard (interleaved for the layout).
            n_slots = LLM_COUNT - len(encore) - over
            llm_mf = picker.fill([c for c in llm_cands if c.get("_more_from")], min(mf_slots, n_slots),
                                 section_cap=1, source="llm", counts=new_artists)
            llm_new = picker.fill([c for c in llm_cands if not c.get("_more_from")], n_slots - len(llm_mf),
                                  section_cap=1, source="llm", counts=new_artists)
            llm = _spread(llm_new, llm_mf)
            # v2.30: encores stay within encore_slots — a short night goes to releases, then favourites
            short = LLM_COUNT - len(encore) - len(llm) - over
            if short > 0:                                # v2.28: more new releases / scouted songs
                wildcard += picker.fill(wild_cands, short, section_cap=1, source="wildcard", counts=new_artists)
            wildcard = more + wildcard
        else:
            wildcard = picker.fill(wild_cands, WILDCARD_COUNT, source="wildcard")
            encore, llm = [], []
        discovery = picker.fill(disc_cands, disc_n, source="discovery")

        pool = core + throwback + discovery + wildcard + encore + llm

    # ── 4. Fallback fill: liked → loved library (v2.26 rotation order) →
    #       last known liked (90 d) → neutral → leftover discovery/wildcard ──
    if len(pool) < TARGET_SIZE:
        need = TARGET_SIZE - len(pool)
        liked_meta = _fetch_track_metadata([tid for tid, _ in liked if tid not in picker.ids])
        pool += picker.fill(liked_meta, need, section_cap=None, source="fallback")
    # v2.28: a new-song shortfall is topped up with recent (90-day) favourites before
    # throwbacks — throwbacks were skipped 39% vs favourites 7% (2–9 Dec 2026).
    if len(pool) < TARGET_SIZE and not inactive:
        pool, hist_ids, history_filled = _history_fill(pool, picker, hist_ids, history_filled)
    if len(pool) < TARGET_SIZE and rot_on and lib:
        if inactive:                # away mode: the rotation tops up the last known favourites
            try:
                tb_order = rotation.throwback_order(lib, {tid for tid, _ in liked} | picker.ids, cfg=rot_cfg)
            except Exception as e:
                print(f"⚠️  throwbacks unavailable ({type(e).__name__}: {e})", file=sys.stderr)
                tb_order = []
        need = TARGET_SIZE - len(pool)
        added = picker.fill(_fetch_track_metadata([t for t in tb_order if t not in picker.ids]), need,
                            section_cap=None, source="throwback")
        pool += added
        history_filled += len(added)
    if len(pool) < TARGET_SIZE and inactive:
        pool, hist_ids, history_filled = _history_fill(pool, picker, hist_ids, history_filled)
    if len(pool) < TARGET_SIZE:
        need = TARGET_SIZE - len(pool)
        neutral_meta = _fetch_track_metadata([tid for tid, _ in neutral if tid not in picker.ids])
        pool += picker.fill(neutral_meta, need, section_cap=None, source="fallback")
    if len(pool) < TARGET_SIZE:
        need = TARGET_SIZE - len(pool)
        pool += picker.fill(disc_cands + wild_cands + llm_cands, need, section_cap=None, source="fallback")

    # ── 5. Still short with a cooldown active: let cooled-down tracks back,
    #       oldest skip first. Demoted tracks and anything the sampler saw
    #       skipped in the last 24h stay out — a short playlist beats those. ──
    if len(pool) < TARGET_SIZE and cool and skip_signals.load_config()["cooldown"].get("relax_on_underfill"):
        blocked_ids = set(cool["cooldown"]) | set(cool["demoted"])
        strict = set(cool["demoted"]) | set(cool["recent24h"])
        relaxable = [tid for _, tid in sorted((until, tid) for tid, until in cool["cooldown"].items()
                                              if tid not in strict)]
        for tid in relaxable:
            if len(pool) >= TARGET_SIZE:
                break
            blocked_ids.discard(tid)
            picker.cooldown = _cooldown_sets(blocked_ids)
            for cands in (_fetch_track_metadata([t for t, _ in liked if t not in picker.ids]),
                          _fetch_track_metadata([t for t in tb_order if t not in picker.ids]),
                          _fetch_track_metadata([t for t in hist_ids if t not in picker.ids]),
                          _fetch_track_metadata([t for t, _ in neutral if t not in picker.ids]),
                          disc_cands + wild_cands + llm_cands):
                if len(pool) >= TARGET_SIZE:
                    break
                pool += picker.fill(cands, TARGET_SIZE - len(pool), section_cap=None, source="fallback")

    if len(pool) < TARGET_SIZE:
        # stderr, not stdout: the refresh wrapper's stdout is the Discord message.
        print(f"⚠️  Only {len(pool)} tracks composed (target: {TARGET_SIZE})", file=sys.stderr)

    pool = pool[:TARGET_SIZE]
    global _SPARES, _NOTE_STATUS
    _SPARES = {"core": (picker, lambda: _pick_core_favorites(liked), MAX_PER_ARTIST, core_counts),
               "throwback": (picker, lambda: _fetch_track_metadata(tb_order), int(rot_cfg["per_artist"]), tb_counts)}
    if use_llm and not inactive:
        _SPARES.update(llm=(picker, lambda: llm_cands, 1, new_artists),
                       wildcard=(picker, lambda: wild_cands, 1, new_artists),
                       artist=(picker, lambda: artist_cands, 1, new_artists),
                       encore=(picker, lambda: enc_cands, 1, enc_counts))
    elif not inactive:
        _SPARES.update(discovery=(picker, lambda: disc_cands, MAX_PER_ARTIST, None),
                       wildcard=(picker, lambda: wild_cands, MAX_PER_ARTIST, None))
    rot_info = {"rotation": rot_on, "core": sum(1 for t in pool if t.get("source") == "core"),
                "throwback": sum(1 for t in pool if t.get("source") == "throwback"),
                "throwback_pool": len(tb_order), "loved": len(rotation.loved_ids(lib, rot_cfg)) if rot_on else 0,
                "due": len(due), "reserved": [t["track_id"] for t in reserved],
                "retired": len(retired), "unreached_dropped": len(unreached) if not inactive else 0}
    if inactive:
        LAST_INFO = {"inactive": True, "favourites": len(core), "fav_pool": len(liked),
                     "history_fill": history_filled, "layout": NEW_MUSIC_LAYOUT, "note": None}
    elif use_llm:
        _NOTE_STATUS = llm_status
        LAST_INFO = {"llm": len(llm), "more_from": sum(1 for t in llm if t.get("_more_from")),
                     "encore": len(encore), "llm_target": LLM_COUNT, "wildcard": len(wildcard),
                     "wildcard_target": WILDCARD_COUNT, "llm_pool": len(llm_cands), "encore_pool": len(enc_cands),
                     "scouted": sum(1 for t in wildcard if t.get("origin") == "scout"),
                     "levers": dict(LEVERS), "throwback_target": THROWBACK_COUNT, "front_window": FRONT_WINDOW,
                     "release_pool": len(wild_cands), "batch_status": llm_status.get("status"),
                     "artist_songs": len(more), "artist_pool": len(artist_cands),
                     "batch_age_h": llm_status.get("age_h"), "layout": NEW_MUSIC_LAYOUT,
                     "note": _llm_note(len(llm), len(wildcard), llm_status, len(encore), len(more))}
    LAST_INFO.update(rot_info)
    return _apply_layout(pool, inactive=inactive, use_llm=use_llm)


def _apply_layout(pool: list[dict], inactive: bool = False, use_llm: bool = False) -> list[dict]:
    """Order the final pool: favourites and new songs, mix or block layout.

    Favourites are ``core`` tracks, anything the fallback fill supplied
    (``fallback``) **and** v2.26 ``throwback`` songs, which are interleaved with
    the others (appended, they would sit at the end, which an in-order listener
    rarely reaches). Right after a listening break the scoring window is thin, so
    the core section can be empty and every favourite arrives as ``fallback``;
    counting only ``core`` as a favourite collapsed the mix layout into a block
    of new songs at the top, which a listener resuming mid-playlist never
    reaches (22 Nov: 12 DeepSeek picks at positions 1–12, zero played).
    """
    new_src = ("encore", "llm", "wildcard")
    if inactive:
        favs = [t for t in pool if t.get("source") == "core"]
        rest = [t for t in pool if t.get("source") != "core"]
        if NEW_MUSIC_LAYOUT in ("mix", "front"):   # away mode has no new songs: front = mix
            return favs[:MIX_LEAD_CORE] + _spread(favs[MIX_LEAD_CORE:], rest, lead_extra=True)
        return favs + rest
    if not use_llm:
        tb = [t for t in pool if t.get("source") == "throwback"]
        if not tb:
            return pool             # exact v2.25.1 order
        return (_spread([t for t in pool if t.get("source") == "core"], tb)
                + [t for t in pool if t.get("source") not in ("core", "throwback")])
    fav_src = ("core", "fallback", "throwback")
    favs = _spread([t for t in pool if t.get("source") in ("core", "fallback")],
                   [t for t in pool if t.get("source") == "throwback"])
    rest = [t for t in pool if t.get("source") not in fav_src + new_src]
    if NEW_MUSIC_LAYOUT not in ("mix", "front"):
        return (favs + [t for t in pool if t.get("source") in ("encore", "llm")]
                + [t for t in pool if t.get("source") == "wildcard"] + rest)
    # Positions 1–MIX_LEAD_CORE favourites, then every new song (DeepSeek picks
    # with the new releases spread through them, then any fallback fill) spread
    # evenly through the remaining favourites. A pure reorder: playlist_version
    # stores the final order, so skip inference holds.
    new = _spread([t for t in pool if t.get("source") in ("encore", "llm")],   # encores first
                  [t for t in pool if t.get("source") == "wildcard"])
    if NEW_MUSIC_LAYOUT == "front":
        return _front_layout(favs, _strongest_first(pool), rest)
    return favs[:MIX_LEAD_CORE] + _spread(favs[MIX_LEAD_CORE:], new + rest, lead_extra=True)


_TIER_RANK = {"rookie": 0, "midsize": 1, None: 1, "major": 2}


def _strongest_first(pool: list[dict]) -> list[dict]:
    """The new songs, most likely to be finished first (v2.28): encores (finished
    before), then DeepSeek picks — more songs by finished artists, then by tier
    (rookie picks were finished most: 34–40% skipped vs midsize 46–53%, Oct–Nov
    2026) — with the new releases / scouted songs spread through them."""
    enc = [t for t in pool if t.get("source") == "encore"]
    picks = sorted((t for t in pool if t.get("source") == "llm"),
                   key=lambda t: (0 if t.get("_more_from") else 1, _TIER_RANK.get(t.get("tier"), 1)))
    return enc + _spread(picks, [t for t in pool if t.get("source") == "wildcard"])


def _front_layout(favs: list[dict], new: list[dict], rest: list[dict]) -> list[dict]:
    """Positions 1–FRONT_LEAD favourites; then one new song + FRONT_SPACING
    favourites while inside FRONT_WINDOW; new songs left over (and `rest`) are
    spread through the remaining favourites. 2–9 Dec 2026: positions 5–20 were
    reached on 86–100% of listening days, 35–40 on 14%; new songs were skipped
    26–30% as tracks 1–3 of a session vs 45–73% from track 9 on."""
    lead = max(0, FRONT_LEAD)
    out, fi, ni = list(favs[:lead]), lead, 0
    while ni < len(new) and len(out) < FRONT_WINDOW:
        out.append(new[ni])
        ni += 1
        for _ in range(max(0, FRONT_SPACING)):
            if fi < len(favs) and len(out) < FRONT_WINDOW:
                out.append(favs[fi])
                fi += 1
    return out + _spread(favs[fi:], new[ni:] + rest)


def _pick_core_favorites(liked: list[tuple[str, float]]) -> list[dict]:
    """
    All liked tracks (with metadata) in weighted-random order, weight = affinity.
    Re-sampled each run (spec §6: "actually changes day-to-day"); the picker takes
    the first CORE_COUNT that pass the guardrails. (Replaces a cumulative-weight
    loop that, on hitting an already-picked track, fell through to the NEXT index
    instead of redrawing — over-picking whatever sat after a heavy track.)
    """
    if not liked:
        return []
    ordered = _weighted_order([tid for tid, _ in liked], [s for _, s in liked])
    return _fetch_track_metadata(ordered)


def _fetch_track_metadata(track_ids: list[str]) -> list[dict]:
    """Rebuild track dicts (name/artists/duration/album) for track IDs from track_cache, in order."""
    if not track_ids:
        return []
    cached = db.get_cached_tracks(track_ids)
    result = []
    for tid in track_ids:
        c = cached.get(tid)
        if not c:
            continue
        result.append({
            "track_id":     tid,
            "name":         c.get("name") or "",
            "artist_names": [],   # track_cache stores no artist names
            "artist_ids":   c.get("artist_ids", []),
            "duration_ms":  c.get("duration_ms", 0),
            "album_name":   c.get("album_name") or "",
            "uri":          f"spotify:track:{tid}",
            "source":       "core",
        })
    return result


def _candidate(track: dict, album_name: str, source: str, fallback_artist: str = "") -> dict | None:
    """Normalize a (slim) API track into a composer track dict; None if it has no ID."""
    uri = track.get("uri", "") or ""
    tid = track.get("id") or (uri.split(":")[-1] if uri else "")
    if not tid:
        return None
    artists = track.get("artists") or []
    artist_ids = [a.get("id") for a in artists if a.get("id")] or ([fallback_artist] if fallback_artist else [])
    return {
        "track_id":     tid,
        "name":         track.get("name") or "",
        "artist_ids":   artist_ids,
        "artist_names": [a.get("name", "") for a in artists],
        "duration_ms":  track.get("duration_ms", 0),
        "album_name":   album_name or "",
        "uri":          uri or f"spotify:track:{tid}",
        "is_playable":  track.get("is_playable"),
        "restrictions": track.get("restrictions"),
        "source":       source,
    }


def _is_heard(t: dict, heard_ids: set[str], heard_sigs: set) -> bool:
    """Heard by track ID, or the same song (name + artists) under another release ID."""
    if t["track_id"] in heard_ids:
        return True
    sig = _track_sig(t)
    return sig is not None and sig in heard_sigs


def _pick_discoveries(
    top_artists: list[tuple[str, float]],
    count: int,
    blocked: set[str],
    token: str,
    heard_ids: set[str],
    heard_sigs: set,
    artist_data: dict,
    dry_run: bool = False,
) -> list[dict]:
    """
    Artist-graph discovery candidates (spec §6.2; replaces /v1/recommendations),
    returned in weighted-random order (weight = artist affinity) for the picker.

    For each top artist (by aggregated liked-track affinity):
      a. _fetch_artist_top_tracks() — up to 10 tracks from the 5 newest releases
      b. tracks of the artist's first 5 cached albums (artist_cache albums[].tracks,
         live fetch only for rows cached before tracks were stored)
    Filtered at ingestion: already-heard tracks (ID or same-song signature),
    blocklist, unplayable, and every output guardrail — so the sample is drawn
    only from tracks that can actually ship. Stops once count*5 candidates exist.
    """
    market = client.get_user_market(token)
    candidates: list[dict] = []
    weights: list[float] = []
    seen: set[str] = set()

    def _consider(c: dict | None, weight: float):
        if not c or c["track_id"] in seen:
            return
        seen.add(c["track_id"])
        if _is_heard(c, heard_ids, heard_sigs) or not _passes_output_filters(c, blocked):
            return
        candidates.append(c)
        weights.append(weight)

    for artist_id, artist_score in top_artists:
        data = _get_artist_data(artist_id, market, token, artist_data, dry_run)
        for track in (data.get("top_tracks") or [])[:10]:
            _consider(_candidate(track, track.get("album_name", ""), "discovery", artist_id), artist_score)
        for album in (data.get("albums") or [])[:5]:
            album_id = album.get("album_id")
            if not album_id:
                continue
            tracks = _album_tracks(album, market, token)
            for track in tracks:
                _consider(_candidate(track, album.get("name", ""), "discovery", artist_id), artist_score)
        if len(candidates) >= count * 5:
            break  # enough candidates

    return _weighted_order(candidates, weights)


def _aggregate_artist_affinity(liked: list[tuple[str, float]]) -> dict[str, float]:
    """
    Aggregate track affinity scores by artist.
    For each liked track, distribute its affinity equally across its artists.
    Returns {artist_id: aggregated_affinity}.
    """
    artist_scores: dict[str, float] = {}
    cached = db.get_cached_tracks([tid for tid, _ in liked])
    for tid, score in liked:
        c = cached.get(tid, {})
        artist_ids = c.get("artist_ids", [])
        if not artist_ids:
            continue
        share = score / len(artist_ids)
        for aid in artist_ids:
            artist_scores[aid] = artist_scores.get(aid, 0.0) + share
    return artist_scores


def _get_heard_track_ids() -> set[str]:
    """Return all track_ids that exist in play_events (user has heard them)."""
    with db.get_conn() as conn:
        rows = conn.execute("SELECT DISTINCT track_id FROM play_events").fetchall()
    return {r[0] for r in rows}


def _parse_release_ms(release_date: str) -> float:
    """Parse a Spotify release_date string ('YYYY', 'YYYY-MM', 'YYYY-MM-DD') to unix ms."""
    try:
        if len(release_date) == 4:
            return datetime(int(release_date[:4]), 1, 1).timestamp() * 1000
        elif len(release_date) == 7:
            y, m = release_date.split("-")
            return datetime(int(y), int(m), 1).timestamp() * 1000
        else:
            return datetime.fromisoformat(release_date).timestamp() * 1000
    except Exception:
        return 0.0


def _slim_track(t: dict) -> dict:
    """Keep only the fields the composer reads — album-track payloads are cached
    in artist_cache, so full API objects would bloat the DB."""
    return {
        "id":           t.get("id"),
        "uri":          t.get("uri"),
        "name":         t.get("name"),
        "duration_ms":  t.get("duration_ms"),
        "artists":      [{"id": a.get("id"), "name": a.get("name")} for a in (t.get("artists") or [])],
        "is_playable":  t.get("is_playable"),
        "restrictions": t.get("restrictions"),
    }


def _get_artist_data(artist_id: str, market: str, token: str, memo: dict, dry_run: bool) -> dict:
    """
    Artist graph data (top_tracks + albums) for one artist: per-run memo →
    fresh artist_cache row → live fetch. A live fetch is cached only when it was
    complete (albums call + every top-tracks album fetch succeeded); otherwise
    (rate limit / deadline) the last good row is reused even if stale and nothing
    is overwritten — a failed refetch used to replace good data with an empty /
    partial row for the next TTL. With no stale row, the partial data is used
    for this run only.
    """
    if artist_id in memo:
        return memo[artist_id]
    fresh = db.get_cached_artists([artist_id]).get(artist_id)
    if fresh and (fresh.get("top_tracks") or fresh.get("albums")):
        memo[artist_id] = fresh
        return fresh
    top_tracks, albums, name, ok = _fetch_artist_graph(artist_id, market, token)
    data = {
        "artist_id": artist_id, "name": name, "top_tracks": top_tracks, "albums": albums,
        "cached_at": int(datetime.now(timezone.utc).timestamp() * 1000),
    }
    if ok and (top_tracks or albums):
        if not dry_run:
            db.upsert_artist_cache([data])
    else:
        stale = db.get_cached_artists([artist_id], include_stale=True).get(artist_id)
        if stale and (stale.get("top_tracks") or stale.get("albums")):
            data = stale
    memo[artist_id] = data
    return data


def _fetch_artist_top_tracks(artist_id: str, market: str, token: str) -> tuple[list[dict], bool]:
    """
    Fetch up to 10 representative tracks for an artist using the Feb 2026 approach.
    Replaces the removed GET /v1/artists/{id}/top-tracks endpoint.

    Algorithm:
      1. GET /v1/artists/{id}/albums?include_groups=album,single&market={market}&limit=10
         → sort by release_date desc (newest first), pick top 5
      2. For each album: GET /v1/albums/{id}/tracks?market={market}&limit=50
         → filter to tracks where artist_id appears in track.artists[]
      3. Dedupe by track_id across albums (keep first occurrence)
      4. Filter out tracks with duration_ms < 60000 (interludes/intros)
      5. Return (first 10 tracks as slim track dicts (+ album_name), complete) —
         complete=False if the albums call or any album-tracks call failed, so the
         caller doesn't cache a partial/empty list over a good row
    Both GETs are memoized per run in client.api, so the albums list and album
    tracks shared with _fetch_artist_graph are fetched once.
    """
    resp = client.get(
        f"artists/{artist_id}/albums"
        f"?include_groups=album,single"
        f"&market={market}"
        f"&limit=10",
        token=token
    )
    if "error" in resp:
        return [], False
    items = resp.get("items", []) or []

    sorted_albums = sorted(items, key=lambda a: _parse_release_ms(a.get("release_date", "")), reverse=True)
    top_5_albums = sorted_albums[:5]

    seen_ids: set[str] = set()
    result: list[dict] = []
    complete = True

    for album in top_5_albums:
        album_id = album.get("id")
        if not album_id:
            continue
        tracks = _fetch_album_tracks(album_id, market, token)
        if tracks is None:
            complete = False
            continue
        for track in tracks:
            # Filter: artist must appear in track.artists[]
            if not any(a.get("id") == artist_id for a in track.get("artists", [])):
                continue
            uri = track.get("uri", "") or ""
            tid = uri.split(":")[-1] if uri else ""
            if not tid or tid in seen_ids:
                continue
            # Filter: skip interludes/intros < 60s
            duration_ms = track.get("duration_ms") or 0
            if 0 < duration_ms < 60000:
                continue
            seen_ids.add(tid)
            # Raw /albums/{id}/tracks items carry no album field — stamp the name
            # so the output-only album-name exclusion rule can see it.
            result.append({**track, "album_name": album.get("name", "")})
            if len(result) >= 10:
                return result, complete

    return result, complete


def _fetch_artist_graph(artist_id: str, market: str, token: str) -> tuple[list[dict], list[dict], str, bool]:
    """
    Fetch an artist's representative tracks and albums.
    Returns (top_track_dicts, albums_list, artist_name, albums_ok).
    - top_track_dicts: output of _fetch_artist_top_tracks (up to 10 slim track dicts)
    - albums_list: [{album_id, name, release_date, tracks?}] — `tracks` (slim) is
      pre-fetched for the first 5 albums (discovery source b) and every album in
      the wildcard release window, so warm runs make no album-track calls
    - artist_name: first album's primary artist name ("" if the albums call failed)
    - ok: False if the albums call or any top-tracks album fetch failed (caller
      must not cache the result — it would overwrite a good row with partial data)
    """
    artist_name = ""
    albums_list: list[dict] = []

    albums_resp = client.get(
        f"artists/{artist_id}/albums"
        f"?include_groups=album,single"
        f"&market={market}"
        f"&limit=10",
        token=token
    )
    albums_ok = "error" not in albums_resp
    if albums_ok:
        for album in (albums_resp.get("items", []) or []):
            if album.get("artists") and not artist_name:
                artist_name = album["artists"][0].get("name", "")
            aid = album.get("id")
            if aid:
                albums_list.append({
                    "album_id": aid,
                    "name": album.get("name", ""),
                    "release_date": album.get("release_date", ""),
                })

        now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
        cutoff_ms = now_ms - WILDCARD_WINDOW_DAYS * 86400 * 1000
        for i, album_dict in enumerate(albums_list):
            if i < 5 or _parse_release_ms(album_dict.get("release_date", "")) >= cutoff_ms:
                tracks = _fetch_album_tracks(album_dict["album_id"], market, token)
                if tracks is not None:
                    album_dict["tracks"] = tracks

    top_track_dicts, top_ok = _fetch_artist_top_tracks(artist_id, market, token)

    return top_track_dicts, albums_list, artist_name, albums_ok and top_ok


def _fetch_album_tracks(album_id: str, market: str, token: str) -> list[dict] | None:
    """Tracks of one album as slim dicts, or None on error (so callers can tell
    "fetched, empty" from "failed" and only cache a real result). Retries/backoff
    and the per-run memo live in client.api — no second retry loop here (it used
    to multiply a timeout into 18 attempts per album)."""
    resp = client.get(f"albums/{album_id}/tracks?market={market}&limit=50", token=token)
    if "error" in resp:
        return None
    return [_slim_track(t) for t in (resp.get("items", []) or [])[:50]]


def _album_tracks(album: dict, market: str, token: str) -> list[dict]:
    """An artist_cache album's tracks: the cached list if non-empty, else a live
    fetch (rows cached before tracks were stored, a failed prefetch, or an empty
    list written by pre-2.17 code on error). Memoized per run in client.api."""
    if album.get("tracks"):
        return album["tracks"]
    return _fetch_album_tracks(album["album_id"], market, token) or []


def _pick_wildcards(
    top_artists: list[tuple[str, float]],
    token: str,
    heard_ids: set[str],
    heard_sigs: set,
    artist_data: dict,
    dry_run: bool = False,
    skipped: set[str] | None = None,
) -> list[dict]:
    """
    Wildcard candidates: tracks from releases in the last WILDCARD_WINDOW_DAYS by
    the top TOP_ARTISTS_N liked artists. Every track of each new release is a
    candidate (not just the first 2); unheard tracks come first (shuffled), then
    heard ones — so a wildcard is a genuinely new track whenever one exists.
    The picker applies guardrails/caps and takes WILDCARD_COUNT.
    """
    market = client.get_user_market(token)
    cutoff_ms = int(datetime.now(timezone.utc).timestamp() * 1000) - WILDCARD_WINDOW_DAYS * 86400 * 1000

    unheard: list[dict] = []
    heard: list[dict] = []
    seen: set[str] = set()
    for artist_id, _ in top_artists:
        data = _get_artist_data(artist_id, market, token, artist_data, dry_run)
        for album in data.get("albums") or []:
            if _parse_release_ms(album.get("release_date", "")) < cutoff_ms:
                continue  # outside the new-release window (or unparseable date)
            album_id = album.get("album_id")
            if not album_id:
                continue
            tracks = _album_tracks(album, market, token)
            for track in tracks:
                c = _candidate(track, album.get("name", ""), "wildcard", artist_id)
                if not c or c["track_id"] in seen or _is_unplayable(c):
                    continue
                if skipped and c["track_id"] in skipped:
                    continue     # skip signals on: a skipped new release is not re-offered
                seen.add(c["track_id"])
                (heard if _is_heard(c, heard_ids, heard_sigs) else unheard).append(c)

    random.shuffle(unheard)
    random.shuffle(heard)
    return unheard + heard


if __name__ == "__main__":
    import scorer as sc
    scores, _ = sc.compute_affinity()
    liked  = sc.get_liked_tracks(scores)
    print(f"Liked tracks: {len(liked)}")
    print(f"Composing playlist...")
    playlist = compose_playlist(scores, dry_run=True)
    for i, t in enumerate(playlist, 1):
        print(f"  {i:2}. [{t['source']:8}] {t['name'][:40]} — {', '.join(t['artist_names'][:2])}")