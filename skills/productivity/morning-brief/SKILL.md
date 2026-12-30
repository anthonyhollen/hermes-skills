---
name: morning-brief
description: "Use for questions or changes about the 7:30am morning news brief — a missing or duplicate story, a feed down, adding feeds/topics, feed_doctor, format or model changes, or the reader's 👍/👎 article ratings (feedback.py)."
version: 1.15.1
author: Nous Research
license: MIT
metadata:
  hermes:
    tags: [RSS, news, morning-brief, Discord, summarization, LLM]
    related_skills: [sg-commute-report, discord-messaging, blogwatcher]
---

# Morning Brief

A daily news brief posted to <#1499972245437550602> at **7:30am SGT** by cron job
`4879434e50ed` (`no_agent`, `deliver: local`, never a `discord:` target — the script posts
itself). Pipeline: fetch ~33 RSS feeds → shortlist (topic matches, plus every camera, EV and
PC gaming feed) → apply the reader's ratings → cluster same-story articles → a model judges each
story's type and fit → one model call drops repeats → pick up to 15, ≤5 per section → a model
writes each story card → one Discord message per card.

## Where things are
- **Entry point:** `~/.hermes/scripts/morning_brief_run.py` (not in this dir) runs the three
  steps with per-step timeouts and posts a ⚠️ alert on failure. fetch / send run under
  `/usr/bin/python3` (feedparser); `summarize.py` runs under the first interpreter that can
  import Hermes' config (since Hermes v0.22.0 that needs ruamel.yaml, which the system
  python lacks).
- **Code:** `~/.hermes/skills/productivity/morning-brief/scripts/` — wiring in `CLAUDE.md`.
- **Data:** `~/.hermes/morning-brief/` — `interests.json` (edit directly), `articles.json` /
  `articles_summarized.json` (today's picks), `seen_articles.json` (ledger), `feed_health.json`,
  `feedback.json` (ratings) and `briefs/<date>.json` (each delivered article's message id).
- **What each run did:** `~/.hermes/cron/output/4879434e50ed/<date>.md` (full log incl. `[DOWN]`,
  `[DEDUP]`, held-back counts).
- **Safe to run:** `python3 send_brief.py --dry-run` (exact cards, posts nothing) and
  `morning_brief_run.py --dry-run` (real fetch + LLM, no post, no ledger/health writes). A bare
  `send_brief.py` **posts and marks articles seen**.

## "Why wasn't X in today's brief?" — check in pipeline order
1. **Already seen** — its url/title is in `seen_articles.json` (7 days for shown stories and
   their twins; 3 days for a `"kind": "chained"` entry — a member of a shown story's cluster
   that matched one of its twins).
2. **Held back** — a re-telling of a story shown in the last 7 days (same url, headline >55%
   alike, or lede ≥35% alike) is held while eligible; a weaker match is held one run only.
3. **Blocked** — a `block_keywords` hit in the **headline** (exact word, no plurals), or a
   deal/promo title ("$X off", "Deals:", giveaways, price drops, "best … deals", sale
   round-ups, gift-card offers — never shown).
4. **Stale / undated** — older than 7 days or no date are dropped; only the last 48 h reach
   the judge.
5. **Teaser** — under 200 chars of RSS body. TechCrunch, Wired and Fuji Rumors items from
   the last 48 h are read from their article pages first (`Read N of M article pages`).
6. **Not shortlisted** — no topic match and not from a camera, EV or gaming feed; or only
   `Grok`/`Sora`, which count only beside a specific topic; or past the shortlist caps (100
   topic matches; 12 camera, 12 EV, 18 gaming stories without one, ≤6 per feed).
7. **Lost its cluster** — same story as a higher-ranked article (`_twins` in `articles.json`).
8. **Judged out** — `articles_summarized.json` → `verdicts` has one row per candidate (type,
   fit, section, shown). Out if its type is in `skip_types`, or its fit is under 2. A roundup
   or a clear 👎 pattern (`_pref` < 0.7) costs one point of fit.
9. **Didn't fit** — eligible, but below the cut: ≤15 stories, ≤5 per section, ≤4 per outlet,
   ranked by outlets covering it (tellings of one event pooled), then fit, then one story per
   section in turn, then score (topic families, max 3 × tier × recency
   × outlet bonus; roundups, "Quoting …" posts and bare tool releases ×0.5).
10. **Judged a repeat** — the model call said it retells a story already in the last 7 days
   of briefs, or a better-ranked one today: `[SAME-EVENT]` lines in the run log name the
   pair. Such an item is recorded as `"kind": "chained"` (3 days).

```bash
cd ~/.hermes/morning-brief && grep -il "<word>" seen_articles.json articles.json
grep -i "<word>" ~/.hermes/cron/output/4879434e50ed/$(date +%F)*.md
```

## "Today's brief had a duplicate"
Two layers. A model call (`same_event.py`, run by `summarize.py`) catches retellings in
different words; look for `[SAME-EVENT]` in the run log (`no usable answer` or `repeat check
failed` means that day ran without it). It keeps anything it says is new, so follow-ups and
a few retellings get through. To turn it off, set `"repeat_check": false` in
`interests.json`.

Word-overlap detection is one function, `article_id.same_story`, used for clustering, the
send-time backstop and the hold-back. Find the pair's titles, then check it in a REPL
(`same_story(a, b)` returns why — `url`, `title@`, `content@` (lede) or `deep@` (first
1,000 chars, for commentary-led openings) — or `None`). Rules and calibration notes are in
`article_id.py`; history in `references/content-dedup-analysis.md`. Don't loosen a threshold
from one example — check the change against a full fetch. A repeat on the NEXT day: check
whether the shown copy's cluster recorded it (`_twins` / `_chained` in that day's
`articles.json` are gone by then, so look for it in `seen_articles.json`).

## Feeds
- **Down / zero-yield:** `feed_health.json` (`consecutive_failures`, `consecutive_zero_yield`;
  3 runs flags either). The brief adds a 🩺 line.
- **Find replacements:** `python3 feed_doctor.py` (dead + zero-yield) · `--all` · `--name "X"` ·
  `--url URL --category C --label L` · `--post`. Every candidate is live-probed the same way
  the pipeline fetches, so an LLM suggestion can't be a hallucination.
  **Run it as `/usr/bin/python3` with `PYTHONPATH=$HOME/.hermes/hermes-agent/venv/lib/python3.11/site-packages`**
  (feedparser lives in system python, `ruamel.yaml` only in the Hermes venv). Without that
  path the LLM step dies with "No module named 'ruamel'" and the doctor silently degrades to
  same-domain probes only — it then reports "no working replacement found" even when good
  cross-domain candidates exist.
- **Doctor report legibility:** the ❌ in front of a feed names the feed *under diagnosis*, not
  a verdict — with `--name X` a perfectly healthy X is still printed with ❌ and followed by its
  verified candidates. Read the ✅ lines as the answer.
- **Add / remove:** edit `scripts/feeds.py` (`(name, url, category, tier)`; A=3×, B=2×, C=1×).
  **Vet with the probe, not the doctor's verdict:**
  `/usr/bin/python3 scripts/probe_feed.py URL [--tier C] [--category ev] [--label X]` prints entry count, usable
  bodies, the newest item's age, matched/scored counts and the top scores — the same gates the
  pipeline applies, read-only. `feed_doctor`'s "usable" count measures body length only, so a
  frozen feed answers 200 with hundreds of "usable" entries and scores 0 (all outside the 7-day
  window). Judge a candidate by `matched=`, never by `usable=`. Why sources are missing:
  `references/feed-history.md`.
- **Replacing a dead feed, in this order:** (1) diff every doctor candidate against `feeds.py`
  first — the doctor cheerfully proposes feeds already subscribed, and only a genuinely new
  source is worth the slot; (2) swap it in place so the feed count stays constant, with a
  dated comment recording the evidence and the tier rationale (match the tier to peers of the
  same genre — analyst newsletters are B, not C); (3) delete the old feed's key from
  `~/.hermes/morning-brief/feed_health.json` — `dead_feeds_line` iterates every key, not
  `FEEDS`, so a stale record keeps naming the removed feed in the brief's 🩺 line until a
  fetch prunes it; (4) `/usr/bin/python3 test_morning_brief.py`; (5) re-run
  `feed_doctor.py` — `✓ All feeds healthy — nothing to diagnose` is the done signal.
- **Blocked at the publisher, not the path:** when every alternate URL for a dead feed fails in
  the same family of ways (404 stub body, 429, login-wall redirect, HTML instead of JSON), the
  host is blocking this IP, not serving a bad feed — stop probing same-domain paths, record the
  probe matrix in `references/feed-history.md`, and swap the source out. Third-party mirrors
  (redlib / rsshub) are worth one batch probe, then drop them: they inherit the same block.
- **Frozen ≠ dead:** a feed that answers 200 but whose newest item is weeks old has not broken —
  the publication moved (paid tier, new domain, folded into another newsletter). Before writing
  it off, find the successor: look for a "we moved" notice on the site or its announcement
  channel, probe the new URL, and add that. Adding the frozen URL leaves a zero-contribution
  feed that every status check calls healthy.

## Reader ratings (👍 / 👎)
The reader reacts on a brief's story cards: 👍 = like (+1), 👎 = dislike (−1); no
reaction = neutral (not evidence — skipping a day's brief teaches nothing); 👍 + 👎 cancel. Each 7:30 run (`fetch_rss` → `feedback.sync_reactions`) re-reads the reactions on the
last 7 days of briefs, so a rating can be added, changed or removed (un-react) for a week.
Ratings teach per-**outlet**, per-**topic** and per-**title-word** affinities plus a boost /
penalty for **follow-ups** of a rated story, which multiply a candidate's score by ×0.5–×1.8
(45-day half-life). Nothing is removed outright —
that's still `block_keywords`. The model and its constants are in `scripts/feedback.py`'s
docstring.
```bash
cd ~/.hermes/skills/productivity/morning-brief/scripts
python3 feedback.py show               # learned likes/dislikes + recent ratings
python3 feedback.py list [DATE]        # a brief's articles, numbered, with their ratings
python3 feedback.py sync [--dry-run]   # read reactions now instead of at 7:30
python3 feedback.py rate DATE N {-1,1} [--note TEXT]   # manual rating (wins over a reaction)
python3 feedback.py unrate DATE N
```
If the reader gives a rating or reason in conversation, record it with `rate` (reasons go in
`--note`; they're stored, not used for ranking) — never hand-edit `feedback.json`.
"Ratings aren't being picked up": check the run log's `Reader ratings:` line — a
`skipped`/`failed`/`HTTP 403` means the bot lost the channel's Read Message History.

## Topics & format
- **Topics:** `interests.json` `topics[]` (plurals match) / `block_keywords[]` (exact).
- **The reader's profile:** `interests.json` `reader_profile` (plain words, shown to the
  judge) and `skip_types` (from `editor.TYPES`). The judge also sees the latest rated headlines.
- **Format rules (easy to regress):** **one card per message** (a reaction must name one
  story) · linked headline, `•` facts, `-#` source · section title on a group's first card
  only · day header on the first message, skipped count in the last card's footer ·
  `allowed_mentions: {"parse": []}` and **no** `flags: 4` (it would hide the cards). Always
  check with `--dry-run`. Layout: `CLAUDE.md` → Discord formatting rules.
- **Cards show only the headline** (or the article's opening sentences) when the writer call
  fails. A short feed text is read from the article page first (`Read N of M article
  pages`); publishers that block that (TechXplore, PetaPixel, Eurogamer on 2026-12-26) give
  a thinner card.
- **"⚠ the model check failed" on the last card:** the judge call failed; the brief is up to
  8 topic matches. Check the provider, then the `[WARN] judge` lines.
- **Model:** follows Hermes' configured model (`hermes model`); read
  `references/provider-switch-checklist.md` first.

## Testing
```bash
cd ~/.hermes/skills/productivity/morning-brief/scripts
/usr/bin/python3 test_morning_brief.py      # offline suite (temp HOME; no network/LLM/Discord)
MB_WRAPPER=~/.hermes/scripts/morning_brief_run.py /usr/bin/python3 test_morning_brief.py
~/.hermes/hermes-agent/venv/bin/python ~/.hermes/scripts/morning_brief_run.py --dry-run
```
The gateway venv has no `feedparser`; fetch / send and the suite run under `/usr/bin/python3`,
and summarize under a Hermes interpreter (see the entry point above).

## Invariants
- Record the ledger only after delivery, and only what was delivered. The ratings manifest
  is written after the ledger, best-effort — it can never cost the ledger write.
- Ratings only re-rank; any failure in them ranks as if there were none.
- One same-story predicate (`article_id.same_story`); one message builder (`build_messages`);
  one HTTP-with-deadline module (`bounded_http`) — second copies are how past bugs happened.
- Each step's own budget sits below its wrapper timeout, and those below the 600 s watchdog.
- Untrusted feed/LLM text is sanitized before Discord (headline, URL, facts and source).
- Feeds are parsed from bytes, never `resp.text`.

## References
| File | Read when |
|------|-----------|
| `CLAUDE.md` | Editing code — flow, data shapes, constants, per-file gotchas |
| `CHANGELOG.md` | What changed and why, per version |
| `references/content-dedup-analysis.md` | Duplicate / missed-story questions |
| `references/feed-history.md` | Adding/removing a feed; why a source is absent |
| `references/performance-notes.md` | Timing numbers and why each tunable is set |
| `references/provider-switch-checklist.md` | Before/after switching the model |
| `references/pitfalls-log.md` | Per-bug history (31 entries) |
| `references/discord-rendering-quirks.md` | Discord formatting gotchas |
| `scripts/bounded_http.py` | Its docstring: the three request-bounding traps |
| `scripts/probe_feed.py` | Vetting a candidate feed / a feed that stopped appearing |
| `references/session-fixes.md`, `bug18-siri-dedup.md`, `minimax-api-quirks.md` | Historical only (superseded; see their dated notes) |
