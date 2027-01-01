"""The G2 push text for one #alerts post.

The G2's notification pop-up shows three rows of about 45 characters and cuts the
rest, draws no markdown and only some symbols. Each kind of post has one layout,
the one Ham picked. Pure functions: no network, no state.

    push_text(message, following=()) -> (kind, text)   # text is at most 3 rows
                                     -> None           # nothing to send

message = {"content": str, "embeds": [{"title", "description", "fields": [{"name", "value"}]}]}
following = further card-reminder messages to merge into the same pop-up.
"""
import json
import os
import re
from datetime import date

with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "g2_widths.json"), encoding="utf-8") as fh:
    WIDTHS = json.load(fh)

ROWS = 3         # body rows the pop-up shows (confirmed on the glasses)
WIDTH = 418      # the real column is 424 px; the margin covers kerning
SAFE_SYMBOLS = set("·—–…°’‘“”›▲▼")   # seen to draw
# The emoji the firmware font draws as pictures, each 24 px wide (all it lists were rendered
# in the simulator 2027-01-01). Its others, such as 🌞 💰 ✅, show as empty boxes.
EMOJI = set("🌹🎂🎈🎉👀👉👌👍👏💕💖💗💙💚💛💜💞💪💯🔥🖤😀😁😂😄😅😆😉😊"
            "😋😍😎😏😐😒😔😘😚😢😩😭😳🙂🙄🙏🤍🤎🤔🤗🤣🤦🤷🥰🥳🥺✨❤")
MONTHS = "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split()


# ── text helpers ──────────────────────────────────────────────────────────

def _cjk(ch):
    return "\u3000" <= ch <= "\u303f" or "\u4e00" <= ch <= "\u9fff" or "\uff00" <= ch <= "\uffef"


def drawable(ch):
    if " " <= ch <= "~" or ch in SAFE_SYMBOLS or ch in EMOJI:
        return True
    return (ch in WIDTHS and ("\xc0" <= ch <= "\xff" or ch in "£¥µ×")) or _cjk(ch)


def width(text):
    return sum(20 if _cjk(c) else 24 if c in EMOJI else WIDTHS.get(c, 12) for c in text)


def clean(text):
    """Plain text with only glyphs the G2 draws: no markdown, links, mentions or other emoji."""
    t = text or ""
    t = re.sub(r"<[@#]!?&?\d+>", "", t)
    t = re.sub(r"\[([^\]]*)\]\(<?[^)]*>?\)", r"\1", t)
    t = re.sub(r"<?https?://[^\s>]+>?", "", t)
    t = t.replace("```", "").replace("**", "").replace("__", "").replace("`", "")
    t = re.sub(r"^\s*(?:#{1,3}|-#)\s+", "", t)
    t = re.sub(r"(?<![\w\\])[*_](?=\S)(.+?)(?<=[^\s\\])[*_](?!\w)", r"\1", t)
    t = re.sub(r"\\(.)", r"\1", t)
    t = t.replace("→", "to")
    t = "".join(c for c in t if drawable(c) or c.isspace())
    return re.sub(r"\s+", " ", t).strip()


def wrap(text):
    rows, row = [], ""
    for word in text.split(" "):
        candidate = (row + " " + word) if row else word
        if width(candidate) <= WIDTH:
            row = candidate
            continue
        if row:
            rows.append(row)
        row = word
        while width(row) > WIDTH:
            n = len(row)
            while width(row[:n]) > WIDTH:
                n -= 1
            rows.append(row[:n])
            row = row[n:]
    rows.append(row)
    return rows


def clip(text, rows=1):
    """`text` as at most `rows` rows, the last one ending in … when cut."""
    all_rows = wrap(clean(text))
    if len(all_rows) <= rows:
        return all_rows
    kept = all_rows[:rows]
    last = kept[-1]
    while last and width(last + "…") > WIDTH:
        last = last[:-1]
    kept[-1] = last.rstrip(" ,:;·-") + "…"
    return kept


def lay(*parts):
    """Each part is a string (one row) or (string, max_rows); empty parts are skipped."""
    rows = []
    for part in parts:
        text, limit = part if isinstance(part, tuple) else (part, 1)
        if text and len(rows) < ROWS:
            rows += clip(text, min(limit, ROWS - len(rows)))
    return "\n".join(r for r in rows if r)


def money(value):
    return "S${:,.2f}".format(float(str(value).replace(",", "")))


def day_month(d):
    return "{} {}".format(d.day, MONTHS[d.month - 1])


def plural(n, word):
    return "{} {}{}".format(n, word, "" if str(n) == "1" else "s")


def found(pattern, text, default=None, flags=0):
    m = re.search(pattern, text or "", flags)
    return m.group(1) if m else default


def first_embed(msg):
    embeds = msg.get("embeds") or []
    return embeds[0] if embeds else {"title": "", "description": "", "fields": []}


def field(msg, label):
    for e in msg.get("embeds") or []:
        for f in e.get("fields") or []:
            if label in f.get("name", ""):
                return f.get("value", "")
    return ""


# ── commute and weather ───────────────────────────────────────────────────

SKY = {"⛅": "partly cloudy", "☁": "cloudy", "🌧": "storms", "🌦": "showers", "☀": "sunny",
       "🌙": "clear", "🌫": "hazy", "💨": "windy", "❔": "unknown"}


def sky_word(token):
    for icon, word in SKY.items():
        if token.startswith(icon):
            return word
    return clean(token).lower() or "unknown"


def commute(msg, _):
    """Labelled rows; a route warning gets the one-line glance; rain or a flood
    takes the place of the air row."""
    lines = msg["content"].split("\n")
    head = lines[0]
    m = re.match(r"## (\S+) (\d+) min to (.+?)(?: \(([+-]\d+)min\)| \(no traffic data\))?$", head)
    dest = m.group(3) if m else found(r"## \S+ (.+?) drive time unavailable", head)
    if not dest:
        return None
    mins = m.group(2) if m else None
    delta = m.group(4) if m else None
    text = "\n".join(lines[1:])
    route_warning = any(l.startswith("⚠️") and not re.search(r"Flood|PM2\.5|No rain reading", l)
                        for l in lines[1:])
    rain = re.search(r"\*\*(?:.*?) at (.+?) · ([\d.]+)mm", text)
    flood = "Flood alert" in text
    if route_warning and mins and not (rain or flood):
        return lay("{} {} min{} · check route".format(dest, mins, " ({})".format(delta) if delta else ""))

    drive = ("Drive: {} min to {}{}".format(mins, dest, " ({}min)".format(delta) if delta else "") if mins
             else "Drive: time to {} unavailable".format(dest))
    sky = re.search(r"Now (.+?) › .*?PM (.+?) › .*?Night (.+?)(?: · (.+?))?\**$", text, re.M)
    if sky:
        temp = sky.group(4) or ""
        old = " (old)" if "NEA last updated" in text else ""
        sky_row = "Sky: {} now, PM {}{}{}".format(sky_word(sky.group(1)), sky_word(sky.group(2)), old,
                                                 " · " + temp if temp else "")
    else:
        sky_row = "Sky: unknown"
    pm = re.search(r"PM2\.5: [A-Za-z ]+?\((\d+)\)", text)
    air = "PM2.5 {}".format(pm.group(1)) if pm else "PM2.5 unavailable"
    if flood or rain or route_warning:
        alerts = []
        if rain:
            alerts.append("raining at {}".format(rain.group(1)))
        if flood:
            alerts.append("flood alert")
        if route_warning:
            alerts.append("check route")
        joined = " · ".join(alerts)
        last = "Alert: " + joined[:1].upper() + joined[1:]
    else:
        last = "Air: " + air + (" · no floods" if "no floods" in text else "")
    return lay(drive, sky_row, last)


def weather(msg, _):
    c = msg["content"]
    am = clean(found(r"Morning: (.+)", c, ""))
    pm = clean(found(r"Afternoon: (.+)", c, ""))
    temp = clean(found(r"🌡️ (.+)", c, ""))
    if not am and not pm:
        return lay("Tomorrow: no forecast published")
    last = "▲ Old forecast: NEA not updating" if "NEA last updated" in c else "Temp: " + (temp or "unknown")
    return lay("Tomorrow Morning: " + (am or "unknown"), "Afternoon: " + (pm or "unknown"), last)


# ── mail ──────────────────────────────────────────────────────────────────

def who(sender):
    """A short sender: the display name, else the company part of the address."""
    s = sender.replace("\u200b", "")
    name = s.split("<")[0].strip() if "<" in s else ""
    if name:
        return clean(name)
    address = found(r"([\w.+-]+@[\w.-]+)", s)
    if not address:
        return clean(s)
    local, domain = address.split("@", 1)
    parts = domain.split(".")
    label = parts[-3] if len(parts) > 2 and len(parts[-1]) == 2 and len(parts[-2]) <= 3 else parts[-2]
    if label in ("gmail", "yahoo", "outlook", "hotmail", "icloud"):
        label = local
    return label.upper() if len(label) <= 3 else label[:1].upper() + label[1:]


def gmail(msg, _):
    content = msg["content"]
    warnings = [(clean(l), 2) for l in content.split("\n") if l.startswith("⚠️") and clean(l)]
    if "No new emails since last digest" in content:
        return lay("Mail: no new emails", *warnings)
    text = content + "\n" + first_embed(msg).get("description", "")
    counts = [found(r"(\d+)\**\s*" + word, text) for word in ("action", "later", "filed")]
    if None in counts:
        return None
    n_act, n_later, n_filed = (int(x) for x in counts)
    if n_act:
        items = [(who(a), clean(b)) for a, b in
                 re.findall(r"^\d+\. `(.+?)`: (.+)$", field(msg, "Action"), re.M)]
        head = "▲ 1 email needs action" if n_act == 1 else "▲ {} emails need action".format(n_act)
        return lay(head, *["{}: {}".format(a, b) for a, b in items[:2]])
    return lay("Mail: {} action · {} later · {} filed".format(n_act, n_later, n_filed), *warnings)


def unsure(msg, _):
    items = re.findall(r"`(.+?)`: (.+)$", msg["content"], re.M)
    if not items:
        return None
    n = int(found(r"\((\d+) email", msg["content"], len(items)))
    return lay(("{} email{} your call: {}".format(n, " needs" if n == 1 else "s need", who(items[0][0])), 2))


# ── news ──────────────────────────────────────────────────────────────────

def brief(msg, _):
    day = clean(found(r"## \S+ (.+?) ·", msg["content"], ""))
    if "no stories today" in msg["content"]:
        return lay("Brief: no stories today" + (" · " + day if day else ""))
    count = found(r"(\d+) stor", msg["content"])
    if not count:
        return None
    return lay("Brief ready: {}{}".format("1 story" if count == "1" else count + " stories",
                                         " · " + day if day else ""))


# ── money and food ────────────────────────────────────────────────────────

def food_sync(msg, _):
    e = first_embed(msg)
    amounts = re.findall(r"^• `\d{4}-\d\d-\d\d` · .+ · \*\*S\$([\d,.]+\d)\*\*$", e["description"], re.M)
    updated = len(re.findall(r"_\(updated\)_", e["description"]))
    total = found(r"MTD total: S\$([\d,.]+\d)", e["description"])
    if not (amounts or updated) or not total:
        return None
    month = found(r"— (\w+) \d{4}", e["title"], "Month")
    if amounts:
        what = "Food +" + money(sum(float(a.replace(",", "")) for a in amounts))
    else:
        what = "Food: {} updated".format(plural(updated, "order"))
    return lay("{} · {} {}".format(what, month, money(total)))


def food_week(msg, _):
    e = first_embed(msg)
    week = found(r"Weekly Total: S\$([\d,.]+\d)", e["description"])
    total = found(r"MTD Total: S\$([\d,.]+\d)", e["description"])
    orders = re.findall(r"^\d{4}-\d\d-\d\d · .+ · S\$[\d,.]+$", e["description"], re.M)
    if not week or not total or not orders:
        return None
    span = clean(found(r"\((\w+ \d+ – \w+ \d+)\)", e["title"], ""))
    return lay("Week: {}{}".format(money(week), " · " + span if span else ""),
               "Orders: {}".format(len(orders)), "Month: " + money(total))


def food_pay(msg, _):
    c = clean(msg["content"])
    cycle = found(r"payment for (.+?) food expenses", c)
    total = found(r"Total S\$([\d,.]+\d)", c)
    if not cycle or not total:
        return None
    return lay(("Pay food expenses: {} ({})".format(money(total), cycle), 2),
               "▲ Total may be missing orders" if "may be missing" in c else "")


def econ(msg, _):
    c = msg["content"]
    m = re.search(r"\*\*(\w+)\*\*\s+·\s+score (-?\d+)\s+·\s+(\d+)/(\d+) indicators improving", c)
    if not m:
        return None
    verdict, score, up, total = m.groups()
    rows = {name: (value, arrow) for name, value, arrow in
            re.findall(r"^(GDP|NODX|Industrial prod)\b.*?([+-][\d.]+%)\s+([▲▼])", c, re.M)}
    labels = [("GDP", "GDP"), ("NODX", "Exports"), ("Industrial prod", "Factories")]
    facts = ["{} {} {}".format(label, *rows[key]) for key, label in labels if key in rows]
    return lay("SG economy: " + verdict, "{} of {} indicators up · score {}".format(up, total, score),
               " · ".join(facts[:2]))


# ── card bills (cc-bill-review/scripts/reminder.py) ───────────────────────

CARD_POST = re.compile(r"OCBC card payments? due|Payment due today|was due \d\d-|"
                       r"No payment reminder needed|statement imported yet|"
                       r"CC payment[- ]reminder")


REMINDER_LINE = re.compile(r"OCBC card payments? due|Payment due today|was due \d\d-|No payment reminder needed")


def _card_day(text):
    m = re.search(r"(\d\d)-(\d\d)-(\d{4})", text)
    return day_month(date(int(m.group(3)), int(m.group(2)), int(m.group(1)))) if m else ""


def _when(head):
    """(urgency, mark, tail) for the card rows under one reminder line."""
    days = found(r"due in (\d+) day", head)
    if "OVERDUE" in head:
        return 0, "▲ ", " OVERDUE ({})".format(_card_day(head))
    if "due today" in head:
        return 1, "▲ ", " due TODAY"
    if "TOMORROW" in head:
        return 2, "", " due TOMORROW"
    if days:
        return 2 + int(days), "", " due in {} days".format(days)
    return 9, "", " due " + _card_day(head)


def _card_rows(content):
    """(owing rows as (urgency, text), paid rows, amounts owing) for one post. A
    send-failure alert holds several reminders, each with its own due date."""
    owing, amounts, when = [], [], (9, "", "")
    for line in content.split("\n"):
        if REMINDER_LINE.search(line):
            when = _when(line)
        row = re.match(r"• .*?\(?(\d{4})\)?: \*\*S\$([\d,.]+\d)\*\*( left)?", line)
        if row:
            card, amount, left = row.groups()
            urgency, mark, tail = when
            joiner = " left," if left else ""
            owing.append((urgency, "{}OCBC {}: {}{}{}".format(mark, card, money(amount), joiner, tail)))
            amounts.append(float(amount.replace(",", "")))
    paid = ["OCBC {}: {} paid {}".format(card, money(amount), when) for card, amount, when in
            re.findall(r"^✅ .*?\(?(\d{4})\)? bill has been paid: \*\*S\$([\d,.]+\d)\*\* on (\d+ \w+)",
                       content, re.M)]
    return owing, paid, amounts


def card_bill(msg, following):
    """One row per card, merged across the reminders of one run: never drop a card."""
    owing, paid, notes, totals, unchecked, cleared_due = [], [], [], [], False, ""
    for m in [msg] + list(following):
        content = m["content"]
        if "CC payment reminder problem" in content:
            notes.append("▲ Card reminder problem: see #alerts")
        elif "CC payment" in content and ("BROKEN" in content or "crashed" in content):
            notes.append("▲ Card reminders failed: check due dates")
            continue
        if "statement imported yet" in content:
            cards = re.findall(r"\((\d{4})\)", content)
            if not cards:
                return None
            notes.append("No statement yet for " + " and ".join(cards))
            continue
        rows, done, amounts = _card_rows(content)
        if not rows and not done and "CC payment" not in content:
            return None          # an unknown reminder shape: show its own words instead
        if "No payment reminder needed" in content:
            cleared_due = _card_day(content)
        unchecked = unchecked or "may be paid already" in content
        owing += rows
        paid += done
        totals += amounts
    body = [text for _u, text in sorted(owing, key=lambda r: r[0])]
    if not body and paid:
        body = ["No card payment needed" + (" (due {})".format(cleared_due) if cleared_due else "")]
    body += paid
    if unchecked:
        body.append("Payment check failed: may be paid")
    body += notes
    if len(totals) > 1 and len(body) < ROWS:
        body.append("Total " + money(sum(totals)))
    if any(n.startswith("▲") for n in notes):     # a failure must not be pushed off the pop-up
        body.sort(key=lambda t: not t.startswith("▲ Card reminder"))
    return lay(*body) if body else None


# ── errands and calendar ──────────────────────────────────────────────────

def lta(msg, _):
    prefixes = re.findall(r"^\d+\. \**([A-Z]{2,4})\b", msg["content"], re.M)
    if not prefixes:
        return None
    checked = found(r"(\d{1,2}-\w{3}-\d{4})", msg["content"], "")
    short = re.sub(r"-\d{4}$", "", checked).replace("-", " ")
    listed = " and ".join(prefixes) if len(prefixes) < 3 else ", ".join(prefixes)
    return lay("Car plate bidding is open", "Prefix{}: {}".format("es" if len(prefixes) > 1 else "", listed),
               "Checked " + short if short else "")


def _event_name(text):
    """The event without its location (an address has a comma or a number)."""
    name, sep, place = text.rpartition(" at ")
    return name if sep and re.search(r"[\d,]", place) else text


def calendar(msg, _):
    content = msg["content"]
    events, day = [], ""
    for line in content.split("\n"):
        head = re.match(r"- \*\*(\d{1,2} \w{3}) \d{4}\*\*", line)
        if head:
            day = head.group(1)
            continue
        event = re.match(r"\s+- (?:(\d\d:\d\d) — )?(.+)", line)
        if event and day:
            when = day + (" " + event.group(1) if event.group(1) else "")
            events.append("{}: {}".format(when, clean(_event_name(event.group(2)))))
    if events:
        return lay(*events[:3])
    return lay("Calendar: nothing in the next 4 weeks") if "no events" in content else None


def meds(msg, _):
    what = found(r"take your (\w+) medication", msg["content"], "your")
    return lay("▲ Medication time", ("Take your {} pill tonight".format(what), 2))


def spotify(msg, _):
    c = msg["content"]
    new = found(r"(\d+) new songs? today", c)
    if not new and "no new songs today" not in c.lower():
        return None
    calls = (found(r"(\d+) old favourites? need", c)
             or found(r"(\d+) skipped favourites?: too slow", c))
    return lay("Playlist: {}, {} to decide".format(plural(new, "new song") if new else "no new songs",
                                                   calls or "none"))


# ── housekeeping ──────────────────────────────────────────────────────────

def sync(msg, _):
    text = "\n".join(e.get("description", "") for e in msg.get("embeds") or [])
    blocks = re.findall(r"\*\*(.+?)\*\*\n• (.+?)\n🚀 ([^\n]*?) · `(\w{7})`", text)
    if not blocks:
        return None
    name, change, state, code = blocks[0]
    more = " (+{} more)".format(len(blocks) - 1) if len(blocks) > 1 else ""
    live = state.startswith("Live")
    return lay("{} {} · {}{}".format(clean(name), "is live" if live else "saved", code, more), (change, 2))


def upgrade(msg, _):
    e = first_embed(msg)
    title, desc = clean(e["title"]), e["description"]
    if "sentinel" in title:
        return lay("▲ Upgrade watch alert", (desc, 2))
    if "watch complete" in title:
        still = found(r"(\d+) still open", field(msg, "Issues"), "0")
        rest = plural(still, "issue") + " still open" if still != "0" else "no open issues"
        return lay("Upgrade watch done: " + rest)
    day = found(r"day (\d+)", title)
    if day:
        count = found(r"(\d+) open issue", desc, "0")
        state = plural(count, "open issue") if count != "0" else "no open issues"
        return lay("Upgrade day {}: {}".format(day, state))
    if "new issue" in title:
        fields = [f for f in e.get("fields") or [] if clean(f.get("value", ""))]
        if not fields:
            return None
        job = clean(found(r"\*\*(.+?)\*\*", fields[0]["value"], ""))
        return lay(("▲ Upgrade watch: {} {}".format(job, clean(fields[0]["name"]).lower()), 3))
    return lay((title, 3))


def vault(msg, _):
    c = msg["content"]
    head = c.split("\n")[0]
    if not head.startswith("## "):      # the full report, posted when the card cannot be drawn
        fixed = found(r"Auto-fixed \((\d+)\)", c)
        review = found(r"Review \((\d+)\)", c)
        if fixed is None and review is None and "0 issues" not in c:
            return None
        return lay("Vault audit: {} to review · {} fixed".format(review or 0, fixed or 0))
    review = found(r"(\d+) things? for you", head)
    waiting = found(r"(\d+) not fixed yet", head)
    if not review and not waiting and "nothing for you" not in head:
        return None
    if waiting:
        return lay("Vault audit: {} not fixed yet".format(waiting))
    notes = sum(1 for l in c.split("\n")[1:] if l.startswith("**"))   # one row per note changed
    return lay("Vault audit: {} to review · {} fixed".format(review or 0, plural(notes, "note")))


def backup(msg, _):
    c = msg["content"]
    when = re.search(r"\((\d{4})-(\d\d)-(\d\d) (\d\d:\d\d)", c)
    stamp = "Time: {} {} {}".format(int(when.group(3)), MONTHS[int(when.group(2)) - 1],
                                    when.group(4)) if when else ""
    if "Backup FAILED" in c:
        why = " ".join(c.split("\n")[1:])
        return lay("▲ Backup: FAILED", why, stamp)
    if "Drive upload failed" in c:
        return lay("▲ Backup: Drive upload failed", "Local copy kept", stamp)
    size = found(r"Size: ([\d.]+ [KMG]B)", c)
    if not size:
        return None
    if "state.db verified: ✅" not in c:
        status = "▲ Backup: database NOT verified"
    elif "with warnings" in c:
        status = "Backup: OK, with warnings"
    else:
        status = "Backup: OK"
    return lay(status, "Size: " + size, stamp)


def cron_fail(msg, _):
    m = re.search(r"Cron '(.+?)' (failed|ran, but)", msg["content"])
    if not m:
        return None
    name = re.sub(r"^Run the (daily|weekly|monthly) ", "", m.group(1)).split(" — ")[0]
    name = name[:1].upper() + name[1:]
    return lay(("▲ {}: {}".format("Failed" if m.group(2) == "failed" else "Problem", name), 3))


def generic(msg, _=()):
    """Anything unrecognised: its own first lines, cleaned. Never silent."""
    lines = msg["content"].split("\n")
    if not msg["content"]:
        e = first_embed(msg)
        lines = [e.get("title", "")] + e.get("description", "").split("\n")
    rows = [clean(l) for l in lines]
    return lay(*[(r, 2) for r in rows if r]) or "New post in #alerts"


# ── routing ───────────────────────────────────────────────────────────────

STORY_SECTIONS = ("AI models", "AI agents & apps", "Apple", "Security", "Cameras", "EVs",
                  "PC & GPUs", "Industry")


def is_noise(msg):
    """Posts that should not reach the glasses: restart notices, morning-brief
    story cards (the header already announced them) and follow-on chunks."""
    c = msg["content"]
    if c.startswith(("♻️ Gateway", "⚠️ Hermes is restarting")):
        return True
    if c:
        head = c.split("\n")[0]
        return bool(re.search(
            r"^(• \*\*\[|### (Maybe|Must)|__\u200b?\d+ articles scanned|- \*\*\d{1,2} \w{3} \d{4}\*\*"
            r"|👉 |↳ |🔧 not fixed yet|\*\*[^*]+\*\* · )"          # later chunks of a vault card
            r"|^## .*\(page [2-9]\d*\)$", head)) or head == "⠀"
    e = first_embed(msg)
    return clean(e.get("title", "")) in STORY_SECTIONS or e.get("description", "").startswith("**[")


def kind_of(msg):
    """The layout for a message, or None when it should not reach the glasses."""
    if is_noise(msg):
        return None
    c, title = msg["content"], first_embed(msg).get("title", "")
    head = c.split("\n")[0]   # match the headline only: bodies quote other skills' names
    rules = [
        (cron_fail, c.startswith("⚠️ Cron ")),
        (card_bill, CARD_POST.search(head)),
        (commute, re.match(r"## \S+ (\d+ min to|.+ drive time unavailable)", c)),
        (weather, re.match(r"## \S+ (Dry commute|Showers on|No forecast)", c)),
        (gmail, "Gmail Triage Digest" in head),
        (unsure, "Unsure — need your call" in head),
        (brief, re.match(r"## ☀️ .* stor", c)),
        (food_sync, "Food Receipts Synced" in title),
        (food_week, "Food Weekly Report" in title),
        (food_pay, "Reminder" in head and "food expenses" in head),
        (econ, "Economy Barometer" in head),
        (lta, "Car Plate Bidding" in head),
        (calendar, "Upcoming events" in head),
        (meds, head.startswith("💊") and "medication" in head),
        (spotify, "Spotify Playlist Refresh" in head or (head.startswith("✨") and "song" in head)),
        (sync, "live on the Pi" in title),
        (upgrade, "Post-upgrade watch" in title),
        (vault, "Vault Audit" in head or re.match(r"## \S+ Vault ", head)),
        (backup, "Hermes Backup" in head),
    ]
    for fn, hit in rules:
        if hit:
            return fn
    return generic


def push_text(msg, following=()):
    """(kind, text) for one message, or None to send nothing."""
    fn = kind_of(msg)
    if fn is None:
        return None
    try:
        out = fn(msg, following)
    except Exception:  # noqa: BLE001 — a post in a new shape must still reach the glasses
        out = None
    if not out:
        return "generic:" + fn.__name__, generic(msg)
    return fn.__name__, out
