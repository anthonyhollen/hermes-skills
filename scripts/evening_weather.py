#!/usr/bin/env python3
"""Evening Weather Forecast (job c967) — no_agent script.

Prints tomorrow's commute outlook to stdout. The cron system delivers stdout to
Discord (deliver=discord:...), so this script does NOT call the Discord API.

The short layout is user-approved (2026-12-27): the heading says whether tomorrow
morning's commute is wet, then Tonight (home, 2-hr nowcast), Morning and
Afternoon (24-hr forecast blocks; Afternoon is the office's region) and the
temperature. `-#` footnotes appear only when something is missing or stale.

Forecast fetching, icons and destinations come from morning_commute.py beside
this file, so the two reports cannot drift apart.
"""
import os, re, sys
from datetime import datetime, timedelta

sys.dont_write_bytecode = True
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import morning_commute as mc

URL_24 = "https://api-open.data.gov.sg/v2/real-time/api/twenty-four-hr-forecast"
# The bulletin in force at 22:00 is normally issued after 17:30. One older than this
# means the feed stalled during the day.
STALE_AFTER = timedelta(hours=8)


def severity(text):
    """0 = dry; higher = worse, for choosing which end of the commute to show."""
    if not mc.is_wet(text):
        return 0
    t = text.lower()
    base = 4 if any(w in t for w in ("thunder", "lightning", "storm")) else 2
    if "heavy" in t:
        return base + 1
    light = any(w in t for w in ("light rain", "light shower", "drizzle", "passing"))
    return base - 1 if light else base


def tomorrow_of(now):
    """Date of the next morning commute: tomorrow, or today if the run slipped
    past midnight."""
    return (now + timedelta(days=1)).date() if now.hour >= 6 else now.date()


def block(periods, date, hour, region):
    """Forecast text for `region` in the 24-hr block starting on `date` at
    `hour`:00, picked by the block's own timePeriod (the blocks slide with the
    clock, so never by index). None if there is no such block."""
    for p in periods:
        tp = p.get("timePeriod") if isinstance(p, dict) else None
        start = mc._parse_ts(tp.get("start")) if isinstance(tp, dict) else None
        if start is None or start.date() != date or start.hour != hour:
            continue
        try:
            return mc._fc_text(p["regions"][region]).strip() or None
        except Exception:
            return None
    return None


def fetch_tomorrow(now):
    """Tomorrow's blocks from the 24-hr forecast. The morning commute runs from
    home to the office, so both regions are read. `note` is set only when
    something is missing or stale."""
    date = tomorrow_of(now)
    profile = mc.DEST_PROFILES[mc.SCHEDULE.get(date.weekday(), "innovis")]
    out = {"home_am": None, "office_am": None, "office_pm": None, "temp": None, "note": None}
    try:
        d = mc.curl_json(URL_24, want=lambda x: ((x or {}).get("data") or {}).get("records"))
        rec = d["data"]["records"][0]
        periods = rec.get("periods") or []
        out["home_am"] = block(periods, date, 6, mc.HOME_REGION)
        out["office_am"] = block(periods, date, 6, profile["region"])
        out["office_pm"] = block(periods, date, 12, profile["region"])
        # A stalled feed: its temperature is not tomorrow's, and the reader should
        # know how old the rows are.
        issued = mc._parse_ts(rec.get("updatedTimestamp"))
        if issued is not None and now - issued > STALE_AFTER:
            out["note"] = "NEA last updated %s" % issued.strftime("%d %b %H:%M")
            return out
        general = rec.get("general")
        t = general.get("temperature") if isinstance(general, dict) else None
        if isinstance(t, dict) and t.get("low") is not None and t.get("high") is not None:
            out["temp"] = "%s–%s°C" % (t["low"], t["high"])
        ends = [end for end, text in (("home", out["home_am"]), ("office", out["office_am"]))
                if not text]
        missing = []
        if ends:
            missing.append("morning" if len(ends) == 2 else "%s morning" % ends[0])
        if not out["office_pm"]:
            missing.append("afternoon")
        if not out["temp"]:
            missing.append("temperature")
        if missing:
            out["note"] = "%s not published" % ", ".join(missing)
    except Exception as e:
        print("evening_weather: 24hr forecast unavailable: %s" % mc._safe_err(e), file=sys.stderr)
        out["note"] = "no data from NEA"
    return out


def row(place, label, text):
    """"🏠 Morning: ⛅ Partly cloudy". Wording with no known icon prints alone."""
    if not text:
        return "%s %s: ❔" % (place, label)
    words = re.sub(r"\s*\((?:Day|Night)\)", "", text).strip().capitalize()
    icon = mc.wx_icon(text)
    return "%s %s: %s%s" % (place, label, "" if icon == text else icon + " ", words)


def render(nowcast, day):
    home, office, pm = day["home_am"], day["office_am"], day["office_pm"]
    tonight = (nowcast["text"] or "").strip()
    # The Morning row is home's forecast unless the office end is worse — then
    # show that, so the row never plays down or contradicts the heading.
    place, morning = ("🏢", office) if severity(office) > severity(home) else ("🏠", home)
    # Wet if either end of the commute is; "Dry" only when both are known — a
    # missing forecast must never read as dry.
    if severity(morning):
        lines = ["## %s Showers on tomorrow's commute" % mc.wx_emoji(morning)]
    elif home and office:
        icon = mc.wx_icon(home)
        lines = ["## %s Dry commute tomorrow" % (mc.wx_emoji(home) if icon == home else icon)]
    else:
        lines = ["## ❔ No forecast for tomorrow's commute"]

    if tonight or morning or pm:
        lines.append(row("🏠", "Tonight", tonight))
    if morning:
        lines.append(row(place, "Morning", morning))
    if pm:
        lines.append(row("🏢", "Afternoon", pm))
    if day["temp"]:
        lines.append("🌡️ " + day["temp"])

    if day["note"]:
        lines.append("-# Forecast: %s" % day["note"])
    if nowcast["err"]:
        lines.append("-# Tonight: no data from NEA")
    elif nowcast["note"]:
        lines.append("-# Tonight: %s" % nowcast["note"])
    elif not tonight:
        lines.append("-# Tonight: not published")
    return "\n".join(lines)


def main(now=None):
    now = now or datetime.now(mc.SGT)
    date = tomorrow_of(now)
    quiet = mc.paused("evening", datetime(date.year, date.month, date.day, 7, 25, tzinfo=mc.SGT), now)
    if quiet:
        print(quiet)
        return
    print(render(mc.fetch_nowcast(), fetch_tomorrow(now)))


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        # Last-resort guard: a traceback on stdout would be delivered to Discord
        # verbatim by the cron system. Emit a minimal valid report instead.
        print("## ❔ No forecast for tomorrow's commute\n"
              "-# Weather data unavailable right now")
        print("evening_weather fatal: %s" % e, file=sys.stderr)
