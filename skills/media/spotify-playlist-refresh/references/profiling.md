# Profiling pause (v2.27, 2026-12-10)

## Why
The user asked for a way to pause Spotify song profiling: "so that whatever songs I listen to would
not be considered as a candidate for the daily 3am playlist refresh, until I turn the profiling back
on". Typical reasons are someone else choosing the music (passengers, kids, a party), special-purpose
listening (Christmas, sleep sounds, workouts), or background play left running. They also asked for
whole playlists to be ignorable ("no harm building that functionality").

The control must cost no LLM tokens. It is the `/profiling` Discord slash command, a Hermes user
plugin that runs a stdlib script.

## Design: windows applied when reading, not a flag
- **Why not a flag:**
  - Plays reach `play_events` up to ~3 h late (polls at 02/04/07/10/13/16/17/19/22/23).
  - Every 03:00 refresh re-scores the whole 7-day window (the loved library reads all history; the
    DeepSeek profile reads 14 days).
  - So a flag checked at 03:00 would miss plays made during a pause that has since ended. It also
    couldn't be backdated or undone.
- **Pause windows** `profiling_pause(start_ms, end_ms)`:
  - `end_ms` NULL means the pause lasts until turned on.
  - A future `end_ms` resumes automatically; no job is needed.
- **Ignored contexts** `profiling_rule(kind='context', value=<URI>)` are applied to all history,
  including plays from before the rule was added.
- **Recording never stops.** The poller and sampler are unchanged. Deleting a window or rule makes
  its plays count again at the next refresh.
- **Overlap rule:** a play is hidden if any part of it, `(played_at − listened, played_at]`, overlaps
  a window. That includes the song playing when you hit off and the one still playing when you hit
  on, which is conservative.
- **State is in spotify.db, not config.yaml.** config.yaml is tracked by the hermes-skills sync, so
  every toggle would become a git commit plus a 📦 post.

## What is hidden, what is still "heard"
Paused or ignored listening is invisible to every TASTE signal, whether positive or negative:

| Reader | How |
|---|---|
| Favourites (`scorer.compute_affinity`, incl. the `update_blocklist` baseline) | `get_events_since(profiled=True)`; derived sampler events come from the filtered `skip_signal` |
| Away anchor (`scorer.taste_anchor`), DeepSeek `taste_now` | `get_last_event_ms(profiled=True)`. Paused ≥ 7 days = away mode (favourites from before the pause, no new music) |
| Skip cooldown / demotion / bans / retirement / heard_ids / skipped_ids / scoring overrides, DeepSeek WORKED / DIDNT_WORK / encores / more-from / positive artists, the skip report | `rebuild_signals` computes on ALL plays (the fallback needs every position), then `profiling_pause.filter_signals` drops rows tied to hidden listening |
| `_recorded_full_plays`, `negative_days`, `day_outcomes` | profiled events |
| Loved library / throwbacks (`rotation.library`) | `profiled_play_events`; persisted `rotation_verdict` rows are filtered when read (`_visible_verdicts`) |
| Never-reached DeepSeek picks (`rotation.unreached_pick_ids`) | a playlist version whose lifetime overlaps a pause is not judged |
| DeepSeek favourite artists (`build_profile`) | `profiled_play_events` |

**Unchanged (raw):** `composer._get_heard_track_ids`, `llm_discovery._heard_track_ids`, the
known-artist filter, `artist_last_heard`, and the LIBRARY / DO_NOT_SUGGEST lists. Paused songs and
artists therefore still count as heard and never come back as "new" music, which matches the user's
"not a candidate" wording.

A sampler exposure under 30 s during a pause is not recorded by Spotify, and its `skip_signal` row is
dropped. Such a track is no longer "heard" by the sampler rule. That is harmless: the paused listen
simply didn't happen as far as taste is concerned.

## Commands (`/profiling …` in Discord, or `python3 ~/.hermes/scripts/spotify_profiling.py …`)
```
off                         until turned on
off 3h | for 90m | off 21:00 | off until 21:00 | until tomorrow 07:00 | until 2026-12-24 9am
off since 17:40 | since 30m backdate ("I forgot") — ≤ 30 days
off since yesterday 18:00 until 21:00          a past window (until = first such time after the start)
off … note kids in the car                     optional note
on | on since 20m          end now / in the past (a pause that began after that time is deleted)
status | log [n] | undo    undo = delete the newest window
ignore <playlist|album|artist link> [label]   unignore <link | number from log>
slow | slow <number> | slow undo               never play a song again (below)
ok <letters> | slow <letters> | ask            reply to the 03:00 post (daily-post.md)
```
- **Strict parser:** unknown words get a usage reply, so `2hr` never silently starts an open-ended
  pause.
- **Already off:** `off` updates the running window instead of stacking a new one.
- **The DJ Hermes playlist** cannot be ignored.
- **Durations:** a duration is the window's length, counted from its start.
- **Exit codes:** 0 = answered, 2 = usage error, 1 = failure (traceback on stderr).
- **Play counts** are recorded plays in the window plus sampler exposures ≥ 5 s that Spotify hasn't
  recorded yet.

## Slow songs (v2.30, `/profiling slow`)
User 2026-12-26: slow songs make the driver sleepy. The mark is the user's own call; nothing marks a
song automatically, and there is no tempo screen.

```
slow          the song playing now (sampler heartbeat < 90 s old, or paused < 10 min);
              otherwise lists the last 10 plays
slow 3        the third of that list (the list shown keeps its numbers for 12 h)
slow undo     reverses the newest mark
```

- Stored in `song_label` by `src/song_label.py` (standard library only).
- `composer._Picker` refuses a slow song, so every path does: favourites, throwbacks, every
  fallback fill, the cooldown relax, greyed-out spares, encores, DeepSeek picks, releases / scout,
  discovery and away mode.
- Matched by track ID, and by name + artists (the same song on another release). A relinked song is
  marked under both IDs. Another title (`(Sped Up)`) is another song.
- Takes effect from the next refresh; today's playlist is not rewritten.
- Taste is untouched: affinity, DeepSeek feedback, skips and retirement work as before.

## Where it shows
- **03:00 banner:**
  - while paused: `⏸ Profiling off since Tue 18:05 (2d 3h) · 54 plays ignored — /profiling on to
    resume` (the daily reminder of a forgotten pause);
  - after a window that ended in the last 24 h: `⏸ 31 plays ignored (profiling off 18:05–20:20)`.
- **Away mode caused by hidden listening:** "ℹ️ Nothing counted since 3 Dec (profiling has been off)
  — playlist built from your favourites before that, no new music."
- **23:30 skip report:** `-# ⏸ Profiling was off for 2h today — songs played then aren't counted.`
- **Logs:** `run_log.detail.profiling`; `rebuild_signals()` → `hidden`.

## Backdating caveat
A window reaching back before the last refresh fixes scores from the next refresh. Three things that
refresh already wrote are not undone:
- auto-bans (`blocklist`);
- retirements (`track_retired`);
- the 90-day `affinity_snapshot` likes used for top-ups.

`off since …` lists any bans or retirements made since the start, with the unblock / unretire
pointers. It doesn't revert them.

The DeepSeek nightly batch keeps running during a pause (~3¢/night). Its profile just ignores paused
plays.

## Plugin (`hermes-plugin/dj-profiling/`)
- **What it does:**
  - `register_command("profiling", args_hint=…)`. The Discord adapter mirrors plugin commands into
    the slash picker with an `args` box.
  - A sync handler runs in the gateway's executor: `/usr/bin/python3 ~/.hermes/scripts/spotify_profiling.py --origin=<platform> <args>`,
    with argv only (no shell), a minimal env (no gateway secrets) and a 25 s timeout.
  - No agent turn, no LLM, no post-session curator.
- **Install / update (the repo doesn't map `~/.hermes/plugins/`):**
  1. `cp -r ~/.hermes/skills/media/spotify-playlist-refresh/hermes-plugin/dj-profiling ~/.hermes/plugins/`
  2. Add `dj-profiling` to `plugins.enabled` in `~/.hermes/config.yaml`.
  3. Run `hermes gateway restart --yes` at a quiet time (it drops live conversations).
  4. Check that `diff -r` against the skill copy is empty.
- **Fallback without the plugin:** Hermes `quick_commands` (`type: exec`). They take no arguments and
  are not in Discord's slash picker.

## Rollback
- Delete all windows and rules (`/profiling on`, `undo`, `unignore`). The code is then a no-op: the
  empty mask is skipped, and the view equals `play_events`.
- To remove the command: drop `dj-profiling` from `plugins.enabled` and restart the gateway.
- Code rollback: revert the 2.27.0 commit. The tables and view are harmless leftovers.

## Tests
`scripts/test_profiling.py` covers:
- the parser;
- the command flow;
- ignore rules;
- the view and its overlap rule;
- `slow` marks (now playing, list, number, undo) and every composition path, stdlib only;
- every taste reader;
- "heard" staying raw;
- banner and counts;
- the wrapper and plugin end to end, by subprocess.
