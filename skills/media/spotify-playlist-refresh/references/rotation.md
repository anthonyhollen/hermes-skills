# Favourites rotation (v2.26) — throwbacks, retirement, never-reached picks

Code: `spotify-refresh/src/rotation.py` (DB only), wired into `composer.compose_playlist`,
`scorer.update_blocklist` (`exempt=`) and `refresher`. Config: `config.yaml` →
`rotation` (read live) and `playlist.composition.throwback`. Tests:
`scripts/test_rotation.py`.

## Why (user 2026-12-01)

"Even after the 11-28 updates there is minimal change to the playlist. Historically
liked songs (e.g. LIKE THAT by BABYMONSTER) that I've never skipped were never
re-injected. Old songs that I liked should only stay hidden after I've skipped them
multiple times."

Root causes in v2.25.1 (code-derived):
1. **Favourites = the 7-day window only.** Liked = score ≥ 1.0 over 7 days with a
   7-day half-life. One full listen is worth < 1.0 by the next refresh (0.906 after a
   day), so a song needs ~2 full listens a week to stay a favourite — in practice it
   must already be on the playlist. Off the playlist → no plays → not a favourite
   within a week → never drawn again. (The window was cut from 30 to 7 days in June
   to drop avoided artists faster; `artist-avoidance-decay.md` recorded the cost.
   Skips are now measured directly by the sampler, so a short memory is no longer
   the only way to model avoidance.)
2. **Rich get richer.** Core is a weighted draw by affinity: daily plays reach ~5,
   light rotation ~1–2. Heavy songs win, get played, stay heavy; light ones lose a
   draw and decay out. The favourites converge on a fixed set.
3. **The 90-day "last known liked" list was a backstop, not a rotation**: only on
   underfill, always newest-liked first, forgets after 90 days.
4. **Two skips in one week could ban a loved song permanently** (affinity ≤ −1.0
   once its full plays aged out of the window), with no way back.

LIKE THAT (`7GDgpad2BQVuDUzaxHFakc`) was on the 09-30 playlist and played to the end
twice (09-29 evening, 09-30 morning — `scripts/fixtures/skip_2026_09_30.json`).

## Rules

**Loved library** — played to the end (≥ 90%) on ≥ `loved_min_days` (2) different
listening days (04:00→04:00 SGT), ever. Sources: `play_events` (never pruned)
plus sampler completions Spotify never recorded. A recorded play the sampler saw
is overridden only by a sampler **verdict**: full (`completed`, `early_exit` ≥ 90%)
or skip (`skip` / `skim` / `early_exit` < 90%); `stopped` / `lost` / `back` /
`pass` / `neutral` leave the recorded length in charge. A relinked track's sampler
evidence counts for both IDs (`_ids`). Verdicts are persisted in
`rotation_verdict` by the refresh, so loved status does not change when
`skip_signal` rows roll off after 90 days. Blocklisted / retired / filtered songs
are excluded by the picker.

**Composition** — 14 current favourites (`core`, 7-day window as before) + 10
`throwback` + 12 DeepSeek + 4 new releases. Either favourites section short → the
other takes its slots. Throwback order (`rotation.throwback_order`):
- **revivals first**: a song last served as a throwback, finished since, served
  ≥ `revival_after_days` (2) ago, with that full play ≤ `revival_window_days` (7)
  old — a second full listen in the week makes it a current favourite again;
- then **weighted random**: √min(full-listen days, `loved_cap_days` 16) ×
  min(idle days ÷ `idle_unit_days` 14, `idle_boost_max` 3); idle = since the later
  of last play / last served;
- **rest**: served, **heard** (any play after the serving) and not finished → out
  for `rest_days` (14). A throwback never reached costs nothing (no rest; a day
  or an away stretch without listening never drains the library). Rest and
  revival allow 6 h of slack (`SLACK_MS`): `applied_at` is stamped after the PUT,
  a minute later than the next compose's clock. Current favourites and
  already-picked songs are excluded; idle = days since the last play;
- ≤ `per_artist` (2) per artist in the section (the combined cap of 4 still applies).

Fallback chain: liked → loved library (rotation order, source `throwback`) →
90-day snapshot likes → neutral → leftovers. Away mode tops up the same way.
Layout: throwbacks count as favourites and are **interleaved** with the core /
fallback favourites (`_spread`); the listener plays in order and rarely reaches the
end, so appending them would bury them again.

**Hiding — skips only** (sampler evidence, the existing judge rules: passes < 1.5 s,
session-start grace, stopping playback and wrap-around replays are not skips):

| Evidence | Effect |
|---|---|
| 1 skip | out for 3 refreshes (cooldown, v2.18) |
| 2 skips in 14 days | out until a full play, ≤ 30 days (demotion, v2.18) |
| skip / skim on `retire_skip_days` (3) listening days since the last full play (and since any manual unretire) | **retired** — hidden everywhere until a full play after the newest counted skip (`last_skip_ms`) |

- Retirement is stored in `track_retired` (created by rotation.py on first use;
  survives the 90-day skip-signal rebuild). The refresher runs
  `update_retirements` after scoring; a full play after the newest counted skip
  clears it (`cleared_by='full_play'`, a play recorded late included). Clearing
  runs whenever rotation is on; new retirements need skip signals on. Retirement
  hides songs even with `composition.throwback: 0`.
- First run: up to 90 days of sampler skips recorded before v2.26 count, so day 1
  may retire a batch (the pre-deploy preview lists them).
- While rotation **and** skip signals are on, loved songs are exempt from the
  automatic affinity ban (`rotation.ban_exempt_ids` → `scorer.update_blocklist(exempt=)`);
  songs never loved (new music) keep the ban. Existing blocklist rows are untouched —
  lifting loved songs from it is a separate, user-approved one-off.
- Not playing a song never hides it.

**Never-reached DeepSeek picks** — a pick (playlist source `llm`) left unreached
on `unreached_max` (3) different listening days — v2.28: only days on which listening
got past its position (a pick beyond the deepest position reached is placement, not a
verdict) — leaves the pick pool
(`composer._llm_candidates(unreached=)`). A day counts only if the playlist
itself was played from that version (a sampler / recorded play with the playlist
as context, or a positional inference) and none of the pick's positions has an
outcome (`skip_signals.day_outcomes` / `_outcome` = "none", the same verdicts as
the skip report). Versions under 20 h old (the live one) are not judged.

## Operations (from `src/`, venv python)

```bash
python3 rotation.py show        # loved / blocklisted / retired / rested counts, longest-buried, unreached picks
python3 rotation.py retired     # retired songs with skip-day counts
python3 rotation.py unretire "LIKE THAT"     # or a track ID; only later skips can retire it again
python3 llm_discovery.py stats  # includes the throwback row: placed / reached / finished / skipped
```

Run log (`run_log.detail` of a refresh): `changed` (tracks not on the previous
playlist), `ban_exempt_loved`, `retired_new`, `retired_cleared`, and under `llm`:
`core`, `throwback`, `throwback_pool`, `loved`, `retired`, `unreached_dropped`.
The Discord banner shows `🔁 N throwbacks (names, …) · C/40 new since yesterday`
and a `💤 Retired …` line when a song retires.

Rollback: `rotation.enabled: false` → the throwback slots go back to core, no
retirement, no exemption, no unreached rule — the playlist is exactly v2.25.1
(an independent reviewer compared 24 seeded composes against v2.25.1). Stored
state stays: loved songs spared the ban during v2.26 are not banned retroactively.
Bad `rotation` values fall back to the defaults; a throwback failure hands the
slots to current favourites — it never costs the refresh. Tune the split with
`composition.core` / `composition.throwback` (keep the total at `target_size`).

## Expected / to watch

- Estimate before deploy: ~22–28 of 40 tracks change day over day (the 11-28 note's
  example days had 2–4 new). Each loved song returns about every
  (eligible library ÷ 10) days.
- A song the listener has moved on from costs three skips (over ~a month, given
  cooldown + 14-day rest) before it retires.
- No extra Spotify or DeepSeek calls; the 03:00 compose stays DB only.
