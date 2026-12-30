#!/usr/bin/env python3
"""
Step 2: pick today's stories and write their cards.

  1. editor.judge      — the model labels every shortlisted story: type, fit, section
  2. same_event        — one call drops stories already told, groups same-day retellings
  3. editor.select     — code picks: unwanted types out, ranked by outlets then fit, capped
  4. write_card        — headline + 2-3 facts per story, from the article's own text

Provider-agnostic: this script uses **whatever model Hermes Agent is currently configured
to use** — it reads `model.default` from `~/.hermes/config.yaml` and resolves the live
provider/base_url/api_key/api_mode via Hermes' `resolve_runtime_provider()`. There is no
hardcoded provider. When you switch models/providers (e.g. `hermes model`), this script
follows on the next run with no code change.

Input:  ~/.hermes/morning-brief/articles.json
Output: ~/.hermes/morning-brief/articles_summarized.json

Transport: uses only `requests` (the cron interpreter /usr/bin/python3 has no
openai/anthropic SDK). Two wire formats are supported, selected by api_mode:
  - "anthropic_messages" -> POST {base_url}/v1/messages   (e.g. MiniMax /anthropic)
  - "chat_completions"   -> POST {base_url}/chat/completions  (OpenAI-compatible)
"""

import asyncio
import json
import os
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor

import requests

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from article_id import AGGREGATOR_SOURCES   # noqa: E402
import cards     # noqa: E402
import editor    # noqa: E402
from bounded_http import (TooLarge, read_bounded,   # noqa: E402
                          request_bounded)
from excerpt import sentences as _sentences, strip_footer   # noqa: E402
from page_text import fetch_pages   # noqa: E402
try:        # the repeat check is optional: a broken module must never cost the brief
    import same_event  # noqa: E402
except Exception as _e:                         # noqa: BLE001
    print(f"[WARN] same_event.py unavailable ({type(_e).__name__}: {_e})", file=sys.stderr)
    same_event = None

BASE_DIR    = os.path.expanduser("~/.hermes/morning-brief")
INPUT_FILE  = os.path.join(BASE_DIR, "articles.json")
OUTPUT_FILE = os.path.join(BASE_DIR, "articles_summarized.json")

# Hermes Agent source tree — provides the config + runtime-provider resolvers.
# These import cleanly under /usr/bin/python3 (they do NOT require the openai SDK).
HERMES_AGENT_DIR = os.path.expanduser("~/.hermes/hermes-agent")

CONCURRENT_LIMIT = 8           # card calls in flight (up to 15 stories: two waves)
REQUEST_TIMEOUT  = 45          # per-socket read timeout for one POST
CONNECT_TIMEOUT  = 10          # separate connect timeout (a dead host fails fast)
# Hard wall-clock budget for ALL model calls, enforced inside the retry loop.
#
# Without it the retry arithmetic overran the wrapper's 200s step timeout: with the
# original 60s read timeout, 3 attempts budgeted 184.5s, and a provider that 400s
# slowly (triggering the feature-downgrade re-post) measured 243.7s on a real
# 8-article run. REQUEST_TIMEOUT is 45s now, but the budget is what guarantees it.
# Because the step is SIGKILLed *before* it writes anything, blowing the budget doesn't
# degrade the brief — it destroys it. With the deadline, a hung provider instead falls
# through to keyword picks and extractive cards and the brief still ships. bounded_http
# extends the same deadline over the request phase AND the body read, where a dripping
# provider hides.
STEP_BUDGET_SECONDS  = 150     # < STEP_TIMEOUT["summarize.py"] (200s) with margin to write
JUDGE_BUDGET_SECONDS = 50      # its slice: the repeat check (45) and the cards need the rest
# Retry an empty/failed summary call before giving up (#1). Today's "Summary
# unavailable" came from an intermittent empty model response — a single retry
# recovers it. Permanent rejections (handled inside call_model) are not looped.
SUMMARY_RETRIES         = 2     # extra attempts after the first
SUMMARY_BACKOFF_SECONDS = 1.5   # linear backoff between attempts
# A chosen story with less feed text than this has its article page read first: the card's
# facts come from the article, and most feeds send only the opening.
SHORT_TEXT_CHARS    = 1500
PAGE_BUDGET_SECONDS = 15

# Inline reasoning wrapper emitted by some chat_completions models (stripped from
# the visible content). Anthropic-mode reasoning arrives as separate "thinking"
# blocks and is dropped during extraction instead.
THINK_RE = re.compile(r"<think>.*?</think>", re.DOTALL | re.IGNORECASE)
# A model truncated by max_tokens mid-thought emits an OPENING <think> with no closing
# tag. THINK_RE (non-greedy, close tag required) leaves it untouched, so the raw
# reasoning was non-empty, passed the "did we get text?" check without a retry, and was
# delivered verbatim to Discord. Drop an unterminated block too — but ONLY when it
# starts the response, which is the truncated-reasoning shape. Matching it anywhere
# swallowed legitimate prose: on an LLM-news brief, "Developers must strip the <think>
# tag…" lost everything after "the" (caught at the terminal gate).
UNTERMINATED_THINK_RE = re.compile(r"^\s*<think>(?!.*</think>).*\Z",
                                   re.DOTALL | re.IGNORECASE)


MAX_STRIP_CHARS = 40_000        # THINK_RE is O(n²) in the number of open tags

def strip_reasoning(text: str) -> str:
    """Remove complete <think>…</think> blocks AND an unterminated leading one.

    Input is length-capped first: THINK_RE is O(n²) in the count of `<think>` tokens
    (~24s at 140KB, ~95s at 280KB) and a real summary is ~2KB, so a body that large is junk
    not worth the step's budget. (UNTERMINATED_THINK_RE is `^`-anchored without MULTILINE,
    so it can only match at position 0 and is linear.)
    """
    text = (text or "")[:MAX_STRIP_CHARS]
    return UNTERMINATED_THINK_RE.sub("", THINK_RE.sub("", text)).strip()


# HTTP statuses worth retrying. A 401/403/404 will fail identically on every attempt —
# the old loop retried them 3× anyway (contradicting its own docstring), costing 3
# round-trips and 3× the timeout exposure per article on a bad API key. Everything 5xx
# IS retried, including the non-standard edge statuses a real deployment meets: 520-524
# (Cloudflare origin errors), 529 (Anthropic's documented `overloaded_error`), 598. An
# earlier version of this fix used a fixed allow-list and silently lost those.
RETRYABLE_CLIENT_HTTP = {408, 409, 429}

def _is_retryable(status: int) -> bool:
    return status >= 500 or status in RETRYABLE_CLIENT_HTTP

# Optional payload features, switched off if the provider rejects them with a 400.
# PROCESS-WIDE, not per-call. This does NOT make the first wave cheap: all 8 articles issue
# together, so on a run where the provider rejects `temperature` each of the 8 discovers it
# concurrently and re-posts (~16 POSTs for 8 articles, measured). What it buys is that the
# discovery isn't repeated by every later call in the process, and that a provider rejecting
# BOTH optional params still converges. Per-call state cost a re-post per article forever.
#
# Sharing it across the 8 concurrent workers needs care, and a first version of this
# change got it wrong: all 8 articles issue in one wave, so when the winner flipped a
# flag to False the other 7 evaluated "is this flag still on?" as False, skipped their
# own downgrade re-post, and returned "" — 7 of 8 summaries lost (measured 1/8 vs 8/8).
# The fix is to compare against a SNAPSHOT taken before the request: a 400 is worth
# re-posting whenever the effective feature set has changed since this attempt's
# payload was built, whether this thread changed it or another one did.
_FEAT = {"temperature": True, "thinking": True}

# Wall-clock deadline for all model calls, set once in main(). A one-element list so
# call_model reads the live value without a global statement.
_DEADLINE = [float("inf")]

RETRY_AFTER_CAP = 15.0          # never wait longer than this on a 429
# A summary response is ~2KB. 1MB was 2.5x too permissive: the O(n²) <think> regexes
# below take ~24s on a 140KB body and ~95s on 280KB, so a single oversized-but-accepted
# response could burn the whole step in post-processing. 200KB is 100x real headroom.
MAX_RESPONSE_BYTES = 200_000
READ_CHUNK = 1024               # small so the in-loop deadline check runs often


def _error_text(resp) -> str:
    """The provider's error message only — not the whole 400 body.

    Sniffing the raw body for a feature name misfires on a 400 that ECHOES the request
    (content-filter rejections commonly do), which permanently disabled `temperature`
    AND `thinking` for every other article in the run — including the `thinking:
    disabled` guard that exists to stop a reasoning model returning empty text. Fall
    back to the raw text only when there is no JSON error envelope to read.
    """
    try:
        data = resp.json()
    except Exception:                           # noqa: BLE001
        return resp.text or ""
    if not isinstance(data, dict):
        return resp.text or ""
    err = data.get("error")
    if isinstance(err, dict):
        return " ".join(str(err.get(k, "")) for k in ("message", "param", "code", "type"))
    if isinstance(err, str):
        return err
    for key in ("message", "detail", "error_msg"):
        if isinstance(data.get(key), str):
            return data[key]
    return resp.text or ""

def _sleep_retry_after(resp, attempt: int, deadline: float) -> None:
    """Honour a 429's Retry-After (body or header, capped), else linear backoff.

    Re-hammering a rate-limited provider on a fixed cadence is what turns one 429 into
    three; and the wait is clipped to the remaining step budget so it can't push the
    step past its timeout.
    """
    wait = None
    try:
        body = resp.json()
        if isinstance(body, dict):
            for key in ("retry_after", "retryAfter"):
                if body.get(key) is not None:
                    wait = float(body[key])
                    break
    except (ValueError, TypeError):
        pass
    if wait is None:
        hdr = resp.headers.get("Retry-After")
        if hdr:
            try:
                wait = float(hdr)
            except ValueError:
                wait = None
    if wait is None:
        wait = SUMMARY_BACKOFF_SECONDS * (attempt + 1)
    time.sleep(max(0.0, min(wait, RETRY_AFTER_CAP, deadline - time.monotonic())))


# ── Resolve the active Hermes model/provider ───────────────────────────────────

def resolve_hermes_runtime() -> dict:
    """Return the live model + transport Hermes is configured to use.

    {"model", "base_url", "api_key", "api_mode"} — sourced from config.yaml
    (model.default) and Hermes' resolve_runtime_provider() (handles OAuth tokens,
    credential pools, and provider fallbacks). HERMES_INFERENCE_MODEL overrides
    the model name if set, matching Hermes' own precedence.
    """
    if HERMES_AGENT_DIR not in sys.path:
        sys.path.insert(0, HERMES_AGENT_DIR)
    try:
        from hermes_cli.config import load_config
        from hermes_cli.runtime_provider import resolve_runtime_provider
    except Exception as e:
        raise RuntimeError(
            f"Could not import Hermes config from {HERMES_AGENT_DIR} ({e}). "
            f"summarize.py defers to Hermes' configured model — ensure the "
            f"hermes-agent source tree is present."
        )

    cfg = load_config()
    model_cfg = cfg.get("model", {})
    if isinstance(model_cfg, dict):
        model = model_cfg.get("default") or model_cfg.get("model")
    elif isinstance(model_cfg, str):
        model = model_cfg
    else:
        model = None
    model = os.environ.get("HERMES_INFERENCE_MODEL", "").strip() or model

    rt = resolve_runtime_provider()
    base_url = (rt.get("base_url") or "").rstrip("/")
    api_key  = rt.get("api_key") or ""
    api_mode = rt.get("api_mode") or "chat_completions"

    if not model:
        raise RuntimeError("No model configured (config.yaml model.default is empty).")
    if not base_url:
        raise RuntimeError(f"No base_url resolved for provider {rt.get('provider')!r}.")

    return {"model": model, "base_url": base_url, "api_key": api_key, "api_mode": api_mode}


# ── LLM call (provider-agnostic) ───────────────────────────────────────────────

def _extract_anthropic(data: dict) -> str:
    """Join visible text blocks; ignore 'thinking' (reasoning) blocks.

    Defensive to the same degree as _extract_chat: a malformed-but-200 body (content
    as a bare string, or a list of strings) used to raise AttributeError — which is
    neither a RequestException nor in call_model's caught tuple, so it escaped the
    retry loop entirely. Latent while api_mode is chat_completions; live the moment
    the provider is switched back to an anthropic one.
    """
    if not isinstance(data, dict):
        return ""
    blocks = data.get("content")
    if not isinstance(blocks, list):
        return ""
    # strip_reasoning as well: a provider that inlines <think> into a text block would
    # otherwise ship it verbatim on this wire (_extract_chat already strips it).
    return strip_reasoning("".join(
        b.get("text", "") or "" for b in blocks
        if isinstance(b, dict) and b.get("type") == "text"
    ))

def _extract_chat(data: dict) -> str:
    """Pull choices[0].message.content; strip any inline <think> reasoning.

    Defensive against a malformed-but-200 response (missing/empty "choices", or an
    error envelope with no choices): returns "" instead of raising KeyError/
    IndexError, so call_model treats it as an empty response and retries."""
    choices = data.get("choices") or []
    if not choices:
        return ""
    msg = (choices[0] or {}).get("message") or {}
    content = msg.get("content") or ""
    if isinstance(content, list):   # some providers return content as blocks
        content = "".join(b.get("text", "") for b in content if isinstance(b, dict))
    return strip_reasoning(content)

def call_model(runtime: dict, system_prompt: str, user_prompt: str, max_tokens: int,
               extra: dict = None) -> str:
    """Single chat turn against the active provider. Returns the visible text, or ""
    if it can't get one after retries. `extra` adds chat_completions payload fields; a
    400 drops them and re-posts.

    Hardening (2026-06-01):
      - #2 Disables extended reasoning on the anthropic wire (`thinking: disabled`):
        summarization needs no reasoning, and a reasoning model can otherwise spend
        the whole token budget thinking and return an EMPTY text block (the cause of
        today's "Summary unavailable"). Verified MiniMax-M3 honours `disabled` and
        returns text-only. Dropped automatically if the provider 400s on it.
        NOTE: this branch only exists on the anthropic wire — under `chat_completions`
        (the live mode) there is no such switch, so a reasoning model can still burn
        its budget. The bound there is the extractive fallback, not this flag.
      - #1 Retries on an empty response or a transient error (SUMMARY_RETRIES) with
        backoff — a single retry recovered today's two failures.
      - Still drops `temperature` if the provider rejects it (pre-existing).

    Hardening (2026-09-14):
      - A wall-clock `deadline` bounds every attempt, each request's read timeout is
        clipped to the time remaining, and the body is read under that same deadline
        (bounded_http), so this can't overrun the wrapper's step timeout and lose the
        whole brief to a SIGKILL before the write.
      - Retries are `_is_retryable()`: any 5xx (incl. Cloudflare 520-524 and
        Anthropic's 529) plus 408/409/429. A 401/403/404 fails fast instead of burning
        three timeouts.
      - A 429's `Retry-After` is honoured (capped) instead of the fixed backoff.
      - The feature-downgrade state is process-wide, so a provider that rejects
        `temperature` costs ONE extra POST per run rather than one per article; the
        downgrade loop compares against what was actually SENT so it is correct both
        across concurrent workers and when more than one feature is rejected.
    """
    model, base_url, api_key, api_mode = (
        runtime["model"], runtime["base_url"], runtime["api_key"], runtime["api_mode"],
    )
    deadline = _DEADLINE[0]
    extras = dict(extra or {}) if api_mode != "anthropic_messages" else {}

    def _post(read_timeout: float):
        if api_mode == "anthropic_messages":
            url = base_url + "/v1/messages"
            headers = {
                "Authorization":     f"Bearer {api_key}",
                "Content-Type":      "application/json",
                "anthropic-version": "2023-06-01",
                # Identity encoding: a summary body is ~2KB, so compression buys
                # nothing, and a compressed drip is harder to bound (see bounded_http).
                # Belt-and-braces — read_bounded still handles a server that
                # compresses anyway.
                "Accept-Encoding":   "identity",
            }
            payload = {
                "model":      model,
                "max_tokens": max_tokens,
                "system":     system_prompt,
                "messages":   [{"role": "user", "content": user_prompt}],
            }
            if _FEAT["thinking"]:
                payload["thinking"] = {"type": "disabled"}
        else:  # chat_completions (OpenAI-compatible)
            url = base_url + "/chat/completions"
            headers = {
                "Authorization":   f"Bearer {api_key}",
                "Content-Type":    "application/json",
                "Accept-Encoding": "identity",
            }
            payload = {
                "model":      model,
                "max_tokens": max_tokens,
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {"role": "user",   "content": user_prompt},
                ],
            }
        if _FEAT["temperature"]:
            payload["temperature"] = 0.3
        payload.update(extras)
        # request_bounded + read_bounded put the WHOLE call under `deadline` — see
        # bounded_http for why a per-socket timeout=/an inter-chunk check is not enough.
        return read_bounded(
            request_bounded("POST", deadline, url=url, headers=headers, json=payload,
                            stream=True, timeout=(CONNECT_TIMEOUT, read_timeout)),
            deadline, MAX_RESPONSE_BYTES)

    extract = _extract_anthropic if api_mode == "anthropic_messages" else _extract_chat
    last_err = "empty response"
    for attempt in range(SUMMARY_RETRIES + 1):
        remaining = deadline - time.monotonic()
        if remaining <= 1:
            last_err = "step budget exhausted"
            break
        try:
            used = dict(_FEAT)            # what THIS payload was built with
            resp = _post(min(REQUEST_TIMEOUT, remaining))
            if resp.status_code == 400 and extras:
                extras.clear()
                resp = _post(min(REQUEST_TIMEOUT, max(1.0, deadline - time.monotonic())))
            # Downgrade loop: at most one pass per optional feature. A single pass was
            # not enough — when a provider rejects BOTH `temperature` and `thinking`,
            # the re-post's own 400 was never re-examined, and (with the fast-fail
            # below) the call returned "" instead of eventually disabling the second
            # flag: 0 of 8 summaries on the anthropic wire, where the pre-tune-up code
            # got 8 of 8 by looping through raise_for_status.
            for _ in range(len(_FEAT)):
                if resp.status_code != 400:
                    break
                # Disable whichever optional param the provider rejects, then re-post.
                # Only consider "thinking" on the wire that actually sends it —
                # otherwise a chat-mode 400 whose text merely contains the word
                # re-posts a byte-identical request for nothing.
                low = _error_text(resp).lower()
                if _FEAT["temperature"] and "temperature" in low:
                    _FEAT["temperature"] = False
                if (api_mode == "anthropic_messages" and _FEAT["thinking"]
                        and "thinking" in low):
                    _FEAT["thinking"] = False
                # Re-post if the effective feature set differs from what we actually
                # SENT — comparing against `used` rather than against a fresh read of
                # _FEAT is what covers the concurrent case, where another worker had
                # already downgraded before we built our payload (all 8 workers issue
                # in one wave, and the naive check lost 7 of 8 summaries).
                if _FEAT == used:
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 1:
                    print("[WARN] model call abandoned mid-downgrade: step budget "
                          "exhausted", file=sys.stderr)
                    return ""
                used = dict(_FEAT)
                resp = _post(min(REQUEST_TIMEOUT, remaining))
            if resp.status_code >= 400 and not _is_retryable(resp.status_code):
                print(f"[WARN] model call rejected (HTTP {resp.status_code}, not "
                      f"retryable): {resp.text[:200]}", file=sys.stderr)
                return ""
            if resp.status_code == 429:
                last_err = "HTTP 429"
                if attempt < SUMMARY_RETRIES:     # no point sleeping after the last try
                    _sleep_retry_after(resp, attempt, deadline)
                continue
            if resp.status_code >= 400:
                # Retryable by _is_retryable() at this point (non-retryable returned
                # above); surface it to the retry loop.
                raise requests.RequestException("HTTP %d" % resp.status_code)
            text = extract(resp.json())
            if text:
                return text
            last_err = "empty response"
        except TooLarge as e:
            # Permanent for this response — retrying re-downloads the same oversize body.
            print(f"[WARN] model response rejected: {e}", file=sys.stderr)
            return ""
        except requests.RequestException as e:
            last_err = f"{type(e).__name__}: {e}"
        except (ValueError, KeyError, IndexError, TypeError, AttributeError) as e:
            # Malformed-but-200 body: resp.json() failed to decode, or the response
            # shape was unexpected. Treat as a transient bad response and retry
            # rather than letting it escape the retry loop. (ValueError covers
            # json.JSONDecodeError; AttributeError covers a content field that is a
            # bare string where a list of blocks was expected.)
            last_err = f"bad response: {type(e).__name__}: {e}"
        if attempt < SUMMARY_RETRIES:
            time.sleep(min(SUMMARY_BACKOFF_SECONDS * (attempt + 1),
                           max(0.0, deadline - time.monotonic())))
    print(f"[WARN] model call failed after {SUMMARY_RETRIES + 1} attempts: {last_err}",
          file=sys.stderr)
    return ""


# On a short lede the model narrates its own input ("…though the provided excerpt did not
# include a launch date", PetaPixel, 2026-09-26). The writer prompt forbids it, and this
# trims what still does. Deliberately NOT a higher content floor: breaking items often have
# short ledes (Techmeme ~300 chars).
#
# The trim is narrow on purpose — it fires only on a reference to the model's INPUT
# ("the provided excerpt", "the given text") in the same sentence as an absence verb
# ("did not include", "omits", "no details"). "Penguin shared the excerpt with reviewers"
# and "the text provided to regulators" are news. It does not split after abbreviations
# ("U.S.", "Dr.", "2."), so a sentence ENDING in one is joined to the next — if that next
# one is meta, both go (rare: the prompt forbids meta). It never empties a summary.
# Requires an input qualifier: a bare "the excerpt" is too often the news itself
# ("Penguin shared the excerpt with reviewers but did not include the ending").
_META_INPUT_RE = re.compile(
    r"\b(provided|given|supplied) (excerpt|snippet|text|content|article|passage)\b",
    re.I)
_ABSENCE_RE = re.compile(
    r"\b(does|did|do) not\b|\b(doesn|didn|don)[’']t\b|\bomit(s|ted)?\b|\black(s|ed)?\b"
    r"|\bno (further |specific |additional )?(details?|information|mention|specifics)\b"
    r"|\bnot (specified|mentioned|included|provided|disclosed|stated|detailed)\b", re.I)
_META_CLAUSE_RE = re.compile(
    r"\s*[,;]\s*(though|although|but|however|while)\b[^.!?]*$", re.I)
def _is_meta(sent: str) -> bool:
    return bool(_META_INPUT_RE.search(sent) and _ABSENCE_RE.search(sent))

def _drop_meta_sentences(summary: str) -> str:
    if not summary or not _META_INPUT_RE.search(summary):
        return summary
    out = []
    for line in summary.split("\n"):
        kept = []
        for sent in _sentences(line):
            if not _is_meta(sent):
                kept.append(sent)
                continue
            body, end = (sent[:-1], sent[-1]) if sent[-1] in ".!?" else (sent, "")
            m = _META_CLAUSE_RE.search(body)
            if m and not _is_meta(body[:m.start()]) and _is_meta(body[m.start():]):
                kept.append(body[:m.start()].rstrip() + (end or "."))
            # else: the whole sentence is about the input — drop it
        out.append(" ".join(k for k in kept if k))
    trimmed = "\n".join(line for line in out if line).strip()
    return trimmed or summary        # never empty a summary — the original beats nothing


def article_text(article: dict) -> str:
    """The article page's text when it was read and says more than the feed did."""
    content = strip_footer(article.get("content", "") or "")
    page = article.get("page_text") or ""
    return page if len(page) > len(content) else content


def read_short_pages(articles: list) -> None:
    """Set `page_text` on chosen stories whose feed text is too short to write a card from."""
    short = [a for a in articles if len(a.get("content", "") or "") < SHORT_TEXT_CHARS
             and a.get("source") not in AGGREGATOR_SOURCES and "reddit.com" not in (a.get("url") or "")]
    if not short:
        return
    texts = fetch_pages([a.get("url", "") for a in short], PAGE_BUDGET_SECONDS, cards.WRITER_CHARS)
    for a in short:
        if len(texts.get(a.get("url"), "")) > len(a.get("content", "") or ""):
            a["page_text"] = texts[a["url"]]
    print(f"Read {sum('page_text' in a for a in short)} of {len(short)} article pages "
          f"with short feed text")


def _sliced(runtime: dict, seconds: float, max_tokens: int, extra: dict):
    """A call(system, user) that runs inside its own slice of the step budget. Returns
    (call, restore); call restore() when the slice is over."""
    step_deadline = _DEADLINE[0]
    _DEADLINE[0] = min(step_deadline, time.monotonic() + seconds)

    def call(system_prompt: str, user_prompt: str) -> str:
        return call_model(runtime, system_prompt, user_prompt, max_tokens, extra=extra)

    def restore():
        _DEADLINE[0] = step_deadline
    return call, restore


def run_judge(candidates: list, reader: dict, runtime: dict) -> dict:
    call, restore = _sliced(runtime, JUDGE_BUDGET_SECONDS, editor.MAX_TOKENS, editor.EXTRA)
    try:
        return editor.judge(candidates, reader, call)
    except Exception as e:                      # noqa: BLE001 — keyword picks instead
        print(f"[WARN] judge failed ({type(e).__name__}: {e})", file=sys.stderr)
        return {}
    finally:
        restore()


def check_repeats(ranked: list, enabled: bool, runtime: dict):
    """same_event.find_repeats with its own slice of the step budget; None keeps the ranking."""
    if not same_event:
        return None
    call, restore = _sliced(runtime, same_event.BUDGET_SECONDS, same_event.MAX_TOKENS,
                            same_event.EXTRA)
    try:
        return same_event.find_repeats(ranked, call, enabled)
    except Exception as e:                      # noqa: BLE001 — never costs the brief
        print(f"[WARN] repeat check failed ({type(e).__name__}: {e})", file=sys.stderr)
        return None
    finally:
        restore()


def extractive_card(article: dict) -> dict:
    """The feed's title and the article's opening sentences: the card when the writer can't."""
    article["headline"] = article.get("title", "")
    article["facts"] = cards.fallback_facts(article_text(article))
    article["extractive"] = True
    article["summary"] = " ".join(article["facts"])
    return article


def write_card(article: dict, runtime: dict) -> dict:
    """Headline and 2-3 facts for one story, from its own text. Returns the updated dict."""
    title   = article.get("title", "")
    content = article_text(article)
    # The URL is deliberately NOT sent: the model never refers to it (the link is rendered
    # by send_brief from the stored field), so it would be dead weight in every prompt.
    user_prompt = (
        f"Article title: {title}\n"
        f"Source: {article.get('source', '')}\n"
        f"Article text:\n{content[:cards.WRITER_CHARS]}"
    )
    try:
        card = cards.parse_card(call_model(runtime, cards.WRITER_SYSTEM, user_prompt,
                                           cards.MAX_TOKENS, extra=cards.EXTRA))
    except Exception as e:                      # noqa: BLE001
        print(f"[WARN] LLM failed for '{title[:60]}...': {e}", file=sys.stderr)
        card = None
    if not card:
        return extractive_card(article)

    # Everything a number may be checked against: the title and all the article text we hold.
    evidence = " ".join(str(article.get(k) or "")
                        for k in ("title", "content", "page_text", "source"))
    headline, facts = card
    if not headline or cards.unsupported_numbers(headline, evidence):
        headline = title
    kept = []
    for fact in facts:
        fact = _drop_meta_sentences(fact)
        missing = cards.unsupported_numbers(fact, evidence)
        if missing:
            print(f"[CHECK] dropped a line with number(s) {', '.join(missing)} not in the "
                  f"article: '{title[:60]}'")
        elif not _is_meta(fact):
            kept.append(fact)
    if not kept:
        kept = cards.fallback_facts(content)
        article["extractive"] = True
    article["headline"], article["facts"] = headline, kept
    article["summary"] = f"{headline}. " + " ".join(kept)   # what the repeat check remembers
    return article


# ── Async wrapper with concurrency limit ───────────────────────────────────────

async def summarize_all(articles: list, runtime: dict) -> list:
    semaphore = asyncio.Semaphore(CONCURRENT_LIMIT)
    executor  = ThreadPoolExecutor(max_workers=CONCURRENT_LIMIT)

    async def gated(art):
        async with semaphore:
            loop = asyncio.get_event_loop()
            return await loop.run_in_executor(executor, write_card, art, runtime)

    try:
        return await asyncio.gather(*[gated(a) for a in articles], return_exceptions=True)
    finally:
        executor.shutdown(wait=True)


# ── Main ───────────────────────────────────────────────────────────────────────

async def main():
    # Arm the wall-clock budget before anything can call the model, so the retry loop
    # can never overrun the wrapper's step timeout (which SIGKILLs before the write).
    _DEADLINE[0] = time.monotonic() + STEP_BUDGET_SECONDS
    try:
        runtime = resolve_hermes_runtime()
    except Exception as e:
        print(f"[ERROR] {e}", file=sys.stderr)
        sys.exit(1)
    print(f"Using Hermes model: {runtime['model']} "
          f"(api_mode={runtime['api_mode']}, base_url={runtime['base_url']})")

    try:
        with open(INPUT_FILE) as f:
            data = json.load(f)
    except FileNotFoundError:
        print(f"[ERROR] input not found: {INPUT_FILE} (did fetch_rss.py run?)", file=sys.stderr)
        sys.exit(1)
    except (json.JSONDecodeError, ValueError) as e:
        print(f"[ERROR] {INPUT_FILE} is not valid JSON ({e}) — a partial/corrupt write.",
              file=sys.stderr)
        sys.exit(1)
    if not isinstance(data, dict) or "candidates" not in data:
        print(f"[ERROR] {INPUT_FILE} has no candidate list (written by an older fetch_rss.py?)",
              file=sys.stderr)
        sys.exit(1)
    candidates = [c for c in data.get("candidates") or [] if isinstance(c, dict)]
    reader = data.get("reader") if isinstance(data.get("reader"), dict) else {}

    print(f"Judging {len(candidates)} shortlisted stories...")
    verdicts = run_judge(candidates, reader, runtime) if candidates else {}
    status = editor.label(candidates, verdicts) if candidates else "ok"
    if status != "ok":
        print(f"[WARN] model check {status}: {len(verdicts)} of {len(candidates)} judged",
              file=sys.stderr)
    ranked = editor.eligible(candidates, reader)
    print(f"{len(ranked)} of {len(candidates)} pass the editor")

    pool, told = ranked, []
    # With the judge down the provider is most likely down: don't spend 45 s finding out.
    if status != "failed" and same_event:
        checked = check_repeats(editor.check_pool(ranked, same_event.MAX_CANDIDATES),
                                data.get("repeat_check") is not False, runtime)
        if checked:                         # only checked stories may be shown
            survivors, told = checked
            pool = editor.merge_events(survivors)
    stories = editor.select(pool, editor.FAILED_MAX if status == "failed"
                            else editor.MAX_STORIES)
    shown_events = {a["_event"] for a in stories if "_event" in a}
    retold = [a for a in pool if a.get("_event") in shown_events
              and not any(a is b for b in stories)]
    skipped = editor.skipped_counts(candidates, stories,
                                    [a for a in ranked
                                     if not any(a is b for b in told + retold)],
                                    reader)
    # Every candidate's verdict, for "why wasn't X in the brief?". Kept in the output file,
    # not the run log: headlines there ("Apple denied …") read as errors to the monitor.
    verdicts_kept = [{"title": a.get("title"), "source": a.get("source"), "type": a.get("_type"),
                      "fit": a.get("_fit"), "fit_after_penalties": editor.fit_of(a),
                      "section": a.get("_section"), "shown": any(a is b for b in stories)}
                     for a in candidates]
    event_repeats = [{k: a.get(k) for k in ("title", "url", "source")} for a in told + retold]
    stories = editor.brief_order(stories)

    try:
        read_short_pages(stories)
    except Exception as e:                      # noqa: BLE001 — extra text is optional
        print(f"[WARN] article pages skipped ({type(e).__name__}: {e})", file=sys.stderr)

    print(f"\nWriting {len(stories)} cards (concurrent limit: {CONCURRENT_LIMIT})...")
    results = await summarize_all(stories, runtime)
    written = []
    for art, r in zip(stories, results):
        if isinstance(r, BaseException):
            print(f"[WARN] card failed for '{str(art.get('title'))[:60]}': {r}", file=sys.stderr)
            r = extractive_card(art)
        written.append(r)

    out = {
        "total_scanned":   data.get("total_scanned", 0),
        "stories":         written,
        "skipped":         skipped,         # what the editor left out, by type
        "skipped_line":    editor.skipped_line(skipped),     # …as send_brief prints it
        "editor":          status,          # "ok" | "partial" | "failed"
        "held_retellings": data.get("held_retellings", []),   # passed through to send_brief
        "event_repeats":   event_repeats,   # dropped by the repeat check; send_brief records them
        "verdicts":        verdicts_kept,   # one row per candidate; nothing downstream reads it
    }

    # Atomic write (temp + fsync + os.replace). A plain open("w") truncates first and
    # json.dump streams many small writes, so a SIGKILL — or a serialization error
    # partway through — left a corrupt articles_summarized.json behind that persisted
    # until the next successful run. Matches seen_articles.json / feed_health.json.
    tmp = OUTPUT_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(out, f, indent=2, ensure_ascii=False)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, OUTPUT_FILE)

    print(f"\n✓ Saved to {OUTPUT_FILE}")
    print(f"  {len(written)} cards — {editor.skipped_line(skipped) or 'nothing skipped'}")


if __name__ == "__main__":
    asyncio.run(main())
