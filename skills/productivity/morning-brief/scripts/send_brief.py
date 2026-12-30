#!/usr/bin/env python3
"""
Step 3: Format the brief and send to Discord.
Usage: python send_brief.py [--dry-run]

Sends one Discord message per story, each with one embed card, all assembled by
build_messages() so --dry-run renders exactly what would be posted:
  1. One card per story, grouped by section (the section title and the day's header sit on
     the first card; the "skipped" line is the last card's footer). One message per story,
     so a 👍/👎 reaction names exactly one story; see feedback.py
  2. A feed-health notice, only when a feed is down or has stopped yielding articles
     (best-effort — its failure must never block the seen-ledger write)

After all messages are sent successfully, records the shown articles AND the twins the
send-time dedup dropped in seen_articles.json, so neither reappears in a future brief.
Then (best-effort, after the ledger) records each delivered article's message id in
briefs/<date>.json so fetch_rss can read the reader's reactions on it.
"""

import html
import json
import os
import re
import sys
import time
from datetime import datetime, timezone

import requests

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from article_id import (article_hashes, legacy_hash, deep_tokens,  # noqa: E402
                        same_story, story_tokens, _slots)
from cards import SECTIONS  # noqa: E402
try:        # briefs/<date>.json manifest for reaction ratings; optional (see record step)
    import feedback  # noqa: E402
except Exception as _e:                         # noqa: BLE001
    print(f"[WARN] feedback.py unavailable ({type(_e).__name__}: {_e})", file=sys.stderr)
    feedback = None

# ── Config ───────────────────────────────────────────────────────────────────

BASE_DIR          = os.path.expanduser("~/.hermes/morning-brief")
DEFAULT_CHANNEL   = "1499972245437550602"
ENV_FILE          = os.path.expanduser("~/.hermes/.env")


def _load_env_value(name: str) -> str:
    """Read KEY=value from ~/.hermes/.env (the cron scheduler scrubs secrets from the
    child environment, so this file — not os.environ — is the live source)."""
    try:
        with open(ENV_FILE) as f:
            for line in f:
                if line.startswith(name + "="):
                    return line.split("=", 1)[1].strip().strip('"\'')
    except OSError:
        pass
    return ""


# Resolution order, applied independently per setting: environment first, then
# ~/.hermes/.env, then the built-in default.
#
# Previously the .env read was gated on `if not DISCORD_BOT_TOKEN`, and inside it
# CHANNEL_ID was overwritten unconditionally from DISCORD_HOME_CHANNEL — so an explicit
# DISCORD_BRIEF_CHANNEL_ID was honoured only when the bot token happened to be exported
# too, and silently ignored on the live cron path (which has neither). DISCORD_BRIEF_
# CHANNEL_ID was also never looked for in .env at all, despite being the documented
# override. Both settings now resolve the same way, so the documented knob works.
DISCORD_BOT_TOKEN = os.environ.get("DISCORD_BOT_TOKEN", "") or _load_env_value("DISCORD_BOT_TOKEN")
CHANNEL_ID        = (os.environ.get("DISCORD_BRIEF_CHANNEL_ID", "")
                     or _load_env_value("DISCORD_BRIEF_CHANNEL_ID")
                     or os.environ.get("DISCORD_HOME_CHANNEL", "")
                     or _load_env_value("DISCORD_HOME_CHANNEL")
                     or DEFAULT_CHANNEL)

INPUT_FILE        = os.path.join(BASE_DIR, "articles_summarized.json")
SEEN_FILE         = os.path.join(BASE_DIR, "seen_articles.json")
FEED_HEALTH_FILE  = os.path.join(BASE_DIR, "feed_health.json")
DEAD_AFTER_FAILURES = 3      # mirror of fetch_rss.py — a feed "dead" after N failed runs
ZERO_YIELD_AFTER_RUNS = 3    # mirror of fetch_rss.py — fetches OK but yields nothing usable
MAX_AGE_DAYS      = 7
MONTHS            = ["Jan","Feb","Mar","Apr","May","Jun",
                     "Jul","Aug","Sep","Oct","Nov","Dec"]
WEEKDAYS          = ["Mon","Tue","Wed","Thu","Fri","Sat","Sun"]
# Section separator: a line holding only U+2800 (Braille blank). Discord treats it
# as a printable char so it survives trimming and renders as an empty row — unlike
# a plain blank line (collapsed) or "---" (a heavy horizontal rule). Prefixed with
# \n so it sits on its own line at the end of a section's last message.
SECTION_SEP       = "\n⠀"

# ── Discord send limits / retry (post_message) ─────────────────────────────────
# Discord rejects message content over 2000 chars (code 50035) and empty content
# (code 50006). The brief fires up to ~17 POSTs in a burst, so a transient 429 rate
# limit or 5xx is expected occasionally — retry those (honoring Retry-After)
# rather than aborting the whole brief mid-send (which would also skip seen-
# tracking and cause duplicate re-sends next run).
DISCORD_CONTENT_LIMIT = 2000     # hard char limit on a Discord message's content
EMBED_DESC_LIMIT      = 4096     # …and on an embed's description
LINE_CHARS            = 240      # one card line, before escaping
POST_RETRIES          = 4        # extra attempts after the first (transient only)
POST_BACKOFF_SECONDS  = 1.0      # linear backoff when Retry-After is absent
RETRY_AFTER_CAP       = 10.0     # never wait longer than this on a 429
TRANSIENT_DISCORD_HTTP = {429, 500, 502, 503, 504}
# Ledger retention. Twins removed by the send-time dedup get a SHORTER window than
# articles we actually showed: recording them is what stops the dropped copy being
# promoted as "new" on a later run. This shorter window only governs the twin's identity
# hashes, and only for twins dropped HERE (a rare backstop path since 1.10): the
# fetch-side hold-back matches ledger entries by url for the full week regardless, so a
# twin — true or false — is effectively suppressed for MAX_AGE_DAYS either way. That is
# the trade-off for never re-showing a true twin on day 4 (same-story precision measured
# ~85-90% at the gate). Fetch-side cluster twins are recorded with MAX_AGE_DAYS directly. Note fetch_rss
# reads the ledger ~40 s before the send stamps it, and runs jitter by ~1 min, so an
# N-day window suppresses N or N-1 runs — shortening it is how resurfacing happened.
DEDUPED_TWIN_TTL_DAYS = 3
# A chained cluster member (fetch_rss deduplicate `_chained`, 1.13): same story as one of
# the shown article's direct twins, not as the shown article itself. Recorded by identity
# only (`"kind": "chained"`, no story words, so it never joins the hold-back set). It
# was published BEFORE the story was shown, so by the third run it is past the 48 h
# recency boost and competes at x1. This window covers the runs where it would otherwise
# out-rank fresh news, without hiding a wrongly chained story for the whole week.
CHAINED_TTL_DAYS = 3
# Never prune below this many of the most recent entries, whatever the clock says.
# A single run with a forward-skewed clock (e.g. before NTP sync after a boot) computes
# a cutoff newer than every real entry and wipes the ledger, and the next correctly-timed
# run then re-sends a week of stories. Age-pruning is the normal path; this is the floor.
# (The Pi does have an RTC and NTP; this is cheap insurance, not a known failure.)
MIN_LEDGER_ENTRIES = 200
# Wall-clock budget for the whole send, mirroring summarize.py's STEP_BUDGET_SECONDS.
# Worst case for ONE message is 5 attempts x (10s connect + 15s read) + 4 x a 10s capped
# Retry-After ~= 165s, so a single rate-limited message could approach — and two could
# exceed — the wrapper's 240s send step timeout, and
# and a SIGKILL there is the worst place for one: the messages are already delivered but
# save_seen_articles never runs, so the entire brief re-sends next run. Bound the retry
# waits by the remaining budget instead, and give up on a message rather than the ledger.
SEND_BUDGET_SECONDS = 195
_SEND_DEADLINE = [float("inf")]

def _dlen(text: str) -> int:
    """Length as Discord counts it — UTF-16 code units, not Python code points.

    Astral characters (emoji, some CJK extensions) are 2 units each, so a message of
    1,852 Python chars can be 3,652 units and get rejected with code 50035 — a
    non-transient 4xx that aborts the brief mid-send. Counting the way the server does
    removes the question. For BMP-only text (the overwhelming majority) this equals
    len(text).
    """
    return len(text) + sum(1 for ch in text if ord(ch) > 0xFFFF)

# ── Deduplication ─────────────────────────────────────────────────────────────

def _worth(art: dict) -> tuple:
    return (art.get("_num_sources", 1), art.get("_fit", 0), art.get("_score", 0))

def dedup_stories(stories: list) -> list:
    """Backstop: drop a card that is the same story (article_id.same_story) as a better one.
    editor.select already skips these, so a [DEDUP] line means articles_summarized.json came
    from somewhere else — an older step or a hand edit. The order is kept."""
    kept = []
    for art in sorted(stories, key=_worth, reverse=True):
        twin = next((k for k in kept if same_story(art, k)), None)
        if twin:
            print(f"[DEDUP] Dropping duplicate: '{str(art.get('title'))[:60]}' "
                  f"(same story as '{str(twin.get('title'))[:60]}')", file=sys.stderr)
        else:
            kept.append(art)
    ids = {id(a) for a in kept}
    return [a for a in stories if id(a) in ids]

# ── Formatting helpers ─────────────────────────────────────────────────────────

def format_date(dt: datetime) -> str:
    return f"{WEEKDAYS[dt.weekday()]} {dt.day} {MONTHS[dt.month - 1]}"

def _escape_plain(text: str) -> str:
    """Escape Markdown metacharacters in a short plain-text fragment (e.g. a feed name).

    A feed named `Ars_Technica` used to terminate the italic wrapper on the feed-health
    line mid-sentence."""
    out = re.sub(r"\s+", " ", text or "").strip()
    for ch in ("\\", "`", "*", "_", "~", "|"):
        out = out.replace(ch, "\\" + ch)
    return out

def dead_feeds_line() -> str:
    """One-line feed-health notice for the brief, or '' if all feeds are healthy.

    Reads feed_health.json (written by fetch_rss.py). A feed counts as dead after
    DEAD_AFTER_FAILURES consecutive failed runs. A feed that fetches fine but has
    produced no usable (non-teaser) article for ZERO_YIELD_AFTER_RUNS runs is reported
    as a COUNT only — those are long-lived conditions (a permanently teaser-only feed),
    so naming them daily would be noise; the names go to stderr from fetch_rss and to
    feed_health.json. Surfaced so feed rot is visible where the brief is read; run
    feed_doctor.py to get verified replacements.
    """
    if not os.path.exists(FEED_HEALTH_FILE):
        return ""
    try:
        with open(FEED_HEALTH_FILE) as f:
            health = json.load(f)
    except (ValueError, OSError):   # incl. UnicodeDecodeError from a truncated write
        return ""
    if not isinstance(health, dict):
        return ""
    def _as_int(value, default=0):
        """A hand-edited/foreign feed_health.json can hold a string or null, and comparing
        that to an int raised TypeError — here, AFTER every message had been delivered and
        before the ledger write, i.e. the one place this function must never fail."""
        try:
            return int(value)
        except (TypeError, ValueError):
            return default

    dead = sorted(name for name, v in health.items()
                  if isinstance(v, dict)
                  and _as_int(v.get("consecutive_failures")) >= DEAD_AFTER_FAILURES)
    zero_yield = sorted(name for name, v in health.items()
                        if isinstance(v, dict) and name not in dead
                        and _as_int(v.get("consecutive_zero_yield")) >= ZERO_YIELD_AFTER_RUNS)
    if not dead and not zero_yield:
        return ""

    parts = []
    if dead:
        # Cap both the name count AND each name's length: 12 pathologically long feed
        # names reached 5,008 chars, which post_message then clipped (non-fatal, but
        # the notice lost its tail and dry-run never counted it).
        shown = [_escape_plain(n)[:40] for n in dead[:12]]
        names = ", ".join(shown) + (f" +{len(dead) - 12} more" if len(dead) > 12 else "")
        parts.append(f"{len(dead)} source(s) down — {names}")
    if zero_yield:
        parts.append(f"{len(zero_yield)} fetching OK but yielding nothing usable")
    line = (f"🩺 _Feed health: {'; '.join(parts)}. "
            f"Ask Claude to run `feed_doctor.py` for verified replacements._")
    if _dlen(line) > DISCORD_CONTENT_LIMIT:
        line = line[:DISCORD_CONTENT_LIMIT - 2].rstrip() + "_"
    return line

# Markdown/link metacharacters escaped in an untrusted title. `\` is first so the
# escapes added for the others aren't themselves re-escaped. Escaping `[` and `]`
# alone prevents any masked-link `[label](url)` from forming in the title, so `(`/`)`
# are deliberately NOT escaped (avoids ugly backslashes on legit parenthetical
# headlines). `<`/`>` neutralize autolink/mention angle-bracket syntax.
_TITLE_META = ("\\", "`", "*", "_", "[", "]", "<", ">")
# A title long enough to fill a message on its own leaves no room for the closing
# `](<url>)**`, so post_message's last-resort truncation would cut the link's markdown
# in half and Discord would render a raw unterminated `**[`. No live feed does this,
# but the title is untrusted input.
MAX_TITLE_CHARS = 300
MAX_URL_CHARS   = 500

def _safe_url(url: str) -> str:
    """Make an untrusted feed URL safe to interpolate into `](<url>)`.

    The URL comes from the same untrusted RSS item as the title, but only the title was
    escaped: a `>` in the URL closed the angle bracket early and everything after it
    became live Markdown, so a crafted link could inject a clickable masked link into
    the brief (`…/a>)** CLICK [FREE BITCOIN](<https://evil>)`). Percent-encode the
    characters that can break out, drop whitespace, and refuse a non-http(s) scheme.
    """
    url = re.sub(r"\s+", "", url or "")
    if not url.lower().startswith(("http://", "https://")):
        return ""
    for ch, enc in (("<", "%3C"), (">", "%3E"), ("(", "%28"), (")", "%29"),
                    ("[", "%5B"), ("]", "%5D"), ("`", "%60"), ("\\", "%5C")):
        url = url.replace(ch, enc)
    return url[:MAX_URL_CHARS]

def format_headline(title: str, url: str, bracket: bool = True) -> str:
    """Return bolded inline link: **[title](<url>)** — or (url) without the angle brackets
    for an embed (bracket=False), where Discord never unfurls a link.

    Angle brackets around the URL are REQUIRED for Discord link-preview suppression.
    Without them, Discord auto-scrapes simonwillison.net and similar URLs even when
    embeds=[]/flags:4 are set in the API payload.

    BOTH fields are untrusted feed text (some feeds — e.g. Reddit self-posts — carry
    user-submitted titles, and the link is equally attacker-controllable). The title is
    decoded (&#8217; etc.), whitespace/newlines are collapsed to one line, length-capped,
    then every Markdown/link metacharacter is escaped; the URL is run through _safe_url.
    Together they ensure a crafted item cannot break out of the link label, inject a
    masked/phishing link (`x](<evil>)`), or forge extra lines/sections. The escape runs
    AFTER html.unescape so an entity-encoded payload (`&#91;` → `[`) can't slip through.
    Pings are additionally blocked by allowed_mentions on every POST.
    """
    escaped = html.unescape(title or "")
    # Drop the section-separator glyph for the same reason _defang_untrusted does: it is
    # what makes a section boundary meaningful, so untrusted text must never carry it.
    escaped = escaped.replace("\u2800", " ")
    escaped = re.sub(r"\s+", " ", escaped).strip()
    if len(escaped) > MAX_TITLE_CHARS:
        escaped = escaped[:MAX_TITLE_CHARS].rsplit(" ", 1)[0] + "…"
    for ch in _TITLE_META + (() if bracket else ("~", "|")):
        escaped = escaped.replace(ch, "\\" + ch)
    if not bracket:                     # a card headline is model-written: defang it like a fact line
        escaped = _defang_untrusted(escaped)
    safe_url = _safe_url(url)
    if not safe_url:
        # No usable link. The title still goes out as plain message content, so defang
        # any bare URL inside it: without the `](<…>)` wrapper there is nothing else
        # suppressing an autolink, and an item that supplies no <link> (legal Atom —
        # fetch_rss then falls back to entry.id, e.g. a `tag:` URI) can put an
        # attacker's URL straight into the headline. Caught at the terminal gate.
        escaped = escaped.replace("://", ":" + "​" + "//")
        return f"**{escaped}**"
    return f"**[{escaped}](<{safe_url}>)**" if bracket else f"**[{escaped}]({safe_url})**"

def _defang_untrusted(text: str) -> str:
    """Neutralize injection in free-text summary (LLM output over untrusted article
    content).

    Three classes of injection, all reachable because the summary is model output over
    attacker-controllable article text:
      - clickable links: break masked-link `](` and bare-autolink `://` with a
        zero-width space so a crafted summary can't inject a phishing link;
      - pings: `@everyone`/`@here` (belt-and-suspenders — allowed_mentions already
        blocks these server-side);
      - FORGED STRUCTURE: the summary was the only untrusted field never collapsed to
        one line, so a newline plus `### Must-read news` / `• **…**` / the U+2800
        section separator let it fabricate a whole extra section of the brief. Collapse
        all whitespace (summaries are a single paragraph by construction) and strip the
        separator glyph, which is what makes the section boundaries meaningful.
    """
    zwsp = "​"
    text = (text or "").replace("⠀", " ")
    text = re.sub(r"\s+", " ", text).strip()
    text = text.replace("](", "]" + zwsp + "(").replace("://", ":" + zwsp + "//")
    text = text.replace("@everyone", "@" + zwsp + "everyone").replace("@here", "@" + zwsp + "here")
    return text

def card_line(text: str) -> str:
    """One line of model-written card text, safe for Discord. Paired **bold** marks are kept;
    every other piece of Markdown is escaped, then links, pings and line breaks defanged."""
    t = html.unescape(str(text or "")).replace("\u2800", " ")
    t = re.sub(r"\s+", " ", t).strip()[:LINE_CHARS]
    parts = t.split("**")
    if len(parts) % 2 == 0:             # an unpaired mark
        parts = ["".join(parts)]
    escaped = []
    for part in parts:
        for ch in _TITLE_META + ("~", "|"):
            part = part.replace(ch, "\\" + ch)
        escaped.append(part)
    return _defang_untrusted("**".join(escaped))

# ── Discord send ───────────────────────────────────────────────────────────────

def _retry_after_seconds(resp) -> float | None:
    """Discord's requested rate-limit wait, from the JSON body 'retry_after'
    (seconds) or the Retry-After header. Capped so a bad value can't stall cron.
    Returns None if unavailable."""
    try:
        body = resp.json()
        if isinstance(body, dict) and body.get("retry_after") is not None:
            return min(float(body["retry_after"]), RETRY_AFTER_CAP)
    except (ValueError, TypeError):
        pass
    hdr = resp.headers.get("Retry-After")
    if hdr:
        try:
            return min(float(hdr), RETRY_AFTER_CAP)
        except ValueError:
            return None
    return None

def _bounded_wait(seconds: float) -> float:
    """Clip a retry sleep to the remaining send budget (never negative).

    A NaN `retry_after` used to propagate through min()/max() and collapse the wait to
    0.0, turning an honoured backoff into an instant re-hammer; treat it as the default.
    """
    if seconds != seconds:                      # NaN
        seconds = POST_BACKOFF_SECONDS
    return max(0.0, min(seconds, _SEND_DEADLINE[0] - time.monotonic()))

def post_message(url: str, headers: dict, payload: dict, fatal: bool = True) -> str:
    """POST to Discord API. Returns message ID on success.

    Retries TRANSIENT failures — HTTP 429 (honoring Retry-After), 5xx, and network
    errors — up to POST_RETRIES times with backoff, so a routine rate-limit doesn't
    abort the brief mid-send. A non-transient 4xx (or exhausted retries) is fatal
    and exits WITHOUT recording seen articles, so the brief is re-sent next run
    rather than silently marked delivered. Content is truncated to Discord's
    2000-char limit as a last-resort guard against a 50035 rejection.

    fatal=False makes a failed send best-effort (log to stderr, return None instead of
    sys.exit) — used for the optional trailing feed-health notice, whose failure must
    NOT abort before save_seen_articles (which would re-send the already-delivered brief).
    """
    def _giveup(msg: str):
        print(msg, file=sys.stderr)
        if fatal:
            sys.exit(1)
        return None

    content = payload.get("content", "")
    if isinstance(content, str) and _dlen(content) > DISCORD_CONTENT_LIMIT:
        out = content
        while out and _dlen(out) > DISCORD_CONTENT_LIMIT - 1:
            out = out[: max(1, int(len(out) * (DISCORD_CONTENT_LIMIT - 1) / max(1, _dlen(out))))]
        payload = {**payload, "content": out.rstrip() + "…"}

    last_err = "unknown error"
    for attempt in range(POST_RETRIES + 1):
        # Stop retrying once the send budget is gone: a SIGKILL mid-burst leaves the
        # brief delivered and the ledger unwritten (duplicate brief next run), so it is
        # strictly better to give up on THIS message while the process still lives to
        # write the ledger.
        if time.monotonic() > _SEND_DEADLINE[0]:
            return _giveup(f"[ERROR] send budget exhausted after {attempt} attempt(s): "
                           f"{last_err}")
        try:
            remaining = _SEND_DEADLINE[0] - time.monotonic()
            resp = requests.post(url, headers=headers, json=payload,
                                 timeout=(10, max(1.0, min(15.0, remaining))))
        except requests.exceptions.RequestException as e:
            last_err = f"network error: {e}"
            if attempt < POST_RETRIES:
                time.sleep(_bounded_wait(POST_BACKOFF_SECONDS * (attempt + 1)))
                continue
            return _giveup(f"[ERROR] Sending to Discord failed after {POST_RETRIES + 1} attempts: {last_err}")

        if resp.status_code in TRANSIENT_DISCORD_HTTP:
            last_err = f"HTTP {resp.status_code}"
            if attempt < POST_RETRIES:
                wait = _retry_after_seconds(resp)
                time.sleep(_bounded_wait(wait if wait is not None
                                         else POST_BACKOFF_SECONDS * (attempt + 1)))
                continue
            return _giveup(f"[ERROR] Discord {last_err} after {POST_RETRIES + 1} attempts: {resp.text}")

        if resp.status_code >= 400:
            return _giveup(f"[ERROR] Discord HTTP {resp.status_code}: {resp.text}")
        if not (200 <= resp.status_code < 300):
            # A 1xx/3xx is not a delivery. Treating "anything under 400" as success would
            # record the articles as seen although Discord never received the message.
            return _giveup(f"[ERROR] Discord returned an unexpected "
                           f"{resp.status_code}; not treating as delivered")

        # Parse INSIDE the try: a 2xx with a non-JSON body (a Cloudflare interstitial, a
        # 204) raises requests' JSONDecodeError, which is a RequestException — it was
        # simply being raised outside the only handler, so it escaped post_message
        # entirely, after the message had already been delivered.
        try:
            data = resp.json()
        except ValueError:
            # Delivered, but we can't read the id. Treat as success: the alternative is
            # aborting the brief (and the ledger write) over an unreadable receipt.
            print(f"[WARN] Discord returned {resp.status_code} with an unparseable body; "
                  f"treating the send as delivered.", file=sys.stderr)
            return "unknown"
        if isinstance(data, dict) and data.get("code") not in (0, None):
            code = data["code"]
            msg  = data.get("message", "(no message)")
            return _giveup(f"[ERROR] Discord API error {code}: {msg}")

        return data.get("id", "unknown") if isinstance(data, dict) else "unknown"

# ── Message assembly (shared by send AND dry-run) ──────────────────────────────
# One builder, two consumers. Previously send_messages assembled the real messages
# while dry_run printed one contiguous stream — so --dry-run modelled neither the
# chunking nor the 2000-char limit, and a brief the live path would silently truncate
# looked perfectly healthy in dry run. Since --dry-run is the only way to validate this
# script without posting, that divergence made the safe check the useless one.

def build_card(art: dict, section_title: str, colour: int) -> dict:
    """One story's embed: linked headline, its facts, the source."""
    lines = [format_headline(art.get("headline") or art.get("title", ""), art.get("url", ""),
                             bracket=False)]
    lines += [f"• {line}" for line in (card_line(f) for f in art.get("facts") or []) if line]
    source = _defang_untrusted(_escape_plain(str(art.get("source") or "")))[:80]
    if source:
        lines.append(f"-# {source}")
    embed = {"color": colour, "description": "\n".join(lines)[:EMBED_DESC_LIMIT]}
    if section_title:
        embed["title"] = section_title
    return embed

def build_messages(stories: list, skipped_line: str = "", status: str = "ok") -> list:
    """Return the exact messages the brief will send, as (label, payload, articles).

    `articles` is what that message displays — used to record only the stories that
    actually reached Discord if a send is cut short (see send_messages).
    """
    date_str = format_date(datetime.now())
    notes = [skipped_line] if skipped_line else []
    if status == "failed":
        notes.append("⚠ the model check failed: keyword picks only")
    elif status == "partial":
        notes.append("⚠ part of the model check failed")
    footer = " · ".join(notes)[:2000]

    if not stories:
        content = f"## ☀️ {date_str} · no stories today" + (f"\n-# {footer}" if footer else "")
        return [("header (empty)", {"content": content}, [])]

    looks = {key: (title, colour) for key, title, colour in SECTIONS}
    messages, previous = [], None
    for idx, art in enumerate(stories):
        section = art.get("_section")
        title, colour = looks.get(section, looks["industry"])
        embed = build_card(art, title if section != previous else "", colour)
        previous = section
        payload = {"embeds": [embed]}
        if idx == 0:
            count = len(stories)
            payload["content"] = (f"## ☀️ {date_str} · {count} "
                                  f"{'story' if count == 1 else 'stories'}")
        if idx == len(stories) - 1 and footer:
            embed["footer"] = {"text": footer}
        messages.append((f"story {idx + 1}/{len(stories)}", payload, [art]))
    return messages

def _payload_size(payload: dict) -> int:
    embed = (payload.get("embeds") or [{}])[0]
    return _dlen(payload.get("content", "")) + _dlen(embed.get("description", ""))

def send_messages(stories: list, skipped_line: str = "", status: str = "ok",
                  dropped_at_send: list = None, held_retellings: list = None,
                  event_repeats: list = None) -> None:
    if not DISCORD_BOT_TOKEN:
        print("[ERROR] DISCORD_BOT_TOKEN not found.", file=sys.stderr)
        sys.exit(1)

    # Arm the send budget before the first POST (see SEND_BUDGET_SECONDS).
    _SEND_DEADLINE[0] = time.monotonic() + SEND_BUDGET_SECONDS

    url     = f"https://discord.com/api/v10/channels/{CHANNEL_ID}/messages"
    headers = {
        "Authorization": f"Bot {DISCORD_BOT_TOKEN}",
        "Content-Type":  "application/json",
        "User-Agent":    "DiscordBot (hermes-agent/1.0)",
    }
    # NO flags:4 (SUPPRESS_EMBEDS) here: it would hide the cards themselves. A link inside an
    # embed never unfurls, and the headers and notices carry no links.
    # allowed_mentions:{"parse":[]} blocks ALL mention parsing server-side, so a crafted
    # feed title / model line containing @everyone/@here/<@&role> can never ping this
    # channel (complements the metachar escaping in format_headline / card_line).
    base_payload = {"allowed_mentions": {"parse": []}}

    # Discord nonce, the SAME across every retry of one message and unique per run:
    # post_message retries a read timeout / 5xx, but a POST Discord already accepted
    # would be created twice. With enforce_nonce, Discord returns the existing message
    # for a repeated nonce instead of posting a duplicate. (≤ 25 chars.)
    run_tag = "mb%d" % (int(time.time()) % 10**9)       # per run, so a manual re-run posts
    delivered, failed_at = [], None
    rated_msgs = []                     # (message id, section, article) for feedback.py
    for idx, (label, payload, carried) in enumerate(
            build_messages(stories, skipped_line, status)):
        # fatal=False so a failure cannot skip the ledger write below; we stop sending
        # and record what did land.
        msg_id = post_message(url, headers,
                              {**base_payload, **payload,
                               "nonce": f"{run_tag}{idx:02d}", "enforce_nonce": True},
                              fatal=False)
        if msg_id is None:
            failed_at = label
            print(f"  ✗ {label} FAILED — stopping; recording only what was delivered",
                  file=sys.stderr)
            break
        delivered.extend(carried)
        rated_msgs += [(msg_id, a.get("_section", ""), a) for a in carried]
        print(f"  ✓ {label} sent ({_payload_size(payload)} units). ID: {msg_id}")

    # Feed-health notice (only when one or more feeds are persistently down or have
    # stopped yielding usable articles). Best-effort (fatal=False): this trailing,
    # non-essential notice must never abort before save_seen_articles below — a failure
    # here would otherwise re-send the entire already-delivered brief next run.
    health_line = dead_feeds_line()
    if health_line:
        msg_id = post_message(url, headers,
                              {**base_payload, "content": f"{SECTION_SEP}\n{health_line}",
                               "nonce": f"{run_tag}hn", "enforce_nonce": True},
                              fatal=False)
        print(f"  ✓ Feed-health notice sent. ID: {msg_id}" if msg_id
              else "  ⚠ Feed-health notice failed to send (non-fatal; brief already delivered)")

    # Record the articles that were actually delivered. A twin is a duplicate of something
    # we showed, so it is recorded exactly when EVERY story message landed.
    all_articles_delivered = len(delivered) == len(stories)
    twins = list(dropped_at_send or []) if all_articles_delivered else []
    # The other members of each DELIVERED article's fetch-side cluster (fetch_rss
    # deduplicate `_twins`): the same story, never shown. Recording them lets the hold-back
    # catch a chained member tomorrow that doesn't match the shown copy itself.
    twins += [t for a in delivered for t in _dict_items(a, "_twins")]
    # Re-tellings fetch_rss held back today (they carry `_strong` → MAX_AGE_DAYS): recorded
    # once anything was delivered, so each stays held for its OWN eligible life.
    if delivered:
        twins += [t for t in (held_retellings or []) if isinstance(t, dict)]
    # Chained members of each delivered article's cluster (fetch_rss `_chained`): never
    # shown and not a match for the shown copy, so the hold-back can't be relied on to
    # catch them tomorrow — they're recorded by identity (see CHAINED_TTL_DAYS).
    chained = [c for a in delivered for c in _dict_items(a, "_chained")]
    # Repeats the model check dropped (same_event.py): same identity-only record, and only
    # when the whole brief landed — one of them may repeat a story that didn't.
    if all_articles_delivered and delivered:
        chained += [c for c in (event_repeats or []) if isinstance(c, dict)]
    recorded = save_seen_articles(delivered, [], twins, chained)
    print(f"✓ Recorded {recorded} articles to seen list "
          f"({len(delivered)} delivered, {len(twins)} twins, {len(chained)} chained)")
    # Reader-ratings manifest: AFTER the ledger (which is what prevents a duplicate brief)
    # and best-effort — a failure here only means these messages can't be rated.
    try:
        n_rec = feedback.record_brief(rated_msgs, CHANNEL_ID) if feedback else 0
        print(f"✓ Recorded {n_rec} article message(s) for reaction ratings")
    except Exception as e:                      # noqa: BLE001
        print(f"[WARN] ratings manifest not written ({type(e).__name__}: {e}); "
              f"today's brief can't be rated by reaction", file=sys.stderr)
    # Every message carries a story (or, on an empty day, is the whole brief), so any failure
    # is worth the wrapper's alert. The feed-health notice above is the one exception.
    if failed_at is not None:
        print(f"[ERROR] brief incomplete — failed at {failed_at}; the undelivered stories "
              f"remain unrecorded and will be re-sent next run.", file=sys.stderr)
        sys.exit(1)

def dry_run(stories: list, skipped_line: str = "", status: str = "ok",
            dropped_at_send: list = None, held_retellings: list = None,
            event_repeats: list = None) -> None:
    """Print the EXACT messages send_messages would post, with their sizes.

    Uses the same build_messages() the live path uses.
    """
    print("=== DRY RUN (messages as they would be posted) ===\n")
    messages = build_messages(stories, skipped_line, status)
    over = 0
    for i, (label, payload, _carried) in enumerate(messages, 1):
        content = payload.get("content", "")
        flag = ""
        if _dlen(content) > DISCORD_CONTENT_LIMIT:
            flag = (f"  !! OVER LIMIT by {_dlen(content) - DISCORD_CONTENT_LIMIT}"
                    f" — would be truncated")
            over += 1
        print(f"--- message {i}/{len(messages)}: {label} "
              f"({_payload_size(payload)} units){flag}")
        if content:
            print(content)
        for embed in payload.get("embeds") or []:
            if embed.get("title"):
                print(f"[card title] {embed['title']}")
            print(f"[card #{embed.get('color', 0):06X}]")
            print(embed.get("description", ""))
            if embed.get("footer"):
                print(f"[card footer] {embed['footer']['text']}")
        print()
    health_line = dead_feeds_line()
    n_messages = len(messages)
    if health_line:
        # Render the EXACT content send_messages posts, separator included — measuring
        # the bare line under-reported it by 3 units and left it out of the total.
        notice = f"{SECTION_SEP}\n{health_line}"
        note = ""
        if _dlen(notice) > DISCORD_CONTENT_LIMIT:
            note = "  !! OVER LIMIT — post_message would truncate"
            over += 1
        n_messages += 1
        print(f"--- message {n_messages}/{n_messages}: feed-health notice "
              f"({_dlen(notice)} units, best-effort){note}")
        print(notice)
        print()
    print(f"would post {n_messages} message(s)"
          + (f" — {over} OVER the {DISCORD_CONTENT_LIMIT}-char limit" if over else "")
          + f"; would record {len(stories)} shown + "
            f"{len(dropped_at_send or [])} deduped-at-send + "
            f"{sum(len(_dict_items(a, '_twins')) for a in stories)}"
            f" cluster-twin + {len(held_retellings or [])} held re-telling + "
            f"{sum(len(_dict_items(a, '_chained')) for a in stories)}"
            f" chained + {len(event_repeats or [])} judged-repeat article(s) as seen")
    print(f"channel: {CHANNEL_ID}  token loaded: {bool(DISCORD_BOT_TOKEN)}")
    print("=== END DRY RUN ===")

# ── Seen article tracking ─────────────────────────────────────────────────────

def _entry_ts(entry: dict) -> float:
    """A ledger entry's timestamp as a float, or 0.0 if it is missing/garbage.

    The READER already coerced defensively; the WRITER did not, and compared `ts`
    straight against a float during the prune. A hand-edited or partially-written
    ledger carrying `ts: null` / `"2026-09-14"` / a dict therefore raised TypeError
    *after* every Discord message had been delivered — so the ledger never got written
    and the entire brief was re-sent the next run.
    """
    try:
        ts = float(entry.get("ts", 0))
    except (TypeError, ValueError):
        return 0.0
    if ts != ts or ts in (float("inf"), float("-inf")):     # NaN / inf
        return 0.0
    # Clamp a future stamp to now (a clock that was skewed forward): such a run would otherwise
    # write entries that never expire and never prune — permanent suppression plus unbounded
    # growth. MIN_LEDGER_ENTRIES guards only the opposite direction.
    return min(ts, datetime.now(timezone.utc).timestamp())

def _dict_items(art, key: str) -> list:
    """The dicts in `art[key]` (`_twins` / `_chained`) — anything else is ignored. These are
    read AFTER delivery and before the ledger write, so a malformed value (a hand-edited
    articles.json) must not raise there: that would re-send the whole brief next run."""
    v = art.get(key) if isinstance(art, dict) else None
    return [t for t in v if isinstance(t, dict)] if isinstance(v, list) else []

def _entry_ttl(entry: dict) -> float:
    """A ledger entry's retention window in days, defaulting to MAX_AGE_DAYS.

    Coerced exactly the way `fetch_rss.load_seen_hashes` coerces it — the reader was
    already defensive here and the writer was not, so a malformed `ttl_days` raised
    inside the prune (i.e. after delivery) and cost the whole brief a re-send. The two
    sides MUST agree about what is expired.
    """
    try:
        ttl = float(entry.get("ttl_days", MAX_AGE_DAYS))
    except (TypeError, ValueError):
        return float(MAX_AGE_DAYS)
    if ttl != ttl or ttl < 0:                              # NaN / negative
        return float(MAX_AGE_DAYS)
    # Pre-1.10 twin (no `story`): full window — same rule as fetch_rss.load_seen_hashes.
    # A chained entry (1.13) has no `story` by design and keeps its own ttl.
    if "ttl_days" in entry and "story" not in entry and entry.get("kind") != "chained":
        return float(MAX_AGE_DAYS)
    return min(ttl, float(MAX_AGE_DAYS))

def _prune_ledger(entries: list, now_ts: float) -> list:
    """Drop entries past their retention window, keeping a most-recent floor.

    Per-entry `ttl_days` (used for deduped-at-send twins) overrides MAX_AGE_DAYS.
    MIN_LEDGER_ENTRIES is a clock-skew guard: one run with a forward-skewed clock computes a cutoff newer than every real entry, empties the
    ledger, and makes the next correct run re-send a week of stories.
    """
    kept = [e for e in entries
            if _entry_ts(e) >= now_ts - _entry_ttl(e) * 86400]
    if len(kept) < MIN_LEDGER_ENTRIES:
        by_recency = sorted(entries, key=_entry_ts, reverse=True)[:MIN_LEDGER_ENTRIES]
        kept_ids = {id(e) for e in kept}
        kept += [e for e in by_recency if id(e) not in kept_ids]
    return kept

def _own_slots(a: dict) -> dict:
    """{"slots": …} judged with the article's own body — carried from fetch_rss for
    twins / held re-tellings (they have no content here), computed for shown articles.
    Omitted when neither is available: flags judged WITHOUT a body would never mark a
    Title Case name, and the reader then can't fall back to the incoming body (lap-9
    gate: a twin's body-less flags held the Sonnet-after-Opus sequel)."""
    carried = a.get("_slots")
    if isinstance(carried, list):
        return {"slots": carried}
    body = a.get("content")
    if isinstance(body, str) and body.strip():
        return {"slots": [list(t) for t in _slots(a.get("title", ""), a.get("source"), body)]}
    return {}

def save_seen_articles(must_read: list, maybe_rel: list,
                       dropped_at_send: list = None, chained: list = None) -> int:
    """Record delivered articles in the seen ledger. Returns the number added.

    `dropped_at_send` is the articles the send-time dedup removed because they duplicate
    something in this brief. They MUST be recorded too: they were never shown, so they
    were never marked seen, while the twin that *was* shown is — so next run the dedup
    pair can't re-form and the duplicate is promoted and delivered as if it were a new
    story. Observed live: MacRumors' "Here's When iOS 27 Rolls Out in Every Time Zone"
    was dropped as a duplicate of "iOS 27 Available Tomorrow…", and only the latter
    reached the ledger.

    Every identity hash is stored (url / canonical title / legacy title|source) so the
    reader can match any of them — see article_id.py. Retention is per entry:
    MAX_AGE_DAYS for a shown story and for a fetch-side cluster twin (a dict carrying
    `_strong`), DEDUPED_TWIN_TTL_DAYS for a twin dropped by the send-time backstop.

    `chained` (1.13) is the shown stories' chained cluster members: recorded LAST, by
    identity only (`"kind": "chained"`, CHAINED_TTL_DAYS, no story words), so an article
    that is also a twin keeps its full twin entry.
    """
    os.makedirs(BASE_DIR, exist_ok=True)
    existing = []
    if os.path.exists(SEEN_FILE):
        try:
            with open(SEEN_FILE) as f:
                loaded = json.load(f)
            if isinstance(loaded, list):
                existing = [e for e in loaded if isinstance(e, dict)]
        except (ValueError, OSError):   # incl. UnicodeDecodeError
            existing = []

    now_ts = datetime.now(timezone.utc).timestamp()
    # `hash` stays the LEGACY title|source id so that reverting this change set leaves
    # a ledger the previous reader can still match (otherwise a rollback blinds the
    # 7-day dedup window and ships a week of duplicates). `hashes` carries the full
    # identity list that the current reader matches against. `ttl_days` lets a
    # deduped-at-send twin expire sooner than a story we actually showed.
    new_entries = [
        {"hash": legacy_hash(a), "hashes": article_hashes(a), "ts": now_ts,
         "title": a.get("title", ""), "source": a.get("source", ""),
         # url + story words let fetch_rss's hold-back run same_story against shown entries
         "url": a.get("url", "") if isinstance(a.get("url", ""), str) else "",
         "story": sorted(story_tokens(a))[:80],
         # the first 1,000 chars' words, for the deep same-story path (article_id
         # DEEP_CONTENT_CHARS); the window bounds the count, the cap only a malformed entry
         "story_deep": sorted(deep_tokens(a))[:300],
         # sequel-identifier flags of the title, judged with the article's OWN body, so the
         # hold-back compares like with like (article_id._slots; see fetch_rss._hold_grade)
         **_own_slots(a),
         **({} if ttl is None else {"ttl_days": ttl})}
        for a, ttl in ([(a, None) for a in list(must_read) + list(maybe_rel)]
                       # a cluster twin (has `_strong`) matched the shown story directly:
                       # full window, or it resurfaces on day 4 while still eligible
                       + [(a, MAX_AGE_DAYS if "_strong" in a else DEDUPED_TWIN_TTL_DAYS)
                          for a in (dropped_at_send or [])])
    ] + [
        {"hash": legacy_hash(a), "hashes": article_hashes(a), "ts": now_ts,
         "title": a.get("title", ""), "source": a.get("source", ""),
         "url": a.get("url", "") if isinstance(a.get("url", ""), str) else "",
         "kind": "chained", "ttl_days": CHAINED_TTL_DAYS}
        for a in (chained or []) if isinstance(a, dict)
    ]
    seen = set()
    for e in existing:
        # Only entries still INSIDE their retention window suppress a re-record — the
        # same test load_seen_hashes() applies. Using every stored entry meant an entry
        # kept alive only by the MIN_LEDGER_ENTRIES floor blocked the refresh of an
        # article the reader had already expired, so that article was re-delivered every
        # single run and never re-stamped.
        if _entry_ts(e) < now_ts - _entry_ttl(e) * 86400:
            continue
        if isinstance(e.get("hashes"), list):
            seen.update(h for h in e["hashes"] if isinstance(h, str))
        if isinstance(e.get("hash"), str):
            seen.add(e["hash"])
    added = 0
    for entry in new_entries:
        if seen.isdisjoint(entry["hashes"]):
            existing.append(entry)
            seen.update(entry["hashes"])
            added += 1

    existing = _prune_ledger(existing, now_ts)
    # Normalise before serializing: json.load ACCEPTS bare NaN/Infinity, and the coercers
    # above only sanitize for comparison — they never rewrite the entry. With
    # allow_nan=False the dump would then raise, after every message had been delivered.
    for e in existing:
        e["ts"] = _entry_ts(e)
        if "ttl_days" in e:
            e["ttl_days"] = _entry_ttl(e)

    # Atomic write: serialize to a temp file in the same dir, fsync, then os.replace
    # (atomic on POSIX). A SIGKILL from the cron watchdog mid-write can otherwise
    # truncate seen_articles.json; load_seen_hashes then reads it as empty and every
    # article from the last 7 days becomes re-eligible → a run of duplicate briefs.
    tmp = SEEN_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(existing, f, ensure_ascii=False, allow_nan=False)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, SEEN_FILE)
    return added

# ── Main ──────────────────────────────────────────────────────────────────────

def main():
    dry_run_mode = len(sys.argv) > 1 and sys.argv[1] == "--dry-run"

    try:
        with open(INPUT_FILE) as f:
            data = json.load(f)
    except FileNotFoundError:
        print(f"[ERROR] summarized articles not found: {INPUT_FILE} "
              f"(did summarize.py run?)", file=sys.stderr)
        sys.exit(1)
    except (json.JSONDecodeError, ValueError) as e:
        print(f"[ERROR] {INPUT_FILE} is not valid JSON ({e}) — a partial/corrupt "
              f"write; not sending.", file=sys.stderr)
        sys.exit(1)

    stories = data.get("stories") if isinstance(data, dict) else None
    if not isinstance(stories, list):
        print(f"[ERROR] {INPUT_FILE} has no story list (written by an older summarize.py?) "
              f"— not sending.", file=sys.stderr)
        sys.exit(1)
    stories = [a for a in stories if isinstance(a, dict)]
    status = data.get("editor") or "ok"
    skipped_line = str(data.get("skipped_line") or "")

    # Backstop dedup, same predicate as fetch_rss's clustering (article_id.same_story).
    displayed_before = list(stories)
    stories = dedup_stories(stories)
    # Dropped ones are duplicates of what we DO deliver, so they must be written to the seen
    # ledger or they resurface as "new" on a later run (see save_seen_articles).
    kept = {id(a) for a in stories}
    dropped_at_send = [a for a in displayed_before if id(a) not in kept]

    held_retellings = data.get("held_retellings")
    if not isinstance(held_retellings, list):
        held_retellings = []
    event_repeats = data.get("event_repeats")
    if not isinstance(event_repeats, list):
        event_repeats = []
    send = dry_run if dry_run_mode else send_messages
    send(stories, skipped_line, status, dropped_at_send, held_retellings, event_repeats)

if __name__ == "__main__":
    main()
