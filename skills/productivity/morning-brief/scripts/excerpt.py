"""Whole-sentence excerpts of article text (1.14: moved out of summarize.py so send_brief can
show one too, instead of "Summary unavailable"). Stdlib only."""

import re

_ABBREV = {"u.s", "u.k", "e.u", "dr", "mr", "mrs", "ms", "st", "jr", "sr", "inc", "corp",
           "vs", "no", "fig", "approx", "etc", "e.g", "i.e"}
_GREETING_RE = re.compile(
    r"^(hi|hello|hey|good (morning|evening))\b|^welcome\b|^listen to\b|^sponsored\b", re.I)
# What feeds append to their text. Stripped from the END only, so an article that merely
# talks about "read more" or "tags" keeps its words.
_FOOTER_RE = re.compile(
    r"\s*(?:"
    r"The (?:post|article) .{0,300}? (?:appeared|was published) first on [^.]{0,60}\.?"
    r"|Read full article(?: Comments)?"
    r"|\[ ?(?:Read More|continued) ?\]"
    r"|Read more of this story at Slashdot\."
    r"|(?:…|\.\.\.)? ?Read the full story at The Verge\."
    r"|\bmore…"
    r"|(?<=[.!?…] )Read more"
    r"|(?:Tags: .{0,200}?)?This article, .{0,200}? first appeared on MacRumors\.com.{0,80}"
    r"|Tags: [\w\-+ ]+(?:, [\w\-+ ]+)*"
    r")\s*$")
_LEAD_RE = re.compile(r"^\s*Read Online \| Sign Up \| Advertise\s*")
MAX_EXCERPT_CHARS = 600


def sentences(line: str) -> list:
    """Split on . ! ? + space + capital, but not after an abbreviation, an initial
    ("J. R."), or a list marker ("2." as the whole segment so far). A sentence that
    merely ENDS in a number or version ("…ships in 2027.", "…Z9 II.") still splits."""
    out, start = [], 0
    for m in re.finditer(r"[.!?](?=\s+[A-Z“\"'(])", line):
        seg = line[start:m.start()]
        prev = re.search(r"([\w.]+)$", seg)
        raw = prev.group(1) if prev else ""
        tok = raw.lower().rstrip(".")
        if (tok in _ABBREV or (len(raw) == 1 and raw.isupper())
                or re.fullmatch(r"\s*\d{1,2}", seg)):
            continue
        out.append(line[start:m.end()].strip())
        start = m.end()
    tail = line[start:].strip()
    if tail:
        out.append(tail)
    return out


def strip_footer(text: str) -> str:
    """Collapse whitespace and drop the feed's own sign-off lines."""
    text = _LEAD_RE.sub("", re.sub(r"\s+", " ", text or "").strip())
    for _ in range(4):                      # footers stack ("Tags: …" + "Read more")
        cut = _FOOTER_RE.sub("", text)
        if cut == text:
            break
        text = cut
    return text.strip()


def excerpt(text: str, category: str) -> str:
    """The first 2 (maybe-relevant) or 3 (must-read) whole sentences, "" if there is none."""
    text = strip_footer(text)
    if not text:
        return ""
    # Skip greeting/boilerplate openers ("Hi, friends!") and scraps under 25 chars.
    every = sentences(text)
    kept = [x for x in every if not _GREETING_RE.match(x)] or every
    picked = [x for x in kept if len(x) >= 25] or kept
    n = 3 if category == "must_read" else 2
    out = " ".join(s.strip() for s in picked[:n]).strip()
    if len(out) > MAX_EXCERPT_CHARS:        # guard against a single runaway sentence
        return out[:MAX_EXCERPT_CHARS].rsplit(" ", 1)[0] + "…"
    # A feed that cuts its text mid-sentence: say so.
    if out and out[-1] not in ".!?…\"'”’)]":
        out += "…"
    return out
