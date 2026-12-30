"""The article's own text, for feeds that send too little of it (1.14).

TechCrunch, Wired and Fuji Rumors send a 60-230 char teaser, under the 200-char floor, so
their stories could never qualify. The Decoder and others send a short lede, so the model had
nothing to summarise and the brief said "Summary unavailable" (all 9 such items were rated
👎). Both cases are fixed by reading the article page.

Stdlib + requests only: fetch_rss runs under /usr/bin/python3 and summarize under Hermes'
interpreter, which has no bs4. Every request goes through bounded_http, under the caller's
deadline, and any failure just leaves the feed's text in place.

The tag scanner is our own on purpose: html.parser on the Pi's Python 3.11 is quadratic on
malformed markup (24.7 s for 40 KB of "<a <a <a"), and a page is up to 3 MB of untrusted text.
"""

import html
import re
import time
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urljoin, urlparse

import requests

from bounded_http import read_bounded, request_bounded

PAGE_MAX_BYTES   = 3 * 1024 * 1024
PAGE_TEXT_CHARS  = 2000          # same cap fetch_rss puts on feed text
PAGE_MIN_CHARS   = 300           # less than this is a consent wall / error page, not a story
PAGE_WORKERS     = 8
PAGE_REDIRECTS   = 3
PARAGRAPH_MIN    = 60

_SKIP_TAGS = {"script", "style", "noscript", "template", "svg", "nav", "footer", "aside",
              "form", "figure", "button"}
BOILERPLATE_MAX  = 300     # a longer paragraph mentioning cookies is a story about cookies
# Paragraphs that are the site talking, not the story.
_BOILERPLATE_RE = re.compile(
    r"\b(we (may )?earn (a )?(small )?(commission|referral)|if you (buy|purchase) (something )?"
    r"(through|from) (our |these )?links?|when you (buy|purchase) (something )?through|"
    r"affiliate (links?|commission)|sign up (for|to) (our|the) |subscribe (to|for) (our|the) |"
    r"our newsletter|read without ads|ad-free|all rights reserved|cookie(s| policy)|"
    r"enable javascript|we use cookies|we and our (\d+ )?partners|store and/or access|"
    r"your consent|consent preferences)\b|^(related|image|photo|credit|advertisement)\s*:",
    re.I)
_UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
       "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/121.0.0.0 Safari/537.36")


# A tag ends at the first ">" outside quotes. No piece of it may cross another "<", so a
# failed match stops there; the lookahead keeps the name from handing letters to the rest
# (a long unclosed name was quadratic). The whole scan stays linear.
_TAG_RE = re.compile(
    r"""<(/?)([a-zA-Z][a-zA-Z0-9:-]*)(?![a-zA-Z0-9:-])"""
    r"""([^<>"']*(?:(?:"[^"<]*"|'[^'<]*')[^<>"']*)*)>""")
_RAW_END_RE = {t: re.compile(r"</%s\b" % t, re.I) for t in ("script", "style")}


class _Paragraphs:
    """<p> text, grouped by the <article> element it sits in."""

    def __init__(self):
        self.skip = {}
        self.depth = 0
        self.buckets = []        # one list per top-level <article>
        self.loose = []          # every paragraph on the page
        self.buf = None

    def flush(self):
        if self.buf is None:
            return
        text = html.unescape("".join(self.buf)).replace("\ufeff", " ")
        text = re.sub(r"\s+", " ", text).strip()
        self.buf = None
        if len(text) < PARAGRAPH_MIN or (len(text) < BOILERPLATE_MAX and _BOILERPLATE_RE.search(text)):
            return
        self.loose.append(text)
        if self.depth and self.buckets:
            self.buckets[-1].append(text)

    def start(self, tag):
        if tag in _SKIP_TAGS:
            self.skip[tag] = self.skip.get(tag, 0) + 1
        elif tag == "article":
            self.flush()
            if not self.depth:
                self.buckets.append([])
            self.depth += 1
        elif tag == "p" and not any(self.skip.values()):
            self.flush()         # HTML allows a <p> with no closing tag
            self.buf = []

    def end(self, tag):
        if tag in _SKIP_TAGS:
            if self.skip.get(tag):
                self.skip[tag] -= 1
        elif tag == "article":
            self.flush()
            self.depth = max(0, self.depth - 1)
        elif tag == "p":
            self.flush()

    def data(self, text):
        if text and self.buf is not None and not any(self.skip.values()):
            self.buf.append(text)

    def feed(self, markup):
        pos, size = 0, len(markup)
        while pos < size:
            at = markup.find("<", pos)
            if at < 0:
                self.data(markup[pos:])
                break
            self.data(markup[pos:at])
            if markup.startswith("<!--", at):
                end = markup.find("-->", at + 4)
                pos = size if end < 0 else end + 3
                continue
            tag = _TAG_RE.match(markup, at)
            if not tag:
                self.data("<")   # a bare "<" in text, or a tag too broken to read
                pos = at + 1
                continue
            closing, name, attrs = tag.group(1), tag.group(2).lower(), tag.group(3)
            pos = tag.end()
            if closing:
                self.end(name)
            elif name in _RAW_END_RE:        # their contents are code, not markup
                found = _RAW_END_RE[name].search(markup, pos)
                pos = found.start() if found else size
            elif not attrs.endswith("/"):    # <svg/>, <br/>: nothing to open
                self.start(name)


def extract_text(markup: str, limit: int = PAGE_TEXT_CHARS) -> str:
    """The story's paragraphs: the FIRST <article> with a story's worth of text (comments and
    cards are often articles too, further down). Every paragraph only when no <article> holds
    one (9to5Mac and Electrek use <article> for sidebar cards alone); otherwise "" and the
    caller keeps the feed's text."""
    parser = _Paragraphs()
    parser.feed(markup or "")
    parser.flush()
    if any(parser.buckets):
        paras = next((b for b in parser.buckets if sum(map(len, b)) >= PAGE_MIN_CHARS), [])
    else:
        paras = parser.loose
    # A subtitle is often printed twice (The Verge); once is enough.
    return " ".join(dict.fromkeys(paras))[:limit].strip()


def _site(url: str) -> str:
    """"https://www.wired.com/x" -> "wired.com"; "" for anything that isn't a plain https
    page on a named host (the URL comes from a feed, so it is untrusted)."""
    if re.search(r"[\\\s\x00-\x1f]", url or ""):     # urlparse and requests read "\\" differently
        return ""
    try:
        parts = urlparse(url or "")
        host = (parts.hostname or "").lower()
        port = parts.port
    except ValueError:
        return ""
    if parts.scheme != "https" or port not in (None, 443) or parts.username:
        return ""
    labels = [p for p in host.split(".") if p]
    if len(labels) < 2 or labels[-1].isdigit() or labels[-1] in ("local", "internal", "lan"):
        return ""                               # bare names and IP addresses
    return ".".join(labels[-2:])


def fetch_page_text(url: str, deadline: float, limit: int = PAGE_TEXT_CHARS) -> str:
    """The article text at `url`, or "" on any failure. Redirects stay on the same site."""
    site = _site(url)
    try:
        for _ in range(PAGE_REDIRECTS + 1):
            remaining = deadline - time.monotonic()
            if not site or remaining <= 1:
                return ""
            resp = request_bounded(
                "GET", deadline, url=url, stream=True, allow_redirects=False,
                headers={"User-Agent": _UA, "Accept-Encoding": "gzip, deflate"},
                timeout=(min(8.0, remaining), min(10.0, remaining)))
            if resp.status_code in (301, 302, 303, 307, 308):
                url = urljoin(url, resp.headers.get("Location") or "")
                resp.close()
                if _site(url) != site:
                    return ""
                continue
            if resp.status_code != 200:
                resp.close()
                return ""
            body = read_bounded(resp, deadline, PAGE_MAX_BYTES).content
            text = extract_text(body.decode("utf-8", errors="replace"), limit)
            return text if len(text) >= PAGE_MIN_CHARS else ""
    except (requests.RequestException, ValueError, UnicodeError, OSError):
        return ""
    return ""


def fetch_pages(urls: list, budget_seconds: float, limit: int = PAGE_TEXT_CHARS) -> dict:
    """{url: text} for the pages that answered within the budget."""
    urls = list(dict.fromkeys(u for u in urls if _site(u)))
    if not urls:
        return {}
    deadline = time.monotonic() + budget_seconds
    with ThreadPoolExecutor(max_workers=min(PAGE_WORKERS, len(urls))) as pool:
        texts = pool.map(lambda u: (u, fetch_page_text(u, deadline, limit)), urls)
        return {u: t for u, t in texts if t}
