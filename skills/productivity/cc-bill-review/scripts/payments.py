#!/usr/bin/env python3
"""
Has a card bill been paid? OCBC emails "We have withdrawn funds from your account
to pay a bill" for every bill payment and names the card in "To account". The
daily reminder reads those notices before it nags (reminder.py).

    payments.py --since 2026-12-01     # prints [{"card","amount","date","ref"}, ...]

fetch() runs that command under /usr/bin/python3, which has the Google libraries
the google-workspace skill uses; the cron's own interpreter is not relied on.
Any failure raises, and the caller then sends the reminder as usual: an extra
reminder is harmless, a wrongly silenced one costs a late fee.
"""
from __future__ import annotations

import base64
import html
import json
import os
import re
import subprocess
import sys
from datetime import date, datetime, timedelta

CARDS = ("5999", "7008")
SENDER = "notifications@ocbc.com"
SUBJECT = "We have withdrawn funds from your account to pay a bill"
SYSTEM_PYTHON = "/usr/bin/python3"
TIMEOUT = 90


def google_scripts_dir() -> str:
    home = os.environ.get("HERMES_HOME") or os.path.expanduser("~/.hermes")
    return os.path.join(home, "skills", "productivity", "google-workspace", "scripts")


def genuine(headers: list) -> bool:
    """From OCBC, and Gmail's own check agrees. Only the FIRST
    Authentication-Results header counts: Gmail puts its own on top, so a sender
    can't place a forged one above it."""
    first: dict = {}
    for h in headers:
        first.setdefault(str(h.get("name", "")).lower(), str(h.get("value", "")))
    sender = first.get("from", "").strip().lower()
    bracketed = re.search(r"<([^<>]*)>$", sender)
    address = (bracketed.group(1) if bracketed else sender).strip()
    verdict = " ".join(first.get("authentication-results", "").lower().split())
    return (address == SENDER and verdict.startswith("mx.google.com;")
            and re.search(r"\bdmarc=pass\b[^;]*\bheader\.from=ocbc\.com(?![\w.-])",
                          verdict) is not None)


def parse_notice(text: str) -> dict | None:
    """The payment in one notice, or None if it isn't a payment to one of the cards."""
    flat = " ".join(text.split())
    to = re.search(r"To account\s*:\s*[^():]*\bCard\b[^():]*\([^()]*?(\d{4})\)", flat, re.I)
    amount = re.search(r"\bAmount\s*:\s*SGD\s*([\d,]+\.\d{2})(?!\d)", flat, re.I)
    when = re.search(r"Date of Payment\s*:\s*(\d{1,2} [A-Za-z]{3} \d{4})", flat, re.I)
    if not (to and amount and when) or to.group(1) not in CARDS:
        return None
    try:
        day = datetime.strptime(when.group(1), "%d %b %Y").date()
    except ValueError:
        return None
    ref = re.search(r"Reference number\s*:\s*(\w+)", flat, re.I)
    return {"card": to.group(1), "amount": float(amount.group(1).replace(",", "")),
            "date": day.isoformat(), "ref": ref.group(1) if ref else ""}


def text_of(payload: dict) -> str:
    """The message body as plain text (OCBC sends HTML only)."""
    stack, found = [payload], {}
    while stack:
        part = stack.pop(0)
        stack.extend(part.get("parts") or [])
        data = (part.get("body") or {}).get("data")
        mime = part.get("mimeType", "")
        if data and mime in ("text/html", "text/plain"):
            raw = base64.urlsafe_b64decode(data + "=" * (-len(data) % 4))
            found.setdefault(mime, raw.decode("utf-8", "replace"))
    body = found.get("text/html") or found.get("text/plain") or ""
    body = re.sub(r"(?is)<(style|script)\b[^>]*>.*?</\1>|<[^>]*>", " ", body)
    return " ".join(html.unescape(body).split())


def search(since: date) -> list:
    """Card payments dated on or after `since`, from Gmail."""
    sys.path.insert(0, google_scripts_dir())
    import google_api
    gmail = google_api.build_service("gmail", "v1")
    # two days of slack: Gmail's after: isn't in Singapore time; the real filter
    # is the payment date inside the notice
    query = (f'from:{SENDER} subject:"{SUBJECT}" '
             f'after:{(since - timedelta(days=2)).strftime("%Y/%m/%d")}')
    listed = gmail.users().messages().list(userId="me", q=query, maxResults=100).execute()
    found: dict = {}
    for item in listed.get("messages", []):
        payload = gmail.users().messages().get(
            userId="me", id=item["id"], format="full").execute().get("payload", {})
        if not genuine(payload.get("headers", [])):
            continue
        paid = parse_notice(text_of(payload))
        if paid and paid["date"] >= since.isoformat():
            # a re-sent notice counts once; without a reference, same card, day and
            # amount are taken to be the same payment (at worst that reminds)
            found[paid["ref"] or (paid["card"], paid["date"], paid["amount"])] = paid
    return sorted(found.values(), key=lambda p: (p["date"], p["card"]))


def fetch(since: date) -> list:
    """search() in a subprocess. Raises on any failure."""
    env = {k: v for k, v in os.environ.items() if k not in ("PYTHONPATH", "PYTHONHOME")}
    python = SYSTEM_PYTHON if os.path.exists(SYSTEM_PYTHON) else sys.executable
    r = subprocess.run([python, "-B", os.path.abspath(__file__), "--since", since.isoformat()],
                       capture_output=True, text=True, timeout=TIMEOUT, env=env)
    if r.returncode != 0:
        last = (r.stderr or "").strip().splitlines()
        raise RuntimeError(f"payment lookup exited {r.returncode}: "
                           f"{last[-1][:200] if last else 'no error text'}")
    return json.loads(r.stdout.strip().splitlines()[-1])


def main(argv: list) -> int:
    if len(argv) != 3 or argv[1] != "--since":
        print("usage: payments.py --since YYYY-MM-DD", file=sys.stderr)
        return 2
    print(json.dumps(search(date.fromisoformat(argv[2]))))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
