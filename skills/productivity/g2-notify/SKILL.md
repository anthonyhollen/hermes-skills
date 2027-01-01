---
name: g2-notify
description: Even G2 glasses notifications. A relay copies every #alerts post into #g2 as a three-line version the glasses can show in full. Use when Ham asks why a G2 or phone notification is missing, wrong or cut off, or wants to change what a post shows on the glasses.
version: 1.1.1
author: ham
license: MIT
metadata:
  hermes:
    tags: [Even G2, Notifications, Discord, Relay]
---

# G2 notifications (#alerts → #g2)

Ham reads full posts in **#alerts** (muted) and gets phone and glasses pop-ups only from **#g2** (`1588139864019181621`). No LLM is involved.

The G2 pop-up shows three rows of about 45 characters under a title row, cuts the rest, shows markdown as typed and cannot draw most emoji. The relay keeps the 57 it can (`EMOJI` in `g2_layouts.py`, such as 🎂 👍 🔥 ❤) and drops the rest.

**Before changing what a post shows, read [`references/g2-popup.md`](references/g2-popup.md):** the pop-up's limits, what stops it arriving, and which emoji draw, show as boxes or show nothing.

## Parts

| What | Where | Runs |
|---|---|---|
| Relay | `scripts/g2_relay.py` in this skill | system crontab, every minute |
| Layouts, one per post kind | `scripts/g2_layouts.py` | imported by the relay |
| Watchdog (says so in #g2 if the relay stops) | `~/.hermes/scripts/g2_watchdog.py` | Hermes no-agent cron, hourly |
| State and log | `~/.hermes/g2-notify/` | |

Crontab line:

```
* * * * * /usr/bin/python3 /home/amh/.hermes/skills/productivity/g2-notify/scripts/g2_relay.py >> /home/amh/.hermes/g2-notify/relay.log 2>&1
```

## Rules

- Only bot and webhook posts in the #alerts channel itself are relayed (not threads, not answers to something Ham typed, not silent posts).
- Restart notices and morning-brief story cards are not relayed: the brief's header pop-up covers them.
- Card-payment reminders sent in one run share a pop-up, one row per card.
- A post no layout recognises is relayed as its own first lines, never dropped.
- A post older than 3 hours (after an outage) is counted in a single "older posts" line, not replayed.

## Checking

```bash
python3 ~/.hermes/skills/productivity/g2-notify/scripts/g2_relay.py --dry-run 24   # what the last 24 h would push; posts nothing
tail -20 ~/.hermes/g2-notify/relay.log
```

## Changing a post's format

When a skill changes how its #alerts post is worded, update its parser in `g2_layouts.py` and run `scripts/test_g2_relay.py`, which feeds the current message builders through the layouts. Until then that post shows as its own first lines.
