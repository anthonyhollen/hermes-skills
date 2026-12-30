#!/usr/bin/env python3
"""probe_feed.py - does this feed actually CONTRIBUTE to the brief, or only look healthy?

Run it on a candidate URL before adding it to feeds.py, and on a current feed that has
quietly stopped appearing in briefs. It answers the three questions the pipeline asks:

  1. does each entry carry >= MIN_CONTENT_CHARS of body?      (teaser / paywall guard)
  2. is the newest entry inside the 7-day recency window?     (frozen-feed check)
  3. do entries MATCH an interest topic, and at what score?   (dead-weight check)

Why it exists: feed_doctor's "usable" count measures body length only. A feed can report
"716 entries, 713 usable, FULL" and contribute nothing - news.smol.ai answered 200 with 716
entries while its newest post was months old, so match_articles scored 0 of 716. The doctor
cannot see that; this script can.

Usage:
  /usr/bin/python3 probe_feed.py https://example.com/feed
  /usr/bin/python3 probe_feed.py https://example.com/feed --tier B --label "My Feed"
  /usr/bin/python3 probe_feed.py https://example.com/feed --category ev

--category is the feeds.py category. Camera, EV, gaming and GPU feeds reach the brief
without a topic match, so leaving it out under-reports them. It is filled in by itself for
a URL already in feeds.py.

Read-only: fetches over the network, writes nothing (no ledger, no feed_health, no articles).

Gotcha this script exists to absorb: fetch_feed returns a 6-tuple
(name, url, category, articles, status, usable) - take articles from index 3 instead of
unpacking it positionally from memory (which silently hands you the wrong element).
"""

import argparse
import os
import sys
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import fetch_rss as F
from article_id import MIN_CONTENT_CHARS
from feeds import FEEDS


def main() -> int:
    ap = argparse.ArgumentParser(description="Probe whether an RSS feed contributes to the brief.")
    ap.add_argument("url")
    ap.add_argument("--tier", default="C", choices=["A", "B", "C"])
    ap.add_argument("--label", default=None, help="feed name (defaults to the URL)")
    ap.add_argument("--category", default=None, help="feeds.py category (e.g. ev, cameras, gaming)")
    ap.add_argument("--top", type=int, default=5, help="how many scored entries to print")
    a = ap.parse_args()
    name = a.label or a.url

    arts = F.fetch_feed(name, a.url, a.tier)[3]
    if not arts:
        print(f"{name} [{a.tier}] {a.url}\n  entries=0")
        print("  VERDICT: EMPTY - no entries; not a usable feed.")
        return 1

    usable = sum(1 for x in arts if len(x.get("content") or "") >= MIN_CONTENT_CHARS)
    dates = [d for d in (F.parse_published(x) for x in arts) if d]
    newest = max(dates) if dates else None
    age = (datetime.now(timezone.utc) - newest).total_seconds() / 86400 if newest else None

    print(f"{name} [{a.tier}] {a.url}")
    print(f"  entries={len(arts)}  usable(>={MIN_CONTENT_CHARS}c)={usable}  "
          f"newest={newest.isoformat() if newest else 'none'}"
          + (f"  age={age:.1f}d" if age is not None else ""))

    if usable == 0:
        print("  VERDICT: TEASER-ONLY - every entry is under MIN_CONTENT_CHARS; the paywall")
        print("           guard zeroes them all. Re-adding the same URL reproduces this.")
        return 1

    category = a.category or next((f[2] for f in FEEDS if f[1] == a.url), "")
    for x in arts:
        x["_group"] = category
    interests = F.load_interests()
    scored, too_old, held = F.match_articles(arts, interests, set())
    roundups = sum(1 for x in scored if x.get("_roundup"))
    print(f"  matched={len(scored)}  too_old={too_old}  held={held}  roundup_flagged={roundups}")

    scored.sort(key=lambda x: -x.get("_score", 0))
    for x in scored[: a.top]:
        fams = sorted(F.topic_families(x.get("_topics", [])))
        print(f"    {x.get('_score', 0):5.1f}  fam={len(fams)} "
              f"{','.join(fams)[:58]:58s}  {x['title'][:64]}")

    if not scored:
        hint = (f" the newest entry is {age:.1f} days old - the publication probably moved;"
                if age is not None and age > 7 else
                " entries are recent, so this feed simply matches no interest topic (a camera,\n"
                "           EV or gaming feed needs --category to count);")
        print("  VERDICT: DEAD WEIGHT - 0 entries scored.")
        print(f"           {hint} find its successor or another source.")
        return 1

    print(f"  VERDICT: CONTRIBUTES - {len(scored)} of {len(arts)} scored, "
          f"top {scored[0].get('_score', 0):.1f}.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
