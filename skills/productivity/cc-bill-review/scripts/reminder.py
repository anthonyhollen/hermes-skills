#!/usr/bin/env python3
"""
Payment reminder logic for cc-bill-review.

Fires REMINDER_DAYS_BEFORE days before each card's due date, plus on the due
date itself — and CATCHES UP: a 3-day reminder that didn't go out on due−3
(Pi down, Discord error) goes out late on due−2 / due−1, and a due-date
reminder that didn't go out goes out as "OVERDUE" for up to OVERDUE_DAYS days
after the due date. Each still fires at most once per cycle.

Before a reminder goes out, OCBC's "bill payment" emails are checked
(payments.py). A card paid in full gets a quiet "has been paid" update instead,
and nothing more for that cycle; a part payment is reminded for what is left; if
Gmail can't be read the reminder goes out as usual. Cards with the same due date
share ONE message. Per-card idempotency lives in `config`:
    reminded_3day_{card}    = year_month of last 3-day reminder fired
    reminders_fired_{card}  = year_month of last due-date reminder fired
    statement_nudged_{card} = calendar month of the last "statement not uploaded" note

From day NUDGE_FROM_DAY of a month, a card whose newest statement is from an
earlier month gets one note a month asking for the PDF (without it there are no
checks and no due-date reminder).

DELIVERY is handled by the no-agent cron wrapper `~/.hermes/scripts/
cc_payment_reminder.py`, which calls `due_messages()` / `mark_fired()` here and
posts to Discord directly. The cron now fires DAILY (`0 9 * * *`) so it can
never miss a due day — the old `0 9 20-22 * *` window structurally skipped
every 23rd/24th due date. There is no longer any cron pause/resume: a daily
no-op run is free and removes a whole class of "reminders silently stopped"
failures.

This module is import-safe (no side effects at import) and also runnable as a
CLI for manual checks:
    reminder.py                # print what would fire today (changes nothing)
    reminder.py --mark-fired   # ...and record it as sent WITHOUT sending it
"""
import os
import sys
from datetime import date, timedelta

sys.path.insert(0, str(__file__).rsplit("/", 2)[0])
from scripts import payments
from scripts.parse_ocbc import get_config, get_db, log, set_config

REMINDER_DAYS_BEFORE = 3
FIRE_ON_DUE_DATE = True
OVERDUE_DAYS = 2   # a missed due-date reminder still goes out up to this many days late
NUDGE_FROM_DAY = 8      # statements are dated the 1st; ask for a missing one from here
NUDGE_MAX_MONTHS = 3    # nothing newer than this: the card is probably gone, stop asking

# Discord user id to @-mention on each payment reminder so it pings (env-
# overridable; empty string = no mention). The cron wrapper allow-lists exactly
# this id in allowed_mentions, so only this user is ever pinged.
NOTIFY_USER_ID = os.environ.get("CC_REVIEW_NOTIFY_USER", "470611394698412052")
_MENTION = f"<@{NOTIFY_USER_ID}> " if NOTIFY_USER_ID else ""

CARD_NAMES = {"5999": "365 (5999)", "7008": "90°N (7008)"}


def _parse_due(due_date_str: str) -> date:
    """OCBC dates are DD-MM-YYYY."""
    d, m, y = due_date_str.split("-")
    return date(int(y), int(m), int(d))


def _latest_per_card(cur):
    cur.execute(
        """
        SELECT s.card_suffix, s.year_month, s.due_date, s.total_due, s.statement_date
        FROM statements s
        JOIN (
            SELECT card_suffix, MAX(year_month) AS ym
            FROM statements GROUP BY card_suffix
        ) latest
          ON s.card_suffix = latest.card_suffix AND s.year_month = latest.ym
        ORDER BY s.card_suffix
        """
    )
    out = []
    for c, ym, dd, tot, sd in cur.fetchall():
        due = _parse_due(dd)
        try:
            statement = _parse_due(sd)
        except (ValueError, AttributeError):
            statement = due   # unknown: count only payments after the due date
        out.append({"card_suffix": c, "year_month": ym, "due_date_str": dd,
                    "due": due, "total_due": tot, "statement": statement})
    return out


def _marker(kind: str, card_suffix: str) -> str:
    return f"{'reminded_3day' if kind == '3day' else 'reminders_fired'}_{card_suffix}"


def _paid(card: dict, found: list | None, today: date) -> tuple[float, date | None]:
    """(amount paid to this card since its statement, date of the latest payment).
    Strictly AFTER the statement date: a payment made that day may already be
    netted into the total, and counting it twice could silence a real bill."""
    mine = [p for p in found or []
            if p["card"] == card["card_suffix"]
            and card["statement"].isoformat() < p["date"] <= today.isoformat()]
    if not mine:
        return 0.0, None
    return (round(sum(p["amount"] for p in mine), 2),
            date.fromisoformat(max(p["date"] for p in mine)))


def _paid_line(card: dict, amount: float, when: date) -> str:
    cs = card["card_suffix"]
    return (f"✅ {CARD_NAMES.get(cs, cs)} bill has been paid: **S${amount:,.2f}** "
            f"on {when.day} {when.strftime('%b')}")


def _message(kind: str, group: list, found: list | None, today: date,
             check_failed: bool) -> dict:
    """One message for the cards sharing a due date and reminder kind."""
    due_str, days = group[0]["due_date_str"], (group[0]["due"] - today).days
    paid, owing = [], []
    for card in group:
        amount, when = _paid(card, found, today)
        if amount > 0 and amount >= card["total_due"] - 0.005:
            paid.append((card, amount, when))
        else:
            owing.append((card, amount))

    markers = [[_marker(k, c["card_suffix"]), c["year_month"]]
               for c, _a, _w in paid for k in ("3day", "due")]   # nothing more to send
    markers += [[_marker(kind, c["card_suffix"]), c["year_month"]] for c, _a in owing]

    if not owing:   # an update, not a reminder: no mention
        lines = [f"**No payment reminder needed** (due {due_str})"]
        lines += [_paid_line(*p) for p in paid]
    else:
        if kind == "3day":
            when = f"in {days} days" if days > 1 else "TOMORROW"
            word = "payments" if len(owing) > 1 else "payment"
            lines = [f"{_MENTION}💳 Reminder: OCBC card {word} due {when} ({due_str})."]
        elif days == 0:
            lines = [f"{_MENTION}🔴 **Payment due today!** ({due_str}) Please pay immediately."]
        else:
            lines = [f"{_MENTION}🚨 **OVERDUE:** was due {due_str} ({-days} day"
                     f"{'s' if -days > 1 else ''} ago — no reminder went out on the due date). "
                     f"Pay now if you haven't already."]
        for card, part in owing:
            cs, total = card["card_suffix"], card["total_due"]
            name = CARD_NAMES.get(cs, cs)
            lines.append(f"• {name}: **S${total - part:,.2f}** left (paid **S${part:,.2f}** of "
                         f"**S${total:,.2f}**)" if part else f"• {name}: **S${total:,.2f}**")
        if len(owing) > 1:
            lines.append(f"Total: **S${sum(c['total_due'] - p for c, p in owing):,.2f}**")
        lines += [_paid_line(*p) for p in paid]
        if check_failed:
            lines.append("_Couldn't check Gmail for payments, so this may be paid already._")
        elif found is not None and not paid and not any(p for _c, p in owing):
            since = min(c["statement"] for c, _p in owing)
            lines.append(f"_No OCBC payment email dated after {since.day} "
                         f"{since.strftime('%b')} yet._")

    shown = [c["card_suffix"] for c, *_ in owing] or [c["card_suffix"] for c in group]
    return {"card": "+".join(shown), "kind": kind if owing else "paid",
            "year_month": "+".join(sorted({c["year_month"] for c in group})),
            "markers": markers, "text": "\n".join(lines)}


def _statement_nudge(cards: list, today: date) -> list[dict]:
    """[] or one message naming the cards whose statement for an earlier month is
    the newest one imported."""
    if today.day < NUDGE_FROM_DAY:
        return []
    now_ym = today.strftime("%Y-%m")
    late = []
    for card in cards:
        year, month = map(int, card["year_month"].split("-"))
        behind = (today.year - year) * 12 + today.month - month
        if (1 <= behind <= NUDGE_MAX_MONTHS
                and get_config(f"statement_nudged_{card['card_suffix']}") != now_ym):
            late.append(card["card_suffix"])
    if not late:
        return []
    names = " and ".join(CARD_NAMES.get(c, c) for c in late)
    text = (f"{_MENTION}📄 No {today.strftime('%b %Y')} statement imported yet for {names} — "
            f"share the PDF so I can check the charges and set the payment reminders.")
    return [{"card": "+".join(late), "kind": "statement", "year_month": now_ym,
             "markers": [[f"statement_nudged_{c}", now_ym] for c in late], "text": text}]


def due_messages(today: date | None = None, paid_lookup=None) -> list[dict]:
    """Compute the messages to send today, WITHOUT side effects.

    Returns a list of dicts: {card, kind, year_month, markers, text}, one per due
    date and kind. `paid_lookup(since)` returns the card payments since a date
    (payments.fetch); it is only called when a reminder is about to go out, and a
    failure leaves the reminder as it is. Honors the manual `reminders_disabled`
    override and per-card idempotency markers.
    """
    today = today or date.today()
    if get_config("reminders_disabled") == "1":
        return []

    conn = get_db()
    try:
        cards = _latest_per_card(conn.cursor())
    finally:
        conn.close()

    pending: list[tuple[str, dict]] = []
    for card in cards:
        days_before = (card["due"] - today).days
        if (card["total_due"] or 0) <= 0:
            continue   # nothing to pay — no ping for a S$0.00 / credit statement
        if 0 < days_before <= REMINDER_DAYS_BEFORE:
            kind = "3day"
        elif FIRE_ON_DUE_DATE and -OVERDUE_DAYS <= days_before <= 0:
            kind = "due"
        else:
            continue
        if get_config(_marker(kind, card["card_suffix"])) != card["year_month"]:
            pending.append((kind, card))
    nudge = _statement_nudge(cards, today)
    if not pending:
        return nudge

    found, check_failed = None, False
    if paid_lookup:
        try:
            found = paid_lookup(min(c["statement"] for _k, c in pending))
        except Exception as exc:  # noqa: BLE001 — never lose a reminder to the check
            log.warning("payment check failed: %s: %s", type(exc).__name__, exc)
            check_failed = True

    groups: dict = {}
    for kind, card in pending:
        groups.setdefault((card["due"], kind), []).append(card)
    return [_message(kind, group, found, today, check_failed)
            for (_due, kind), group in sorted(groups.items())] + nudge


CRON_HOUR = 9   # the daily reminder cron fires at 09:00


def upcoming(now=None) -> list[dict]:
    """What the daily cron WILL send, per card and kind: [{card, kind, fire_date}].

    Mirrors due_messages() exactly (same windows, S$0 skip, markers): the first
    cron run still ahead (today if before 09:00, else tomorrow), clipped to each
    reminder's catch-up window."""
    from datetime import datetime
    now = now or datetime.now()
    # the 09:00 run dispatches within ~1 min; before 09:02 it may still be ahead
    ahead = now.hour * 60 + now.minute < CRON_HOUR * 60 + 2
    first_run = now.date() if ahead else now.date() + timedelta(days=1)
    if get_config("reminders_disabled") == "1":
        return []
    conn = get_db()
    try:
        cards = _latest_per_card(conn.cursor())
    finally:
        conn.close()
    out = []
    for card in cards:
        if (card["total_due"] or 0) <= 0:
            continue
        due, cs, ym = card["due"], card["card_suffix"], card["year_month"]
        for kind, key, start, end in (
                ("3day", f"reminded_3day_{cs}", due - timedelta(days=REMINDER_DAYS_BEFORE),
                 due - timedelta(days=1)),
                ("due", f"reminders_fired_{cs}", due, due + timedelta(days=OVERDUE_DAYS))):
            if get_config(key) == ym:
                continue
            fire = max(start, first_run)
            if fire <= end:
                out.append({"card": cs, "kind": kind, "fire_date": fire,
                            "late": fire > start})
    return out


def mark_fired(items: list[dict]) -> None:
    """Record that the given messages went out (per-card idempotency markers)."""
    for it in items:
        for key, year_month in it["markers"]:
            set_config(key, year_month)


def reminder_confirmation() -> str:
    """A clear, human confirmation of the reminder state — used by the upload
    and approval flows so the user always sees that reminders are in place.
    """
    from collections import defaultdict
    from scripts.parse_ocbc import verify_cron_health

    if get_config("reminders_disabled") == "1":
        return "⏸️ Payment reminders are PAUSED (manual override is on)."

    cron = verify_cron_health()
    lines = []
    if cron.get("healthy"):
        lines.append("✅ Payment reminders are SET — automatic daily check, "
                     "nothing for you to do.")
    elif cron.get("determinable") is False:
        # We could not read the cron state at all (jobs.json + hermes CLI both
        # unavailable from here). The daily cron runs independently of this
        # check, so DON'T cry wolf — note it softly instead of a false alarm.
        lines.append("✅ Payment reminders are SET (daily automatic check). "
                     "_(couldn't double-check the cron entry from here.)_")
    else:
        notes = "; ".join(cron.get("notes") or ["cron not active"])
        lines.append(f"🚨 Payment reminders may NOT fire — {notes}.")

    grp: dict = defaultdict(list)
    for ev in upcoming():
        grp[(ev["kind"], ev["fire_date"], ev["late"])].append(ev["card"])
    if grp:
        for (kind, fd, late), cards in sorted(grp.items(), key=lambda x: (x[0][1], x[0][0])):
            if kind == "3day":
                label = "payment reminder (late — its 3-day date has passed)" if late \
                    else "3 days before due"
            else:
                label = "OVERDUE reminder (the due date has passed)" if late \
                    else "on the due date"
            cards_s = " & ".join(sorted(set(cards)))
            lines.append(f"   • {fd.strftime('%d %b %Y')} 09:00 — {label} (card {cards_s})")
        lines.append("   If OCBC's payment email is in by then, you'll get a \"paid\" note "
                     "instead.")
    elif cron.get("healthy") or cron.get("determinable") is False:
        # Reminders are believed active (or state unverifiable but assumed set)
        # and nothing is pending this cycle. (Don't append this reassurance when
        # the cron is genuinely unhealthy — the 🚨 line above already covers it.)
        lines.append("   • Nothing left to fire this cycle.")
    return "\n".join(lines)


def main(argv: list[str]) -> int:
    # Default is read-only: the daily cron wrapper does the sending + marking. A
    # manual check must never consume a reminder (marking without sending used to
    # be the default here). `--dry-run` is accepted for backwards compatibility.
    mark = "--mark-fired" in argv
    items = due_messages(paid_lookup=payments.fetch)
    if not items:
        print("[no reminders due today]")
        return 0
    for it in items:
        print(it["text"])
    if mark:
        mark_fired(items)
        print("[marked as sent — NOT posted to Discord]")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
