# New-song supply, front layout and the auto-tuner (v2.28, 2026-12-10)

## Why
The user reported (12-10): "since 3 Dec the skip % has been high (87.5%) and I listen to fewer than 3
DeepSeek songs a day". An offline analysis on a DB snapshot (the report's own `day_outcomes`
counting) found:

- **The supply had collapsed, not the listening.**
  - New songs per playlist: 14.3 a day in October → 3.4 on 2–9 Dec. Wildcards: 0 since ≥ 1 Nov.
  - Usable DeepSeek picks per night: 11–15 → 1–5.
  - Listening per day fell only from 129 to 83 minutes (tracks reached 30 → 25). With October's supply,
    December's listening would still have reached ~7 new songs a day; it reached 1.7.
- **Causes:**
  1. DeepSeek re-named artists from earlier batches: 49% of picks (Oct) → 87% (Nov) → 95% (Dec). Its
     2024-cutoff knowledge of the narrow lane (upbeat, female-led, lesser-known K-pop, never-heard
     artists) was exhausted.
  2. The prompt's LIBRARY_ARTISTS covers 14 days (v2.21), while the filter rejects every artist ever
     heard (346). 98% of December's known-artist rejections were absent from the prompt.
  3. Wildcards came only from DeepSeek's similar artists, which were mostly known by then.
  4. The never-reached rule dropped picks placed beyond where listening stopped.
  5. The `known_artist_share` warning reached only the discovery job's local log.
- **The "87.5%" was 7 of 8 songs.** Since launch the skip share is 45% (benchmark 74%). New-song skips
  by month: Oct 40% → Nov 52% → Dec 90% (9/10). By tier: rookie 34–40% < midsize 46–53%.
- **Throwbacks were skipped 39% (16/41), favourites 7%**, and throwbacks filled the empty new-song
  slots (17 in one playlist).
- **Position matters.** New songs (and throwbacks) were skipped more later in a listening session:
  new songs 26–30% as tracks 1–3 vs 45–73% from track 9 on, while favourites stayed flat. Positions
  5–20 were reached on 86–100% of December listening days, positions 35–40 on 14%.

User decisions (12-10): both supply fixes, throwbacks 10 → 6, front-load, build the auto-tuner (shadow
first).

## Supply
- **Wider "new"**
  - `more_from_max_slots` 3 → 6.
  - **Liked artists' new releases:** primary artists with ≥ `liked_min_full_plays` (3) full plays in
    `liked_artist_days` (90), profiled plays only (`llm_discovery.liked_artists_ranked`).
    - They skip the 60-day known-artist cool-off (`release_blocked_artist`).
    - The top `liked_release_max` (20) are scanned right after the positive artists
      (`new_release_artists_max` 60 → 80; cached for 72 h, so most are free).
- **ALREADY_HEARD_ARTISTS**
  - Artists DeepSeek named before (picks and similar artists) that the listener now knows (positive
    artists excluded), newest first, capped at `known_suggested_max` (150).
  - It is a COUNT bound, so the prompt still cannot grow with the history (the intent of the
    user's 14-day rule); the 14-day lists are unchanged.
  - When `prompt_chars_max` bites, the longest of DO_NOT_SUGGEST / LIBRARY_ARTISTS / ALREADY_HEARD loses its
    oldest name first (none below 20).
  - Preview (12-10): 136 names, 10.2k prompt chars.
- **Songs by artists you finish** (2.33.0, `finished_artists` / `artist_songs`, nightly before the release
  scan; 0 tokens). User, 2026-12-30: in place of the fan playlists.
  - **Who:** primary artists with ≥ 10 finished plays of ≥ 2 different songs, ≥ 90% of finished + skipped
    plays finished, over 90 days of all profiled listening. Blocklisted songs don't count. The 31 artists the
    user approved by name (`artist_approved`) need only 80% (they were 85–95%+ that day).
  - **What:** unheard songs from their singles / albums (10 newest of each), one per release, title track
    first; primary artist only; 2018+, no J-pop / version / slow-word / soundtrack titles. **No tempo
    check** (no audio features), so slower songs can get through.
  - **Calls:** ≤ 30 a night, spread over artists; release lists kept 14 days (`artist_catalogue`), track
    lists for good. Covering everyone takes several nights. Stored as `llm_pick` kind `artist`.
  - **Playlist:** ≤ 5 a day, one per artist, picked before the favourites (artist cap), longest-waiting
    artist first. Source `wildcard` with "more from", so the post lists them under *More from artists you
    finished*; new releases keep their wildcard slots, the overflow comes from DeepSeek's.
  - A quick skip counts even when the song never reached `track_cache`; wrap-around replay skips don't.
  - A failure here is recorded in `detail.artist_songs`, never a `partial` batch (its retry pays DeepSeek).
  - A song whose main artist has finished recommended songs is no longer rejected as `known_artist`
    because of a featured guest.
- **Fan-playlist scout** (`scout_find_playlists` / `scout_new_songs`, nightly BEFORE the release scan —
  that scan runs until ~30 s are left; 0 tokens)
  - **OFF since 2.32.0** (`scout_enabled: false`, user, 2026-12-30): skipped 61% over 10–30 Dec, 93% over
    26–30 Dec. Off also keeps stored finds out of the playlist. The rest of this entry applies when on.
  - **Finding playlists:** 2 guarded `search?type=playlist` calls a night, rotating through
    `scout_queries`. A playlist is kept when its name has a girl-group word and none of the excluded
    words (boy / male / bg / mixed / ballad / chill / OST / jpop …) — **whole-word** matching for ASCII
    words, so "gg" doesn't match "Biggest" and "male" doesn't match "female" — it has ≥ 20 items, and its
    owner is not `spotify` (editorial playlists are unreadable). Kept playlists go in `scout_playlist`.
  - **Reading them:** 3 playlists a night (never-read first, then by yield per read; re-read after 7 days;
    a playlist with nothing after 3 reads retires; one cut off before its first page stays unread), 4 × 50 items via
    `playlists/{id}/items?market=…`. Region-blanked items are skipped. Playlist reads are not catalogue
    calls, but every read is paced at `search_gap_s`.
  - **What it keeps:** songs released ≥ `scout_min_release` (2025-01-01) by an artist never heard,
    with every `_reject_reason` guard (heard / J-pop / version / output filters / one per artist).
    `MAJOR_BSIDES_ONLY` acts are skipped (a playlist can't tell b-sides), and so are titles / albums with
    slow or OST markers (ballad, acoustic, piano, OST …).
  - **Taste caveat (independent review, 12-10):** scout songs and liked artists' new releases have NO
    tempo or vocal label (no audio features since Feb 2026; DeepSeek doesn't know 2025+ songs). The
    playlist name (girl groups) and the title filter are the only screens, so a slow b-side can slip
    through; the skip feedback (report + tuner) judges them. Labelling them would need DeepSeek tokens:
    ask the user first.
  - **Storage:** the songs are stored as `new_release` rows (`track.origin = 'scout'`, taste-gated:
    the playlist name carries "female-led"; tempo is unknown, so feedback judges them). They rank
    after the real releases. Composer window: `scout_min_release`, not 30 days.
  - **Preview (12-10, live Spotify, DB copy):** 13 lane playlists found, 390 items read, 22 usable.
    The playlist went from 2 to 16 new songs.
- **Composer:** empty DeepSeek slots are filled with more wildcards before any favourite.
  - v2.30: repeats (encores) never exceed `encore_slots`. Only first listens (`llm` + `wildcard`)
    count as new, in the run-log note, the tuner and the report.
  - The fallback order is now liked → **90-day likes → loved library** → neutral → leftovers. Away
    mode keeps the old order.
- **Never-reached rule** (`rotation.unreached_pick_ids`): a pick counts as missed only at or before the
  deepest position reached that day.
- **Report:** a "New-song supply" line every night: new songs (and repeats) in today's playlist, last night's usable
  picks (+ known-artist share), releases, scouted.

## Front layout (`playlist.new_music_layout: front`, `playlist.front_layout`)
- **Lead:** positions 1–`lead` (2) are favourites.
- **The window:** one new song + `spacing` (1) favourites, up to `window` (22); new songs left over are
  spread through the rest.
- **Order of the new songs (strongest first):** encores → "more from" picks → rookie → midsize / none →
  major, with the wildcards spread through the picks.
- **Rollback:** `mix` (the v2.19 even spread) or `block`. Away mode treats `front` like `mix`.

## Auto-tuner (`src/tuner.py`, config `tuner`)
Run by the 23:30 report wrapper after the signal rebuild. DB only. Each night it computes:

- per listening day, finished / skipped for new (`llm` + `wildcard`) / throwback / favourite / encore,
  plus the deepest position reached and the new songs in the playlist (`day_records`);
- the supply (`supply()`).

Then it moves **at most one lever** a night:

| Lever | Bounds | Moves when |
|---|---|---|
| `new` (picks + wildcards) | 8–16, step 2 | 95% Wilson range of the new-song skip share entirely > `skip_high` 0.50 → −2; entirely < `skip_low` 0.30 and supply allows (no favourite in a new slot: `avg_filled`, repeats included) → +2 |
| `spacing` | 1–2 | new still too high at its minimum → +1 |
| `throwback` | 2–10, step 2 | range > 0.25 → −2; < 0.10 → +2 |
| `front_window` | 14–30, ≤ 4 a night | the position reached on 70% of listening days (plays FROM the playlist) differs from it by ≥ 3 |

**Guards against noise:**
- a section needs ≥ `min_judged` (12) verdicts;
- evidence counts only since that lever's last change and since `evidence_since` (2026-12-11: earlier
  listening was the starved old composition);
- a lever waits `cooldown_days` (5) listening days after a change — **a revert counts as a change**, and
  the evidence starts the day after;
- one step per night, even if the job runs twice;
- an override is dropped if its config value was edited after the step (the config edit wins);
- frozen with fewer than 5 listening days or while profiling is paused.

**Modes:**
- `shadow` (the default): log a proposal and report "🔧 Auto-tune (trial run, not applied): would set …".
- `auto`: store the lever in `tuner_state` (key `levers`); the composer applies it at the next refresh
  (`composer._apply_levers`, core absorbs the difference); the report and the 03:00 banner announce it.
- `off`.

Only the user switches the mode.

**Supply alarm:** fewer than `supply_alarm.new_in_playlist_min` (8) new songs (repeats not counted) per playlist over the last
3 versions raises "⚠️ Only N new songs …" — only if there was listening in the last 3 days (away mode has
no new songs by design). The tuner never fixes supply by itself.

**Commands** (from `src/`):
- `python3 tuner.py status`
- `python3 tuner.py run --dry` — the decision tonight's data would give
- `python3 tuner.py revert` — undo the newest applied step
- `python3 tuner.py reset` — the config values

**Tables:** `tuner_state`, `tuner_log`. **Tests:** `scripts/test_tuner_supply.py`.

## Rollback
| Change | Rollback |
|---|---|
| Composition | `composition.core` 14 / `throwback` 10 |
| Layout | `new_music_layout: mix` |
| Scout | `scout_enabled: false` |
| Songs by finished artists | `artist_songs_enabled: false` |
| Already-heard list | `known_suggested_max: 0` |
| Liked releases | `liked_release_max: 0` (the cool-off exemption also needs `liked_min_full_plays` very high) |
| More-from | `more_from_max_slots: 3` |
| Tuner | `tuner.mode: off` (and `python3 tuner.py reset`) |
