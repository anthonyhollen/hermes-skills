#!/usr/bin/env python3
"""Tests for the G2 relay: layouts, delivery rules and the watchdog. No network.

    python3 scripts/test_g2_relay.py

Where the real message builders can be imported (repo checkout, Python 3.10+),
their current output is fed through the layouts, so a changed post format fails
here instead of silently falling back on the glasses.
"""
import importlib
import io
import os
import sys
import tempfile
import time
import urllib.error
from contextlib import redirect_stdout
from datetime import date

sys.dont_write_bytecode = True
HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.normpath(os.path.join(HERE, "..", "..", "..", ".."))
sys.path[:0] = [HERE, os.path.join(ROOT, "scripts")]
import g2_layouts as g2  # noqa: E402
import g2_relay as relay  # noqa: E402

RESULTS = {"ok": 0, "fail": 0, "skipped": []}


def check(name, got, want):
    if got == want:
        RESULTS["ok"] += 1
    else:
        RESULTS["fail"] += 1
        print("FAIL {}\n  got : {!r}\n  want: {!r}".format(name, got, want))


def fits(name, text):
    rows = text.split("\n")
    check(name + " fits the pop-up",
          (bool(text.strip()), len(rows) <= g2.ROWS, all(g2.width(r) <= g2.WIDTH for r in rows),
           all(g2.drawable(c) for r in rows for c in r)),
          (True, True, True, True))


def msg(content="", title="", description="", fields=()):
    embeds = [{"title": title, "description": description,
               "fields": [{"name": n, "value": v} for n, v in fields]}] if title or description or fields else []
    return {"content": content, "embeds": embeds}


def shows(name, message, kind, text, following=()):
    got = g2.push_text(message, following)
    check(name, got, (kind, text) if kind else None)
    if got:
        fits(name, got[1])


# ── fixed formats ─────────────────────────────────────────────────────────

def fixtures():
    shows("meds", msg("💊 Hey <@1>! Time to take your cholesterol medication tonight. Stay healthy!"),
          "meds", "▲ Medication time\nTake your cholesterol pill tonight")
    shows("food payment", msg("<@1> 🍔 Reminder: make payment for **Nov 2026** food expenses. Total **S$444.40**."),
          "food_pay", "Pay food expenses: S$444.40 (Nov 2026)")
    shows("food sync", msg(title="🍜 Food Receipts Synced — Dec 2026",
                           description="• `2026-12-30` · *Sample Eatery (Town)* (Grab) · **S$20.00**\nMTD total: S$1,111.10"),
          "food_sync", "Food +S$20.00 · Dec S$1,111.10")
    shows("food weekly", msg(title="📊 Food Weekly Report — Dec 2026 (Dec 20 – Dec 26)",
                             description="Weekly Total: S$123.40\nMTD Total: S$999.90\n"
                                         "2026-12-20 · Somewhere (Grab) · S$30.00\n2026-12-21 · Else (Panda) · S$9.00"),
          "food_week", "Week: S$123.40 · Dec 20 – Dec 26\nOrders: 2\nMonth: S$999.90")
    shows("economy", msg("🇸🇬  **Singapore Economy Barometer** — 27-Dec-2026\n\n"
                         "**Contracting**  ·  score -47  ·  3/10 indicators improving\n\n```\n"
                         "GDP (y/y)                 +6.1%  ▼ -0.5pp   🔴  3Q\n"
                         "NODX (y/y)               +28.3%  ▼ -2.0pp   🔴  Nov\n```"),
          "econ", "SG economy: Contracting\n3 of 10 indicators up · score -47\nGDP +6.1% ▼ · Exports +28.3% ▼")
    shows("car plates", msg("## 🚗 Car Plate Bidding Check - 25-Dec-2026\n1. **SPM** open\n2. **SPN** open"),
          "lta", "Car plate bidding is open\nPrefixes: SPM and SPN\nChecked 25 Dec")
    shows("calendar", msg("## 📅 Upcoming events (next 4 weeks)\n\n- **1 Jan 2027**\n  - School closed\n"
                          "- **8 Jan 2027**\n  - 15:30 — Check up at Some Mall, 1 Road 123456\n"
                          "  - 21:00 — Dinner at Jumbo\n- **9 Jan 2027**\n  - Not shown"),
          "calendar", "1 Jan: School closed\n8 Jan 15:30: Check up\n8 Jan 21:00: Dinner at Jumbo")
    shows("unsure", msg("**❓ Unsure — need your call (1 email(s)):**\n• `UOB <a@uob.com.sg>`: Scam alert\n_Left unread._"),
          "unsure", "1 email needs your call: UOB")
    shows("brief", msg("## ☀️ Thu 31 Dec · 15 stories", description="**[Headline](<https://x.y>)**", title="AI models"),
          "brief", "Brief ready: 15 stories · Thu 31 Dec")
    shows("brief story card", msg(title="Apple", description="**[Headline](<https://x.y>)**"), None, "")
    shows("brief story card, no section", msg(description="**[Headline](<https://x.y>)**"), None, "")
    shows("brief without stories", msg("## ☀️ Thu 31 Dec · no stories today"),
          "brief", "Brief: no stories today · Thu 31 Dec")
    shows("skill sync", msg(title="🟢 1 change is live on the Pi",
                            description="**Gmail triage 2.5.0**\n• Counts sit under the title.\n🚀 Live now · `7014484`"),
          "sync", "Gmail triage 2.5.0 is live · 7014484\nCounts sit under the title.")
    shows("upgrade done", msg(title="✅ Post-upgrade watch complete", fields=[("Issues", "4 raised · 1 still open")]),
          "upgrade", "Upgrade watch done: 1 issue still open")
    shows("backup", msg("✅ **Hermes Backup Complete** (2026-12-27 03:06:11)\n• Size: 184.7 MB (encrypted 184.8 MB)\n"
                        "• state.db verified: ✅\n• Local retention: 5/5"),
          "backup", "Backup: OK\nSize: 184.7 MB\nTime: 27 Dec 03:06")
    shows("backup failed", msg("❌ **Hermes Backup FAILED** (2027-01-03 03:00:09)\nzip CRC check failed"),
          "backup", "▲ Backup: FAILED\nzip CRC check failed\nTime: 3 Jan 03:00")
    shows("backup not uploaded", msg("⚠️ **Hermes Backup** (2027-01-03 03:00:09) — local zip created (184.0 MB, "
                                     "state.db ✅) but **Drive upload failed**: quota. Local copy retained."),
          "backup", "▲ Backup: Drive upload failed\nLocal copy kept\nTime: 3 Jan 03:00")
    shows("failed job", msg("⚠️ Cron 'Run the daily Spotify playlist refresh — poll, sync' failed: Script exited "
                            "with code 1. No model was invoked."),
          "cron_fail", "▲ Failed: Spotify playlist refresh")
    for heading, want in (("✨ 9 new songs today · 2 just released\n❓ 3 old favourites need your decision",
                           "Playlist: 9 new songs, 3 to decide"),
                          ("✨ 1 new song today", "Playlist: 1 new song, none to decide"),
                          ("🔁 No new songs today · 4 repeats\n🧵 2 skipped favourites: too slow for the car?",
                           "Playlist: no new songs, 2 to decide")):
        shows("spotify", msg("## 🎵 Spotify Playlist Refresh\n" + heading), "spotify", want)
    shows("unknown post", msg("## 🧠 Token Usage Weekly Report — December 2026"),
          "generic", "Token Usage Weekly Report — December\n2026")
    shows("unknown shape of a known post", msg("## 📅 Upcoming events (next 4 weeks)\n\nSomething new"),
          "generic:calendar", "Upcoming events (next 4 weeks)\nSomething new")
    shows("a post quoting another skill", msg("🩺 **Vault Audit** — 27-Dec-2026\n\n✅ **Auto-fixed (1):**\n"
                                              "- Spotify Playlist Refresh.md — OCBC card payment due, Upcoming events"),
          "vault", "Vault audit: 0 to review · 1 fixed")
    for noise in ("♻️ Gateway online — Hermes is back.", "⚠️ Hermes is restarting — send again.",
                  "• **[Story](<https://x.y>)**", "### Maybe relevant\n…", "__\u200b42 articles scanned · 3 must-read__",
                  "- **9 Feb 2027**\n  - continued", "👉 **Routines** · more", "**SG Commute** · v1 → v2",
                  "## 📬 Gmail Triage Digest — 7:10 AM SGT (page 2)"):
        shows("noise " + noise[:20], msg(noise), None, "")
    for spoken in ("• a bullet someone wrote", "- **bold** item", "__underlined__ note"):
        check("not noise " + spoken, g2.push_text(msg(spoken)) is not None, True)


def warnings():
    """Failure and warning variants must never read as normal news."""
    shows("sentinel alert", msg(title="🚨 Post-upgrade watch · sentinel",
                                description="the Hermes gateway service isn't running."),
          "upgrade", "▲ Upgrade watch alert\nthe Hermes gateway service isn't running.")
    shows("food total may be short", msg("🍔 Reminder: make payment for **Dec 2026** food expenses. "
                                         "Total **S$444.40**.\n_Heads-up: some orders may be missing from this total._"),
          "food_pay", "Pay food expenses: S$444.40 (Dec 2026)\n▲ Total may be missing orders")
    new = "• `2026-12-30` · *A* (Grab) · **S$10.00**"
    old = "🔄 `2026-12-29` · *B* (Grab) · **S$126.40** _(updated)_"
    total = "\n\n*Sheet updated — MTD total: S$1,111.10*"
    shows("updated row is not new spending", msg(title="🍔 Food Receipts Synced — December 2026",
                                                 description=old + "\n" + new + total),
          "food_sync", "Food +S$10.00 · December S$1,111.10")
    shows("updates only", msg(title="🍔 Food Receipts Synced — December 2026", description=old + total),
          "food_sync", "Food: 1 order updated · December S$1,111.10")
    shows("weekly counts rows without a provider",
          msg(title="🍔 Food Weekly Report — December (Dec 20 – Dec 26)",
              description="2026-12-20 · A (Grab) · S$5.00\n2026-12-21 · B · S$6.00\n\n*Weekly Total: S$11.00*\n"
                          "**MTD Total: S$20.00**"),
          "food_week", "Week: S$11.00 · Dec 20 – Dec 26\nOrders: 2\nMonth: S$20.00")
    failed = ("<@1> ⚠️ CC payment reminder problem: 7008/due (403), 5999/3day (403)\n"
              "The reminder(s) that could not be sent:\n"
              "**No payment reminder needed** (due 22-12-2026)\n"
              "🔴 **Payment due today!** (24-12-2026) Please pay immediately.\n• 90°N (7008): **S$111.10**\n"
              "💳 Reminder: OCBC card payment due in 3 days (27-12-2026).\n• 365 (5999): **S$222.20**")
    shows("each unsent reminder keeps its own due date", msg(failed), "card_bill",
          "▲ Card reminder problem: see #alerts\n▲ OCBC 7008: S$111.10 due TODAY\n"
          "OCBC 5999: S$222.20 due in 3 days")
    stale = "## ☁️ Dry commute tomorrow\n🏠 Morning: Cloudy\n🏢 Afternoon: Cloudy\n-# Forecast: NEA last updated 27 Dec 05:00"
    shows("stale evening forecast", msg(stale), "weather",
          "Tomorrow Morning: Cloudy\nAfternoon: Cloudy\n▲ Old forecast: NEA not updating")
    shows("stale commute forecast", msg("## 🟢 36 min to Innovis (+2min)\n🟢 PM2.5: Good (15)\n"
                                        "🏠 Now ☁️ › 🏢 PM ⛅ › 🏠 Night ☁️\n-# Forecast: NEA last updated 27 Dec 05:00"),
          "commute", "Drive: 36 min to Innovis (+2min)\nSky: cloudy now, PM partly cloudy (old)\nAir: PM2.5 15")


def emoji():
    check("57 drawable emoji, 24 px each",
          (len(g2.EMOJI), all(g2.drawable(c) and g2.width(c) == 24 for c in g2.EMOJI)), (57, True))
    with open(os.path.join(HERE, "..", "references", "g2-popup.md"), encoding="utf-8") as fh:
        listed = fh.read().split("### Draw as pictures")[1].split("```")[1]
    check("the reference lists the same emoji as the code", set("".join(listed.split())), g2.EMOJI)
    check("box and blank emoji are still dropped", g2.clean("🌞 💰 ✅ ⚠️ 🚗 🏠 👎 ok"), "ok")
    check("skin tone and variation selector go, the emoji stays", g2.clean("👍🏻 ❤️ done"), "👍 ❤ done")
    head = "## 📅 Upcoming events (next 4 weeks)\n\n- **1 Jan 2027**\n  - "
    shows("emoji in a calendar entry", msg(head + "Birthday 🎂"), "calendar", "1 Jan: Birthday 🎂")
    long_row = g2.push_text(msg(head + "🎂" * 40))[1]
    fits("a row of emoji is cut to width", long_row)
    check("and marked as cut", long_row.endswith("…"), True)
    shows("brief story card with its section emoji",
          msg(title="🤖 AI models", description="Headline only"), None, "")


# ── current builders ──────────────────────────────────────────────────────

def load(name, *paths):
    sys.path[:0] = list(paths)
    try:
        return importlib.import_module(name)
    except Exception as exc:  # noqa: BLE001
        RESULTS["skipped"].append("{} ({})".format(name, type(exc).__name__))
        return None


def commute_and_weather():
    mc, ew = load("morning_commute"), load("evening_weather")
    if not (mc and ew):
        return
    route = {"err": None, "delta": 2, "minutes": 36, "emoji": "🟢", "warnings": []}
    fc = {"pm": "Thundery Showers", "night": "Cloudy", "temp": "24–33°C", "outlook": "Thundery showers",
          "err": None, "stale": None}
    now = {"text": "Cloudy", "err": None, "note": None}
    rain = {"mm": 0.0, "flood": "clear", "window": None, "notes": []}
    air = {"value": 15, "err": None}
    sky = "Sky: cloudy now, PM storms · 24–33°C"

    def morning(name, want, **over):
        parts = dict(route=route, fc=fc, now=now, rain=rain, air=air)
        parts.update(over)
        text = mc.render("Innovis", "Kent Ridge", parts["route"], parts["fc"], parts["now"], parts["rain"],
                         parts["air"])
        shows("commute " + name, msg(text), "commute", want)

    drive = "Drive: 36 min to Innovis (+2min)"
    morning("dry", "{}\n{}\nAir: PM2.5 15 · no floods".format(drive, sky))
    morning("raining", "{}\n{}\nAlert: Raining at Kent Ridge".format(drive, sky), rain=dict(rain, mm=2.0))
    morning("flood", "{}\n{}\nAlert: Raining at Kent Ridge · flood alert".format(drive, sky),
            rain=dict(rain, mm=8.0, flood="active"))
    morning("detour", "Innovis 48 min (+14) · check route",
            route=dict(route, delta=14, minutes=48, emoji="🔴", warnings=["Route may be inaccurate — verify manually"]))
    morning("no traffic data", "Drive: 36 min to Innovis\n{}\nAir: PM2.5 15 · no floods".format(sky),
            route=dict(route, delta=None))
    morning("no route", "Drive: time to Innovis unavailable\n{}\nAir: PM2.5 15 · no floods".format(sky),
            route=dict(route, err="timeout"))

    def evening(name, am, pm, want):
        text = ew.render(now, {"home_am": am, "office_am": am, "office_pm": pm, "temp": "24–33°C", "note": None})
        shows("weather " + name, msg(text), "weather", want)

    evening("normal", "Cloudy", "Thundery Showers",
            "Tomorrow Morning: Cloudy\nAfternoon: Thundery showers\nTemp: 24–33°C")
    evening("nothing published", "", "", "Tomorrow: no forecast published")


def card_bills():
    skill = os.path.join(ROOT, "skills", "productivity", "cc-bill-review")
    reminder = load("scripts.reminder", skill)
    if not reminder:
        return
    due = date(2026, 12, 24)

    def card(suffix, total, due_on=due):
        return {"card_suffix": suffix, "total_due": total, "due": due_on,
                "due_date_str": due_on.strftime("%d-%m-%Y"), "statement": date(2026, 12, 1), "year_month": "2026-12"}

    both = [card("7008", 111.10), card("5999", 222.20)]

    def post(kind, group, today, paid=(), failed=False):
        return msg(reminder._message(kind, group, list(paid), today, failed)["text"])

    def bill(name, want, message, following=()):
        shows("card " + name, message, "card_bill", want, following)

    bill("3 days, both cards", "OCBC 7008: S$111.10 due in 3 days\nOCBC 5999: S$222.20 due in 3 days\n"
         "Total S$333.30", post("3day", both, date(2026, 12, 21)))
    bill("tomorrow", "OCBC 7008: S$111.10 due TOMORROW", post("3day", both[:1], date(2026, 12, 23)))
    bill("due today, both cards", "▲ OCBC 7008: S$111.10 due TODAY\n▲ OCBC 5999: S$222.20 due TODAY\n"
         "Total S$333.30", post("due", both, due))
    bill("overdue is never 'today'", "▲ OCBC 7008: S$111.10 OVERDUE (24 Dec)", post("due", both[:1], date(2026, 12, 26)))
    bill("part paid", "▲ OCBC 7008: S$11.10 left, due TODAY",
         post("due", both[:1], due, [{"card": "7008", "amount": 100.0, "date": "2026-12-20"}]))
    bill("one card paid, one owing", "▲ OCBC 7008: S$111.10 due TODAY\nOCBC 5999: S$222.20 paid 22 Dec",
         post("due", both, due, [{"card": "5999", "amount": 222.20, "date": "2026-12-22"}]))
    bill("all paid", "No card payment needed (due 24 Dec)\nOCBC 7008: S$111.10 paid 20 Dec\n"
         "OCBC 5999: S$222.20 paid 22 Dec",
         post("due", both, due, [{"card": "7008", "amount": 111.10, "date": "2026-12-20"},
                                 {"card": "5999", "amount": 222.20, "date": "2026-12-22"}]))
    bill("payment check failed", "▲ OCBC 7008: S$111.10 due TODAY\nPayment check failed: may be paid",
         post("due", both[:1], due, failed=True))

    later = card("5999", 100.0, date(2026, 12, 29))
    bill("two reminders in one run, overdue first",
         "▲ OCBC 7008: S$111.10 OVERDUE (24 Dec)\nOCBC 5999: S$100.00 due in 3 days\nTotal S$211.10",
         post("3day", [later], date(2026, 12, 26)), [post("due", both[:1], date(2026, 12, 26))])

    reminder.get_config = lambda _key: None
    nudge = reminder._statement_nudge(
        [{"card_suffix": s, "year_month": "2026-11"} for s in ("7008", "5999")], date(2026, 12, 9))[0]
    bill("statement nudge", "No statement yet for 7008 and 5999", msg(nudge["text"]))

    unsent = reminder._message("due", both[1:], [], due, False)["text"]
    bill("sender failure", "▲ Card reminder problem: see #alerts\n▲ OCBC 5999: S$222.20 due TODAY",
         msg("<@1> ⚠️ CC payment reminder problem: 5999/due (403 Missing Permissions)\n"
             "The reminder(s) that could not be sent:\n" + unsent))
    bill("sender broken", "▲ Card reminders failed: check due dates",
         msg("<@1> ⚠️ CC payment-reminder cron is BROKEN — the skill failed to import (X: y)."))


def gmail():
    gr = load("gmail_report")
    if not gr:
        return
    sections = [("🔴 Action", ["1. `no-reply@dropbox.com`: New sign in", "2. `Google <a@google.com>`: Security alert"]),
                ("🟡 Read Later", ["No important emails."])]
    title = gr.card_messages("7:10 PM SGT", ["🔴 2 action    🟡 0 later    ⚪ 5 filed"], 1, sections, "")[0]
    shows("gmail action", title, "gmail", "▲ 2 emails need action\nDropbox: New sign in\nGoogle: Security alert")
    calm = gr.card_messages("7:10 PM SGT", ["🔴 0 action    🟡 1 later    ⚪ 1 filed"], 1, [], "")[0]
    shows("gmail calm", calm, "gmail", "Mail: 0 action · 1 later · 1 filed")
    quiet = gr.card_messages("7:10 AM SGT", ["No new emails since last digest.", "⚠️ Triage last ran 2 days ago"],
                             1, [], "")[0]
    shows("gmail quiet with warning", quiet, "gmail", "Mail: no new emails\nTriage last ran 2 days ago")


def vault():
    va = load("vault_audit")
    if not va:
        return
    va.gt_crons = lambda: []

    def report(*found):
        va.FINDINGS.clear()
        for check_id, severity, target, detail, applied in found:
            va.add(check_id, severity, target, detail)
            va.FINDINGS[-1]["applied"] = applied
        return msg(va.build_digest())

    fixed = ("skill-version", "auto", "SG Commute.md", "productivity/sg-commute version note=v1.0 actual=v1.1", True)
    review = ("links", "review", "Home.md", "dangling wikilink [[Gone]]", False)
    shows("vault card with review", report(fixed, review), "vault", "Vault audit: 1 to review · 1 note fixed")
    shows("vault card clean", report(), "vault", "Vault audit: 0 to review · 0 notes fixed")


# ── delivery ──────────────────────────────────────────────────────────────

def post_at(seconds_ago, content, **extra):
    message = {"id": relay.snowflake(time.time() - seconds_ago), "content": content, "type": 0,
               "author": {"bot": True}, "embeds": []}
    message.update(extra)
    return message


class FakeDiscord:
    def __init__(self, messages, fail_on=(), code=500):
        self.messages, self.fail_on, self.code, self.posted, self.calls = messages, set(fail_on), code, [], 0

    def latest_id(self, _channel):
        return max((m["id"] for m in self.messages), key=int, default=None)

    def after(self, _channel, last_id):
        return sorted((dict(m) for m in self.messages if int(m["id"]) > int(last_id)), key=lambda m: int(m["id"]))

    def post(self, _channel, text, nonce=None):
        self.calls += 1
        if self.calls in self.fail_on:
            raise urllib.error.HTTPError("u", self.code, "x", {}, io.BytesIO())
        self.posted.append(text)


def run(api, state, folder):
    with redirect_stdout(io.StringIO()):
        return relay.relay(api, "a", "b", state, os.path.join(folder, "state.json"), sleep=lambda _s: None)


def delivery(folder):
    old = post_at(600, "Old post")
    api, state = FakeDiscord([old]), {}
    run(api, state, folder)
    check("first run replays nothing", (api.posted, state["last_id"]), ([], old["id"]))

    api.messages += [post_at(300, "One"), post_at(290, "♻️ Gateway online"),
                     post_at(280, "a person", author={"bot": False}),
                     post_at(270, "answer to a person", type=19, referenced_message={"author": {"bot": False}}),
                     post_at(265, "thread notice", type=18), post_at(263, "silent post", flags=4096),
                     post_at(260, "Two")]
    run(api, state, folder)
    check("only real posts, in order", api.posted, ["One", "Two"])
    check("moved past everything", state["last_id"], api.messages[-1]["id"])
    run(api, state, folder)
    check("nothing is sent twice", api.posted, ["One", "Two"])

    state = {"last_id": old["id"]}
    api = FakeDiscord([old, post_at(100, "A"), post_at(90, "B"), post_at(80, "C")], fail_on=[2])
    try:
        run(api, state, folder)
        check("a failed post raises", False, True)
    except urllib.error.HTTPError:
        check("a failed post stops the run", (api.posted, state["last_id"]), (["A"], api.messages[1]["id"]))
    run(api, state, folder)
    check("and is retried without repeats", api.posted, ["A", "B", "C"])

    state = {"last_id": old["id"]}
    api = FakeDiscord([old, post_at(100, "A"), post_at(90, "B")], fail_on=[1], code=400)
    run(api, state, folder)
    check("a refused text does not block the queue", api.posted, ["B"])

    due = "<@1> 🔴 **Payment due today!** (24-12-2026) Please pay immediately.\n• 90°N ({}): **S${}**"
    soon = "<@1> 💳 Reminder: OCBC card payment due in 3 days (29-12-2026).\n• 365 (5999): **S$100.00**"
    state = {"last_id": old["id"]}
    api = FakeDiscord([old, post_at(100, due.format("7008", "111.10")), post_at(99, soon)])
    run(api, state, folder)
    check("card reminders of one run share a pop-up", api.posted,
          ["▲ OCBC 7008: S$111.10 due TODAY\nOCBC 5999: S$100.00 due in 3 days\nTotal S$211.10"])

    state = {"last_id": old["id"]}
    api = FakeDiscord([old, post_at(100, due.format("7008", "111.10")),
                       post_at(99, "<@1> 📄 No Jan 2027 statement imported yet for 1234 — share the PDF.")])
    run(api, state, folder)
    check("an unreadable card post does not swallow the others",
          (len(api.posted), api.posted[0]), (2, "▲ OCBC 7008: S$111.10 due TODAY"))

    state = {"last_id": relay.snowflake(time.time() - 90000)}
    api = FakeDiscord([post_at(40000, "stale 1"), post_at(30000, "stale 2"), post_at(100, "fresh")])
    run(api, state, folder)
    check("after an outage old posts are summed up", api.posted,
          ["2 older posts in #alerts not sent here", "fresh"])

    state = {"last_id": old["id"]}
    api = FakeDiscord([old] + [post_at(200 - n, "post {}".format(n)) for n in range(12)])
    run(api, state, folder)
    check("a burst is capped", (len(api.posted), api.posted[-1]), (8, "5 more posts in #alerts"))
    check("and fully consumed", state["last_id"], api.messages[-1]["id"])

    waits = []
    api = FakeDiscord([old, post_at(2, "just now")])
    with redirect_stdout(io.StringIO()):
        relay.relay(api, "a", "b", {"last_id": old["id"]}, os.path.join(folder, "s.json"), sleep=waits.append)
    check("waits for a burst to finish", (bool(waits), api.posted), (True, ["just now"]))


def watchdog(folder):
    os.environ["G2_STATE_DIR"] = folder
    dog = load("g2_watchdog")
    if not dog:
        return
    state = os.path.join(folder, "state.json")
    sent = []
    relay.save(state, {"heartbeat": time.time()})
    with redirect_stdout(io.StringIO()):
        dog.main(send=sent.append)
        check("watchdog is silent while healthy", sent, [])
        relay.save(state, {"heartbeat": time.time() - 3600})
        dog.main(send=sent.append)
        dog.main(send=sent.append)
    check("watchdog says once that the relay stopped", len(sent), 1)
    fits("watchdog text", sent[0])


if __name__ == "__main__":
    fixtures()
    warnings()
    emoji()
    commute_and_weather()
    card_bills()
    gmail()
    vault()
    with tempfile.TemporaryDirectory() as tmp:
        delivery(tmp)
    with tempfile.TemporaryDirectory() as tmp:
        watchdog(tmp)
    print("{} passed, {} failed{}".format(RESULTS["ok"], RESULTS["fail"],
          "; skipped: " + ", ".join(RESULTS["skipped"]) if RESULTS["skipped"] else ""))
    sys.exit(1 if RESULTS["fail"] else 0)
