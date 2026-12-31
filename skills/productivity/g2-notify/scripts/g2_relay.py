#!/usr/bin/env python3
"""Relay #alerts posts to #g2 as G2-sized push text. No LLM, stdlib only.

#alerts keeps the full posts (muted); #g2 is the only channel that pushes, so
the glasses show three readable rows instead of a cut-off post. Runs every
minute from the system crontab:

    g2_relay.py                    one pass
    g2_relay.py --dry-run [HOURS]  print what the last HOURS (24) would push;
                                   posts and saves nothing

Env (for tests): G2_SOURCE, G2_DEST, G2_STATE_DIR.
"""
import fcntl
import json
import os
import sys
import time
import urllib.error
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import g2_layouts  # noqa: E402

ALERTS = "1499972245437550602"
G2 = "1588139864019181621"
SETTLE = 15            # seconds a post must be old before a run reads it (bursts finish)
MAX_AGE = 3 * 3600     # older posts (after an outage) are summed up, not replayed
PER_RUN = 8            # most pop-ups one run may send; the glasses keep only 10
FAIL_ALERT_AFTER = 5   # failed runs in a row before saying so in #g2
ALERT_EVERY = 6 * 3600
LOG_LIMIT = 200_000
EPOCH_MS = 1420070400000
UA = "DiscordBot (https://github.com/NousResearch/hermes-agent, 1.0)"


def log(text):
    print(time.strftime("%Y-%m-%d %H:%M:%S ") + text, flush=True)


def age_seconds(message_id, now=None):
    return (now or time.time()) - ((int(message_id) >> 22) + EPOCH_MS) / 1000.0


def snowflake(epoch_seconds):
    return str((int(epoch_seconds * 1000) - EPOCH_MS) << 22)


class Discord:
    def __init__(self, token):
        self.token = token

    def call(self, path, body=None):
        req = urllib.request.Request(
            "https://discord.com/api/v10" + path,
            data=json.dumps(body).encode() if body is not None else None,
            method="POST" if body is not None else "GET",
            headers={"Authorization": "Bot " + self.token, "Content-Type": "application/json",
                     "User-Agent": UA})
        for attempt in (1, 2):
            try:
                with urllib.request.urlopen(req, timeout=20) as resp:
                    return json.loads(resp.read())
            except urllib.error.HTTPError as exc:
                if exc.code != 429 or attempt == 2:
                    raise
                time.sleep(min(float(exc.headers.get("Retry-After") or 2), 10))

    def latest_id(self, channel):
        page = self.call("/channels/{}/messages?limit=1".format(channel))
        return page[0]["id"] if page else None

    def after(self, channel, last_id):
        """Messages newer than last_id, oldest first."""
        out = []
        for _ in range(5):
            page = self.call("/channels/{}/messages?limit=100&after={}".format(channel, last_id))
            out += page
            if len(page) < 100:
                break
            last_id = max(page, key=lambda m: int(m["id"]))["id"]
        return sorted(out, key=lambda m: int(m["id"]))

    def post(self, channel, text, nonce=None):
        body = {"content": text, "allowed_mentions": {"parse": []}}
        if nonce:
            body.update(nonce=nonce, enforce_nonce=True)
        return self.call("/channels/{}/messages".format(channel), body)


def read_token():
    home = os.environ.get("HERMES_HOME") or os.path.expanduser("~/.hermes")
    with open(os.path.join(home, ".env"), encoding="utf-8", errors="replace") as fh:
        for line in fh:
            key, sep, value = line.strip().partition("=")
            if sep and key.strip() == "DISCORD_BOT_TOKEN":
                return value.strip().strip('"').strip("'")
    raise RuntimeError("DISCORD_BOT_TOKEN not found in .env")


def load(path):
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return {}


def save(path, state):
    with open(path + ".tmp", "w", encoding="utf-8") as fh:
        json.dump(state, fh)
    os.replace(path + ".tmp", path)


def wanted(message):
    """Posts by a bot or webhook; not thread notices, command replies, silent
    posts or an answer to something a person just typed."""
    author = message.get("author") or {}
    if not (author.get("bot") or message.get("webhook_id")):
        return False
    if message.get("type", 0) not in (0, 19) or message.get("flags", 0) & 4096:
        return False
    ref = message.get("referenced_message")
    return not (ref and not (ref.get("author") or {}).get("bot"))


def plan(messages, now=None):
    """(pushes, ids handled without a push). A push is (source ids, text)."""
    pushes, skipped, stale, cards = [], set(), [], []
    for m in messages:
        m.setdefault("content", "")
        m.setdefault("embeds", [])
        for e in m["embeds"]:
            e.setdefault("title", "")
            e.setdefault("description", "")
        if not wanted(m) or g2_layouts.kind_of(m) is None:
            skipped.add(m["id"])
        elif age_seconds(m["id"], now) > MAX_AGE:
            stale.append(m["id"])
        elif g2_layouts.kind_of(m) is g2_layouts.card_bill:
            cards.append(m)
    for m in messages:
        if m["id"] in skipped or m["id"] in stale:
            continue
        if m in cards:
            if m is cards[-1]:       # every card reminder of this run in one pop-up
                kind, text = g2_layouts.push_text(cards[0], cards[1:])
                if kind == "card_bill":
                    pushes.append(([c["id"] for c in cards], text))
                else:                # one could not be read: one pop-up each, none lost
                    pushes += [([c["id"]], g2_layouts.push_text(c)[1]) for c in cards]
            continue
        pushes.append(([m["id"]], g2_layouts.push_text(m)[1]))
    if len(pushes) > PER_RUN:
        rest = pushes[PER_RUN - 1:]
        pushes = pushes[:PER_RUN - 1] + [([i for ids, _t in rest for i in ids],
                                          "{} more posts in #alerts".format(len(rest)))]
    if stale:
        pushes.insert(0, (stale, "{} older post{} in #alerts not sent here".format(
            len(stale), "" if len(stale) == 1 else "s")))
    return pushes, skipped


def relay(api, source, dest, state, state_file, sleep=time.sleep):
    """One pass. Advances state["last_id"] only past posts that were dealt with."""
    if not state.get("last_id"):
        state["last_id"] = api.latest_id(source) or snowflake(time.time())
        log("initialised at {}: earlier posts are not replayed".format(state["last_id"]))
        return 0
    messages = api.after(source, state["last_id"])
    for _ in range(3):
        if not messages or age_seconds(messages[-1]["id"]) >= SETTLE:
            break
        sleep(SETTLE - age_seconds(messages[-1]["id"]) + 1)
        messages = api.after(source, state["last_id"])
    handled = set(state.get("handled", []))
    pushes, skipped = plan([m for m in messages if m["id"] not in handled])
    handled |= skipped

    def advance():
        for m in messages:
            if m["id"] not in handled:
                break
            state["last_id"] = m["id"]
        state["handled"] = sorted(i for i in handled if int(i) > int(state["last_id"]))
        save(state_file, state)

    sent = 0
    for ids, text in pushes:
        try:
            api.post(dest, text, nonce="g2-" + ids[-1])
            sent += 1
            log("pushed {}: {}".format(ids[-1], text.replace("\n", " | ")))
        except urllib.error.HTTPError as exc:
            if exc.code != 400:      # anything else is retried on the next run
                raise
            log("Discord refused the text for {} (400): dropped".format(ids[-1]))
        handled |= set(ids)
        advance()
    advance()
    return sent


def dry_run(api, source, hours):
    messages = api.after(source, snowflake(time.time() - hours * 3600))
    skipped = 0
    for m in messages:
        m.setdefault("embeds", [])
        for e in m["embeds"]:
            e.setdefault("title", "")
            e.setdefault("description", "")
        result = g2_layouts.push_text(m) if wanted(m) else None
        if result is None:
            skipped += 1
            continue
        print("[{}] {}\n  {}".format(m["timestamp"][:16], result[0], result[1].replace("\n", "\n  ")))
    print("{} posts, {} not pushed".format(len(messages), skipped))


def main(argv):
    source = os.environ.get("G2_SOURCE", ALERTS)
    dest = os.environ.get("G2_DEST", G2)
    if source == dest:
        raise SystemExit("G2_SOURCE and G2_DEST must differ")
    if "--dry-run" in argv:
        rest = argv[argv.index("--dry-run") + 1:]
        dry_run(Discord(read_token()), source, float(rest[0]) if rest else 24)
        return 0

    state_dir = os.environ.get("G2_STATE_DIR") or os.path.expanduser("~/.hermes/g2-notify")
    os.makedirs(state_dir, mode=0o700, exist_ok=True)
    lock = open(os.path.join(state_dir, "lock"), "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return 0             # the previous run is still going
    log_file = os.path.join(state_dir, "relay.log")
    if os.path.exists(log_file) and os.path.getsize(log_file) > LOG_LIMIT:
        os.truncate(log_file, 0)
    state_file = os.path.join(state_dir, "state.json")
    state = load(state_file)
    api = None
    try:
        api = Discord(read_token())
        relay(api, source, dest, state, state_file)
    except Exception as exc:  # noqa: BLE001 — record it, say so in #g2 if it persists
        state["failures"] = state.get("failures", 0) + 1
        log("run failed ({} in a row): {}: {}".format(state["failures"], type(exc).__name__, exc))
        if (api and state["failures"] >= FAIL_ALERT_AFTER
                and time.time() - state.get("alerted", 0) > ALERT_EVERY):
            try:
                api.post(dest, "▲ G2 relay is failing\nCheck #alerts until it is fixed")
                state["alerted"] = time.time()
            except Exception as alert_exc:  # noqa: BLE001
                log("could not say so in #g2: {}".format(type(alert_exc).__name__))
        save(state_file, state)
        return 1
    state["failures"] = 0
    state["heartbeat"] = time.time()
    save(state_file, state)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
