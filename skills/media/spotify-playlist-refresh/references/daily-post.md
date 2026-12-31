# The 03:00 post (v2.31, 2026-12-30)

## Why
The banner was a bare playlist link plus a throwback count; the user never clicked the link. They read
it on a phone, so each line has to say something on its own.

## What is posted
Channel `post.channel_id` (where the banner always went):

```
## 🎵 Spotify Playlist Refresh                  title
✨ 14 new songs today · 2 just released          first listens only; repeats are listed, not counted
❓ 3 old favourites need your decision           only when the thread asks something (threads don't ping)
<the banner's warning lines>
[card] New today                                 title links the playlist; numbers are positions
       🔁 Again · ➕ More from artists you finished · 🆕 Just released ·
       ✨ New to you - DeepSeek picks · 🎲 Fan playlists · 🧭 From your top artists
[card] ↩️ Back after a break                     throwbacks idle ≥ 7 days, or approved; first 3
```

Not posted (user, 2026-12-31: not useful, and the counts didn't match the card): the DeepSeek /
new-song count line and the greyed-out songs swapped or left. Both are still in `run_log`; DeepSeek
failures show in the 23:30 report. A greyed-out check that could not run at all is still a warning.

Thread on that message (`30 Dec · yesterday + your call`):

1. **Report card** — the listening day (04:00 → 04:00) before this playlist, over every version live
   in it: finished / skipped, how far, new songs finished (🔁 = a repeat, 🎓 = now a favourite) and
   skipped, and the week's first-listen finish rate, judged the same way. Finished once = finished;
   plays from an album or another playlist are ignored; playlist never played → no report card.
2. **Your call**
   - 🕰️ *Bring these back?* — `post.ask_songs` buried favourites from `rotation.due_queue` that an
     `ok` would really place (not on today's list, blocked, retired, marked, unplayable or filtered).
     Never-asked first, then least asked, so unanswered posts walk through the queue; it never stops
     asking (the user replies only when they want to fine-tune). Nothing when the reserved slot is off.
   - 🐢 *Too slow for the car?* — up to 5 favourites skipped in that day, with what the skip does
     (a throwback also rests `rest_days`). A guessed skip says *(probably)* and promises nothing. A
     song since played to the end, from anywhere, isn't listed.

Away mode: no report card and nothing asked. A card with nothing in it is left out.

## Replies (`src/post_call.py`)
Each asked song gets a letter: A … Z, then AA … ZZ, so none is reused until 702 have gone out
(months). A song asked again keeps its letter. A letter resolves for 30 days.

| Command | Effect |
|---|---|
| `/profiling ok A C` | `song_label` `ok`: they can take the reserved slot, one a day (`rotation.md`); refused for a *Too slow* letter |
| `/profiling slow B D` | `slow` mark: never composed; `slow undo` reverses the whole reply |

All or nothing: one unknown letter and nothing changes. No reply changes nothing. One reply can mix
letters from different days' posts.

State: `sampler_state` key `post_call` = `{next, letters, asked}`.

## Delivery
`spotify_refresh_wrapper.py` calls `daily_post.deliver()` after an ok refresh, in a thread with a
wall-clock limit (45 s, never past about 587 s into the run). It posts with the bot token from `~/.hermes/.env` (message, thread, replies;
a nonce on every message) and prints `[SILENT]`, so the scheduler delivers nothing. Discord not
confirming the main message, the card being off, no time or any error → the wrapper prints the old
plain banner (after a timeout this can double up). A thread that can't be made → the replies go in
the channel. A failed refresh never reaches this code.

Data: `spotify.db` only. `run_log.detail.post_meta` keeps what the playlist record doesn't (release
date, "more from", scout); artist names missing from `track_cache` come from the read-back after the
write (`playability.py`).

## Config, preview, rollback
```yaml
post: {cards: true, channel_id: "1499972245437550602", ask_songs: 3}
```
From `src/`: `python3 daily_post.py` prints the post for the current playlist (writes nothing);
`python3 daily_post.py --send 1501742338639401071` sends it to the playground (letters not recorded,
so don't reply to a sample). Rollback: `post.cards: false`. Tests: `scripts/test_daily_post.py`.
