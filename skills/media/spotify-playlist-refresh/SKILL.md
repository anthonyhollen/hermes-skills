---
name: spotify-playlist-refresh
description: "Spotify playlist refresh: affinity-based scoring → 40-track daily playlist (18 current favourites + 6 throwbacks + 16 new songs: DeepSeek picks, liked artists' new releases, fan-playlist scout finds; front-loaded), sampler-based skip detection (cooldown / demotion / retirement after 3 skip days) and a nightly auto-tuner. Implementation in ~/.hermes/skills/media/spotify-playlist-refresh/spotify-refresh/"
version: 2.31.0
platforms: [linux]
prerequisites:
  python: "3.11+"
  files:
    - ~/.hermes/skills/media/spotify-playlist-refresh/spotify-refresh/spotify.db  # SQLite WAL
    - ~/.hermes/auth.json           # Spotify token (from hermes auth spotify)
  note: "All Spotify calls use direct curl via subprocess — NOT Hermes Spotify tools. See 'Playlist writes'."
metadata:
  hermes:
    tags: [spotify, playlist, affinity-scoring, daily-refresh, deepseek]
    related_skills: [spotify]
---

# Spotify Playlist Refresh — Spec-Compliant Implementation

Polls listening history, scores per-track affinity, and rewrites playlist
`4y4Fd7Pg52Ubi0zqJBNJnm` daily at 03:00 SGT.

## Quick Start

Run from `src/`. `db.DB_PATH` defaults to
the production DB — assign it before `init_db()` to target a copy. Manual runs use
the token already in `~/.hermes/auth.json` (valid ~1h after a wrapper run or
`hermes auth spotify`).

```bash
cd ~/.hermes/skills/media/spotify-playlist-refresh/spotify-refresh/src

# Poll once (no playlist change)
python3 -c "import db, poller; db.init_db(); print(poller.poll_listening_events())"

# Full refresh (poll → score → compose → REPLACE the live playlist)
python3 -c "import db, refresher; db.init_db(); print(refresher.refresh_playlist())"
```
Dry-run compose (writes nothing) and the full-refresh copy test:
`references/impl-notes.md`.

With a fresh token, as cron does:
`~/.hermes/hermes-agent/venv/bin/python ~/.hermes/scripts/spotify_poll_wrapper.py`
(the refresh wrapper **replaces the live playlist** and posts to Discord).
Every wrapper appends `~/.hermes/scripts/.venv-scripts/lib/python3.11/site-packages`
for PyYAML (cron's Hermes venv has none) — keep it in any new wrapper (CHANGELOG 2.23.1).

## Architecture

```
~/.hermes/skills/media/spotify-playlist-refresh/spotify-refresh/
├── config.yaml     # playlist / exclude / scoring blocks are read live; spotify / schedule / paths are NOT
├── spotify.db      # SQLite WAL
└── src/
    ├── db.py          # schema init + migrations + CRUD
    ├── auth.py        # token read: auth.json first, SQLite oauth_token fallback
    ├── client.py      # curl wrapper: retries, deadline, 429 breaker, pacing
    ├── poller.py      # poll_listening_events() entrypoint (+ context_uri, signal rebuild)
    ├── scorer.py      # affinity scoring + blocklist
    ├── exclusions.py  # category exclusions (pre-scoring) + output-only album exclusions
    ├── composer.py    # fills the 40 via _Picker (counts from config); away mode (v2.25)
    ├── rotation.py    # v2.26 loved-songs library, throwback order, retirement, never-reached picks (DB only)
    ├── llm_discovery.py # v2.19 DeepSeek job: profile → verified picks
    ├── song_label.py  # v2.30 the user's marks: 'slow' songs are never composed
    ├── llm_report.py  # v2.21 nightly DeepSeek skip report (DB only)
    ├── profiling_pause.py   # v2.27 pause windows, ignore rules, /profiling CLI
    ├── refresher.py   # refresh_playlist() orchestration + stage budgets (+ playlist_version)
    ├── playability.py # v2.30 read-back after the write: swaps greyed-out songs
    ├── daily_post.py  # v2.31 03:00 post (+ post_call.py)
    ├── skipsig.py     # v2.18 pure skip logic: Segmenter, classify, match, fallback inference
    ├── skip_signals.py # v2.18 signals: cooldown/demote/heard/bans
    └── sampler.py     # v2.18 resident playback sampler (systemd)
```
Skill root: `scripts/test_*.py` (+ `fixtures/`), `references/`, and
`hermes-plugin/dj-profiling/` (the `/profiling` plugin's source, installed by copy to
`~/.hermes/plugins/`). Wrappers live in `~/.hermes/scripts/` (not the skill dir).

## How it works (summary — detail in references)

- **Poll** — `recently-played` (50). `played_at` is the play **END**, so
  `ms_played` comes from the gap to the previous play.
  → `references/scoring-and-composition.md`.
- **Score** — completion brackets × `0.5^(age/7)` over 7 days (config
  `scoring`). ≥ +1.0 = liked; ≤ −1.0 = permanently blocklisted (loved songs
  exempt since v2.26). Baby-sleep /
  category exclusions are dropped before scoring (`references/filters.md`).
- **Compose (03:00, DB only — no API calls)** — 40 tracks:
  - **18 favourites** (`core`) + **6 throwbacks** + 16 new songs: **12 DeepSeek
    picks** (`llm`; ≤ 3 `encore` repeats, ≤ 6 "more from") + **4 wildcards** (similar /
    liked artists' ≤ 30-day releases, fan-playlist scout songs), which also fill
    empty DeepSeek slots;
  - `front` layout (v2.28): 1–2 favourites, then new + favourite to position 22,
    strongest new songs first;
  - every guardrail applied while picking (`_Picker`).
  Short → `⚠️ n/40` in the post. Fallback fill: liked → 90-day likes →
  loved library → neutral → leftovers (normal mode too; `run_log.detail.inactive`).
- **Supply + auto-tuner (v2.28)** → `references/supply-and-tuner.md`.
- **Rotation (v2.26)** — loved = played to the end on ≥ 2 days. **Hidden only
  by skips** (3 skip days → retired until a full play). Picks passed over on 3
  played days leave the pool. v2.30: 1 throwback slot for the longest-waiting
  favourite marked ok. Rollback `rotation.enabled: false`. → `references/rotation.md`.
- **03:00 post (v2.31)** — card + thread; replies `/profiling ok|slow <letters>`.
  Fails → plain banner. → `references/daily-post.md`.
- **Away mode (v2.25)** — no counted play in the 7-day window (travel, or a
  ≥ 7-day profiling pause): score the last active 7 days (`scorer.taste_anchor`),
  fill all 40 from the last known favourites, **no new music** (90-day snapshot
  likes top up). One play restores the normal mix; the DeepSeek profile anchors
  after 14 silent days.
- **DeepSeek discovery (01:20, retry 02:20)** — one `deepseek-flash` thinking
  call on a taste profile; every pick is verified with Spotify search (exact
  title + artist, playable, artist never heard **by ID**, **no J-pop**).
  - **Bounded by design:** prompt input ≤ 14 days (`input_max_days`) and
    `prompt_chars_max`; 20 picks + 10 similar artists.
  - **`max_tokens` is a fixed ceiling** — if the report warns, shrink the
    request; never raise the limit.
  - **Spend guard:** one daily budget for every DeepSeek call (`budget_tokens_day`
    120k ≈ $0.15, opens 01:00 SGT). **Ask the user before any probe call** (10-12: 77¢).
  - **Taste rules (user 2026-10-15):** upbeat (`min_bpm` 95), female-led
    (`vocal_filter`; finished artists excepted) — slow songs while driving are
    dangerous. Breaking picks are dropped before any search.
  - **Learning loop:** encores, WORKED / DIDNT_WORK feedback, adaptive mix /
    angle.
  - Detail: `references/llm-discovery.md`.
- **DeepSeek skip report (23:30)** — DeepSeek songs' skip share vs the
  artist-graph benchmark (74% skipped), tokens, supply, auto-tune. Prints
  **nothing** on a quiet day (no verdicts, no tuner change / alarm). Checks: `references/troubleshooting.md`.
- **Skip signals** — the resident sampler (`spotify-sampler.service`) measures
  real exposure. User rule: leaving before 90% is a skip. Any skip → a
  3-refresh cooldown; 2 in 14 days → out until a full play; a loved song
  skipped on 3 days → retired (v2.26).
  → `references/skip-signals.md`.
- **Profiling pause (v2.27, user 2026-12-10)** — `/profiling off [3h | until
  21:00] [since 30m]`, `on`, `status`, `log`, `undo`, `ignore <playlist link>`,
  `slow [n | undo]` (v2.30: never play that song again), `ok|slow <letters>`, `ask`
  (Discord slash command, plugin `dj-profiling` → `~/.hermes/scripts/spotify_profiling.py`,
  no LLM). Plays in a pause window or from an ignored playlist are hidden from
  every taste reader (`profiled_play_events` view + the skip_signal rebuild
  filter) but still count as heard. Recording never stops. → `references/profiling.md`.
- **Refresh** — stage budgets within the 600 s watchdog; one atomic `PUT`; a
  failed write leaves the old playlist intact; then greyed-out songs are swapped
  (v2.30, `playability.enabled`; out 14 days).

## Spotify API guard

Every **catalogue** GET (`search`, `artists`, `albums`, …) from any process is
spaced ≥ 2.5 s, capped at 120/h and 200/day, and refused during a remembered 429
ban (`api_guard`). **Never run DeepSeek batches or catalogue bursts in the
daytime** (10-07: a 4.8 h ban); batches run 00:00–02:45 SGT only.

## Cron (no_agent)

| Job | Schedule (SGT) | Wrapper (`~/.hermes/scripts/`) | Delivery |
|---|---|---|---|
| Poll | 04,07,10,13,16,17,19,22,23:00 + 02:00 (two jobs) | `spotify_poll_wrapper.py` | local |
| Refresh | 03:00 | `spotify_refresh_wrapper.py` | Discord `1499972245437550602` (script posts) |
| DeepSeek skip report (v2.21) | 23:30 | `spotify_deepseek_report_wrapper.py` | Discord playground `1501742338639401071` |
| DeepSeek discovery | 01:20 + 02:20 retry | `spotify_llm_discover_wrapper.py` | local |
| ~~Skip digest~~ paused 2026-10-12 (`hermes cron resume bdbb183faf82` only if asked) | 23:30 | `spotify_skip_digest_wrapper.py` | playground |

Not cron: **`spotify-sampler.service`** (systemd user unit, launcher
`~/.hermes/scripts/spotify_sampler.py`) runs continuously — `export
XDG_RUNTIME_DIR=/run/user/$(id -u)` before `systemctl --user status|restart
spotify-sampler` over SSH; restart it after changing `src/`.

**Always use the wrapper scripts** — `script` takes a filename (inline code =
"Script not found"). They force-refresh the token (fallback: the `spotify`
plugin's `spotify_auth` — confirm it exists before a plugin update; never
`auth._do_refresh()` for PKCE), write `auth.json` atomically, then run the
entrypoint. Job IDs / output contract / updating a job: `references/cron-wrappers.md`.

## Token

`auth.get_access_token()`: `auth.json` first, SQLite `oauth_token` fallback.
401 in cron output → check the job uses the wrapper. Refresh token dead → `hermes auth spotify` (browser PKCE flow;
`--no-browser` times out). Scopes and failure modes: `references/cron-wrappers.md`.

## Playlist writes (critical)

**Do NOT use the Hermes `spotify_playlists` tool** — it maps to deprecated
endpoints that return 403. `client.py` wraps `curl` via `subprocess`. The
refresher replaces the playlist in **one** `PUT /v1/playlists/{id}/items`
(`refresher._replace_tracks`; > 100 uris: POST the rest; never clear first). Feb 2026 endpoint removals / app-level 403s:
`references/feb-2026-api-audit.md` — read it before touching any
API call.

## Common operations

- **Pause / resume profiling, ignore a playlist** — the user's `/profiling` costs
  no turn; if asked in chat, run `python3 ~/.hermes/scripts/spotify_profiling.py
  <same args>` and relay its one line.
- **Add a track-name filter** — test cases first, then the regex + helper in
  `composer.py` via `_passes_output_filters`: `references/filters.md`.
- **Exclude an album / artist** — `config.yaml` → `exclude.albums` (track IDs,
  output-only), `exclude.album_name_contains` (substring, output-only), or
  `exclude.artist_ids` (pre-scoring). See `references/filters.md`.
- **Block / unblock a track** — `references/skip-detection-limitation.md` /
  `references/troubleshooting.md` (sqlite one-liners).
- **"Why isn't song X on the playlist?" / bring a song back** — from `src/`:
  `python3 rotation.py show` (loved / retired / rested, longest-buried),
  `rotation.py retired`, `rotation.py unretire "<name or track id>"`, and
  `rotation.py due` / `ok <track id>`.
- **Check recent runs** — `run_log` (query in `references/troubleshooting.md`).
- **"Why did the playlist barely change?"** — read `changed` and
  `llm.throwback` / `throwback_pool` in the refresh detail, then
  `references/troubleshooting.md` → "Playlist barely changed day over day".
- **Answer "what did I skip this morning?"** — rebuild signals first (refreshed
  only on poll / the 23:30 report / refresh): from `src/`,
  `python3 -c "import db, skip_signals as ss; db.init_db(); print(ss.rebuild_signals())"`,
  then read `skip_signal` for the window (names from `play_segment`). Venv
  Python only — no `sqlite3` CLI on the Pi.
- **DeepSeek picks** — from `src/`: `python3 llm_discovery.py show` (latest
  batch + drop reasons), `stats --days 7` (finished share per source), `python3 llm_report.py`
  (tonight's skip report, DB only), `run --dry-run` (writes nothing — night
  only), `run --force` (a batch now). Style / angles / blocked names:
  `config.yaml` → `llm_discovery`. Rollback: `llm_discovery.enabled: false`.

## References

| File | Read when |
|---|---|
| `references/scoring-and-composition.md` | ms_played inference, migration, scoring tables, composition/picker, caching, dry_run, stage budgets, client retry policy |
| `references/filters.md` | output filters, category + album exclusions, adding a filter, regex/patch pitfalls |
| `references/profiling.md` | v2.27 profiling pause (what is hidden, commands, plugin), v2.30 `slow` marks |
| `references/supply-and-tuner.md` | v2.28: the Dec 2026 supply collapse, wider "new", fan-playlist scout, front layout, auto-tuner (modes, levers, revert) |
| `references/rotation.md` | favourites rotation: loved library, throwbacks, retirement, buried favourites, ops, rollback |
| `references/daily-post.md` | v2.31 the 03:00 post and its replies |
| `references/schema.md` | SQLite tables, run_log detail shapes, config.yaml (what is / isn't read) |
| `references/cron-wrappers.md` | cron jobs + IDs, wrapper behavior/output, token source, re-auth, scopes |
| `references/troubleshooting.md` | a run misbehaves: underfill, playlist stasis / repeated picks, null playlist reads, unplayable tracks, 5xx, events_stored, run_log errors, a silent skip report, backups |
| `references/feb-2026-api-audit.md` | before touching any Spotify API call |
| `references/wildcard-rate-limit.md` | wildcard fill / album-endpoint rate limits |
| `references/impl-notes.md` | composer fixes, verification commands (incl. full-refresh copy test) |
| `references/llm-discovery.md` | v2.19 DeepSeek discovery: evidence, flow, matching rules, safety, ops, cost |
| `references/skip-signals.md` | v2.18 skip detection: sampler, fallback tiers, cooldown/demote/bans, digest + labels, acceptance gates, service ops |
| `references/skip-detection-limitation.md` | why recently-played misses skips (history); manual blocklist |
| `references/artist-avoidance-decay.md`, `polling-data-loss.md`, `discovery-underfill-diagnosis.md`, `spec-compliance-audit.md`, `spec-impl-findings.md`, `post-full-run-findings.md` | history and old audits (dated notes at top) |
| `CHANGELOG.md` | what changed and why, per version |

Test posts go to the playground `1501742338639401071` only.
