#!/usr/bin/env python3
"""Hourly no-agent cron job: say so in #g2 when the G2 relay has stopped.

#alerts is muted on the phone, so a dead relay would otherwise be silence that
looks like "nothing happened". Deliberately stands alone (no import from the
g2-notify skill): a broken relay file must not take the watchdog with it.
Silent while the relay is healthy.
"""
import json
import os
import sys
import time
import urllib.request

G2 = os.environ.get("G2_DEST", "1588139864019181621")
STATE_DIR = os.environ.get("G2_STATE_DIR") or os.path.expanduser("~/.hermes/g2-notify")
STALE = 15 * 60
ALERT_EVERY = 6 * 3600


def load(path):
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return {}


def post(text):
    home = os.environ.get("HERMES_HOME") or os.path.expanduser("~/.hermes")
    token = None
    with open(os.path.join(home, ".env"), encoding="utf-8", errors="replace") as fh:
        for line in fh:
            key, sep, value = line.strip().partition("=")
            if sep and key.strip() == "DISCORD_BOT_TOKEN":
                token = value.strip().strip('"').strip("'")
    req = urllib.request.Request(
        "https://discord.com/api/v10/channels/{}/messages".format(G2),
        data=json.dumps({"content": text, "allowed_mentions": {"parse": []}}).encode(),
        method="POST",
        headers={"Authorization": "Bot {}".format(token), "Content-Type": "application/json",
                 "User-Agent": "DiscordBot (https://github.com/NousResearch/hermes-agent, 1.0)"})
    urllib.request.urlopen(req, timeout=20).close()


def main(now=None, send=post):
    now = now or time.time()
    beat = load(os.path.join(STATE_DIR, "state.json")).get("heartbeat", 0)
    if now - beat <= STALE:
        return 0
    mark = os.path.join(STATE_DIR, "watchdog.json")
    if now - load(mark).get("alerted", 0) <= ALERT_EVERY:
        return 0
    since = time.strftime("%H:%M", time.localtime(beat)) if beat else "it was set up"
    send("▲ G2 relay stopped\nNothing relayed since {}\nCheck #alerts until it is back".format(since))
    os.makedirs(STATE_DIR, mode=0o700, exist_ok=True)
    with open(mark, "w", encoding="utf-8") as fh:
        json.dump({"alerted": now}, fh)
    print("G2 relay stale since {}: said so in #g2".format(since))
    return 0


if __name__ == "__main__":
    sys.exit(main())
