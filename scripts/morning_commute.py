#!/usr/bin/env python3
"""Morning Commute Report (job b617) — no_agent replacement.

Computes the SG morning commute report (traffic-aware drive time + static map,
rain/flood, air quality, weather). The short layout in render() is user-approved:
drive time as the heading, anything needing attention directly under it.

Modes:
  (no args)            cron mode: posts report + map to #alerts itself as ONE Discord
                       message, then prints [SILENT] (+ the report, for the cron
                       archive) so the scheduler delivers nothing. The scheduler can't
                       do this: it sends text, then each MEDIA: file as its own message.
                       If the post fails, falls back to printing the report + a MEDIA:
                       tag for the scheduler to deliver (two messages, but not lost).
  innovis|amk          print only (testing; posts nothing). Same for env DEST.
  [dest] --post-to ID  post to channel ID (e.g. the playground) instead of #alerts.

Ported from skills/productivity/sg-commute/references/commute-report.md.
Each source is fetched inside its own try/except, so one failing upstream API
degrades its own line only, not the whole report.

Destination is derived from the weekday via SCHEDULE (Tue/Wed/Thu→Innovis since
2026-10-14; Wed was AMK). The AMK profile stays in DEST_PROFILES so it can be put
back on any day by editing SCHEDULE. Override for testing with argv[1] in
{innovis, amk} or env DEST.

evening_weather.py imports from this module (curl_json, fetch_nowcast, the text/
icon helpers, DEST_PROFILES, SCHEDULE) — check it when changing those.
"""
import json, math, os, re, subprocess, sys, time, urllib.error, urllib.parse, urllib.request, uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

ORIGIN = "Pasir Ris Grove Singapore"
INNOVIS = "2 Fusionopolis Way, Singapore 138634"
AMK = "12 Ang Mo Kio Street 64, Singapore 569088"
SGT = timezone(timedelta(hours=8))
ALERTS_CHANNEL = "1499972245437550602"   # #alerts; same as the cron job's deliver target
# A reading older than this is a stalled feed, not "now" (live lag is normally
# minutes for rain/flood; PM2.5 is stamped by the hour).
RAIN_MAX_AGE = FLOOD_MAX_AGE = timedelta(minutes=30)
PM_MAX_AGE = timedelta(hours=2)

# Destination profiles. Keep AMK here even while no day uses it — its route (direct,
# ≥8 km floor) and rain station (S109) are on file for restoring it to any day.
# `region` is the data.gov.sg 24-hr forecast region the destination is in (the "PM"
# icon). The API gives one reference point per region, not borders, so this is the
# nearest point: Innovis → south (3.5 km; central 7.4), AMK → north (4.2 km;
# central 4.7 — close, so check it if AMK is scheduled again).
DEST_PROFILES = {
    "innovis": {"label": "Innovis", "address": INNOVIS, "station": "S71",
                "rain_place": "Kent Ridge", "region": "south"},
    "amk": {"label": "AMK", "address": AMK, "station": "S109",
            "rain_place": "Ang Mo Kio", "region": "north"},
}
HOME_REGION = "east"   # Pasir Ris: the "Night" icon and the PM2.5 reading

# day-of-week (Mon=0) → profile slug. To move AMK back to a day, set that day to
# "amk" here (e.g. 2: "amk" restores the old Wednesday). A day outside Tue–Thu
# also needs the cron schedule extended: hermes cron edit b617d89da15b.
SCHEDULE = {
    1: "innovis",
    2: "innovis",   # Wed: AMK until 2026-10-14
    3: "innovis",
}


def _env_val(name):
    """Read a config value from os.environ or, failing that, ~/.hermes/.env.
    The cron scheduler does NOT export ~/.hermes/.env into no_agent scripts, so
    we parse the file directly. Tolerates an `export ` prefix and surrounding
    quotes. Returns None if absent."""
    v = os.environ.get(name)
    if v:
        return v
    try:
        with open(os.path.expanduser("~/.hermes/.env")) as f:
            for line in f:
                line = line.strip()
                if line.startswith("export "):
                    line = line[7:].strip()
                if line.startswith(name + "="):
                    return line.split("=", 1)[1].strip().strip('"').strip("'")
    except Exception:
        pass
    return None

# DATAGOV key lifts the anonymous ~5-req rate limit so the concurrent weather
# calls don't 429. GOOGLE key is for Directions + Static Maps. Both live in
# ~/.hermes/.env — never hardcode a key (it leaks into the skill files/backups).
_DATAGOV_KEY = _env_val("DATAGOV_API_KEY")
API_KEY = _env_val("GOOGLE_API_KEY") or ""


def curl_json(url, fail=False, tries=4, want=None):
    """Fetch + parse JSON with retries. data.gov.sg endpoints intermittently
    return empty/partial payloads; retry until `want(d)` holds (or give up).
    Sends the data.gov.sg API key (x-api-key) when present to lift the anonymous
    rate limit, and backs off ~10s on an explicit 429 so parallel sections'
    retries don't immediately re-trip it. want: predicate(parsed)->truthy."""
    d = None
    for i in range(tries):
        args = ["curl", "-s", "--max-time", "20"]
        # The data.gov.sg key goes to data.gov.sg ONLY (curl_json also fetches
        # Google Directions — never hand one provider's key to another).
        if _DATAGOV_KEY and url.startswith("https://api-open.data.gov.sg/"):
            args += ["-H", "x-api-key: " + _DATAGOV_KEY]
        if fail:
            args += ["-f"]
        args += [url]
        try:
            out = subprocess.run(args, capture_output=True, text=True, timeout=30)
            d = json.loads(out.stdout)
        except Exception:
            d = None
        if d is not None and (want is None or want(d)):
            return d
        if i < tries - 1:
            # Honour an explicit rate-limit (the API asks for ~10s) so concurrent
            # sections don't re-collide; otherwise the usual short retry wait.
            rate_limited = isinstance(d, dict) and (
                d.get("name") == "TOO_MANY_REQUESTS" or d.get("code") == 24)
            time.sleep(10 if rate_limited else 1.5)
    return d if d is not None else {}


def wx_emoji(text):
    t = (text or "").lower()
    if "thunder" in t or "lightning" in t or "storm" in t:
        return "\U0001F327️"   # 🌧️
    if "partly cloudy" in t:
        return "⛅"
    if "cloudy" in t or "overcast" in t:
        return "☁️"
    # "Heavy …" rain/showers must beat the generic rain branch below, which
    # would otherwise return the light glyph.
    if "heavy" in t and ("rain" in t or "shower" in t):
        return "\U0001F327️"   # 🌧️
    if "shower" in t or "rain" in t or "drizzle" in t:
        return "\U0001F326️"   # 🌦️
    # Fair/sunny follows the forecast's own Day/Night suffix (the ⛅ default
    # otherwise shipped for "Fair (Night)" and "Fair (Day)" alike).
    if "fair" in t or "sunny" in t:
        return "\U0001F319" if "night" in t else "☀️"   # 🌙 / ☀️
    return "⛅"


def _fc_text(v):
    """A forecast field is a {"code","text"} dict in some data.gov.sg v2 shapes and
    a plain string in others — return the text either way. (The 24hr endpoint's
    general.forecast already migrated string→dict; the 2hr endpoint hasn't yet, so
    normalise everywhere to survive it when it does.)
    Anything else becomes "": render() works on the text outside the per-source
    try/excepts, so a number or nested dict there would lose the whole report."""
    v = v.get("text") if isinstance(v, dict) else v
    return v if isinstance(v, str) else ""


def _safe_err(e):
    """Short, secret-free reason for an "unavailable" line. Exception text can carry a
    full request URL — a Static Maps TimeoutExpired repr includes `&key=<GOOGLE_API_KEY>`
    and the scheduler delivers stdout verbatim — so never interpolate raw exception text."""
    if isinstance(e, (KeyError, IndexError, TypeError, AttributeError)):
        return "no data — upstream empty or rate-limited"
    if isinstance(e, subprocess.TimeoutExpired):
        return "timed out"
    msg = re.sub(r"https?://\S+", "<url>", str(e))
    msg = re.sub(r"(?i)(key=|x-api-key:\s*)[^&\s'\"]+", r"\1<redacted>", msg)
    return msg[:160] or type(e).__name__


def is_wet(text):
    t = (text or "").lower()
    return any(w in t for w in ("thunder", "lightning", "storm", "shower", "rain", "drizzle"))


def wx_icon(text):
    """Icon for the Now › PM › Night line, which has no forecast text beside it:
    haze/fog and wind get their own icons, and wording wx_emoji doesn't know is
    printed as-is instead of passing as ⛅. None/blank → ❔."""
    if not text:
        return "❔"
    t = text.lower()
    if not is_wet(t):
        if "haz" in t or "mist" in t or "fog" in t:
            return "🌫️"
        if "windy" in t:
            return "💨"
        if not any(w in t for w in ("cloudy", "overcast", "fair", "sunny")):
            return text
    return wx_emoji(text)


def rain_emoji_label(mm_per_h):
    """Classify a rain RATE (mm/h) with the standard intensity bands. The rainfall
    API's value is a 5-MINUTE total (readingType "Rainfall 5 Minute Total"), so the
    caller converts ×12 first — the old bands were applied to the raw 5-min value,
    under-reporting intensity ~12× (1.2 mm/5 min = ~14 mm/h shipped as "light rain")."""
    if mm_per_h <= 0.0:
        return "no rain", "☁️"
    if mm_per_h < 2.5:
        return "light rain", "\U0001F326️"     # 🌦️
    if mm_per_h < 7.6:
        return "moderate rain", "\U0001F327️"  # 🌧️
    return "heavy rain", "\U0001F327️"         # 🌧️


def pm_level(v):
    if v <= 9:
        return "Good", "\U0001F7E2"      # 🟢
    if v <= 19:
        return "Moderate", "\U0001F7E1"  # 🟡
    if v <= 49:
        return "Unhealthy for Sensitive", "\U0001F7E0"  # 🟠
    if v <= 99:
        return "Unhealthy", "\U0001F534"              # 🔴
    return "Very Unhealthy", "\U0001F7E3"             # 🟣


def _parse_ts(iso):
    """ISO timestamp → aware datetime in SGT (a naive value is taken as SGT). None if unusable."""
    try:
        dt = datetime.fromisoformat(str(iso).replace("Z", "+00:00"))
    except Exception:
        return None
    return dt.replace(tzinfo=SGT) if dt.tzinfo is None else dt.astimezone(SGT)


def period_forecast(periods, start_hour, region, now):
    """Forecast text for `region` in the 24-hr bulletin block that starts at
    start_hour (12 = PM, 18 = Night) and hasn't ended. The blocks SLIDE with the
    clock (period[0] is whatever 6-hour block is current), so pick by each block's
    own timePeriod, never by index. None if there is no such block."""
    best = None
    for p in periods:
        tp = p.get("timePeriod") if isinstance(p, dict) else None
        if not isinstance(tp, dict):
            continue
        start, end = _parse_ts(tp.get("start")), _parse_ts(tp.get("end"))
        if start is None or start.hour != start_hour or (end is not None and end <= now):
            continue
        if start_hour == 12 and start.date() != now.date():
            continue   # "PM" means this afternoon, not tomorrow's (a late/evening run)
        try:
            txt = _fc_text(p["regions"][region])
        except Exception:
            continue
        if txt and (best is None or start < best[0]):
            best = (start, txt)
    return best[1] if best else None


def fetch_forecast(dest_region):
    """24-hr forecast: island-wide outlook + temperature, the destination region's
    afternoon block (PM) and home's overnight block (Night)."""
    try:
        d = curl_json("https://api-open.data.gov.sg/v2/real-time/api/twenty-four-hr-forecast",
                      want=lambda x: ((x or {}).get("data") or {}).get("records"))
        rec = d["data"]["records"][0]
        g = rec["general"]
        t = g.get("temperature") or {}
        lo, hi = t.get("low"), t.get("high")
        periods = rec.get("periods") or []
        now = datetime.now(SGT)
        # A new bulletin comes out every few hours; a very old one means the feed has
        # stalled (seen 2026-12-27), and its outlook/temperature are not today's.
        issued = _parse_ts(rec.get("updatedTimestamp"))
        old = issued is not None and now - issued > timedelta(hours=12)
        return {"outlook": "" if old else _fc_text(g.get("forecast")),   # dict-or-string safe
                "temp": None if old or lo is None or hi is None else "%s–%s°C" % (lo, hi),
                "pm": period_forecast(periods, 12, dest_region, now),
                "night": period_forecast(periods, 18, HOME_REGION, now),
                "stale": issued.strftime("%d %b %H:%M") if old else None,
                "err": None}
    except Exception as e:
        return {"outlook": "", "temp": None, "pm": None, "night": None,
                "stale": None, "err": _safe_err(e)}


def fetch_nowcast():
    """2-hr nowcast for home (Pasir Ris) — the "Now" icon. `note` is set only when
    the icon must not be taken at face value."""
    try:
        d = curl_json("https://api-open.data.gov.sg/v2/real-time/api/two-hr-forecast",
                      want=lambda x: ((x or {}).get("data") or {}).get("items"))
        item = d["data"]["items"][0]
        vp = item.get("valid_period", {})
        fcs = item.get("forecasts", [])
        # Use `is None` (area absent) vs "" (area present but blank) so a blank
        # Pasir Ris shows ❔ rather than a neighbour's forecast.
        def _match_fc(pred):
            return next((_fc_text(f.get("forecast")) for f in fcs if pred(f)), None)
        area_fc = _match_fc(lambda f: f.get("area") == "Pasir Ris")
        if area_fc is None:
            area_fc = _match_fc(lambda f: str(f.get("area", "")).startswith("Pasir Ris"))
        notes = []
        if area_fc is None and fcs:
            # Pasir Ris absent from the bulletin — fall back to the first area but
            # SAY which one, so a neighbour's nowcast is never mistaken for home.
            area_fc = _fc_text(fcs[0].get("forecast"))
            notes.append("nearest area %s" % (fcs[0].get("area") or "?"))
        vend = _parse_ts(vp.get("end"))
        if vend is not None and vend < datetime.now(SGT):
            # An expired bulletin (one archived 07:25 run had 0100–0300) must not
            # pass as current: with only an icon to show, show none.
            area_fc = None
            notes = ["latest forecast expired %s" % vend.strftime("%d %b %H:%M")]
        return {"text": area_fc or None, "note": ", ".join(notes) or None, "err": None}
    except Exception as e:
        return {"text": None, "note": None, "err": _safe_err(e)}


def fetch_rain_flood(station):
    """Rain at the destination's gauge + island-wide flood alerts. mm None = no
    live reading; window None = the usual 5-minute total, else the API's own
    readingType. flood: clear | active | recent | unknown. notes: why a stalled
    feed was set aside."""
    mm, window, notes = None, None, []
    try:
        d = curl_json("https://api-open.data.gov.sg/v2/real-time/api/rainfall",
                      want=lambda x: len(((x or {}).get("data") or {}).get("stations", [])) >= 60)
        stations = d["data"]["stations"]
        # intensity words only for a KNOWN 5-minute total ("15 Minute" must not match;
        # a missing readingType gets the raw value, no invented rate)
        five_min = bool(re.search(r"(?<!\d)5\s*-?\s*minute", str(d["data"].get("readingType") or ""), re.I))
        at = _parse_ts(d["data"]["readings"][0].get("timestamp"))
        if at is not None and datetime.now(SGT) - at > RAIN_MAX_AGE:
            notes.append("Rain: gauge last reported %s" % at.strftime("%d %b %H:%M"))
        if len(stations) >= 60 and at is not None and datetime.now(SGT) - at <= RAIN_MAX_AGE:
            readings = d["data"]["readings"][0]["data"]
            val = next((r["value"] for r in readings if r["stationId"] == station), None)
            if (isinstance(val, (int, float)) and not isinstance(val, bool)
                    and math.isfinite(val) and val >= 0):    # NaN/negative → no reading
                mm = val
                window = None if five_min else str(d["data"].get("readingType") or "rainfall")
    except Exception:
        mm, window = None, None
    flood = "clear"
    try:
        # `records` is a ~48-min history of 2-minute SNAPSHOTS (newest first). Only
        # the newest snapshot says what is in effect NOW, and its `readings` are the
        # active alerts — counting snapshots reported a cleared alert as current and
        # multiplied one alert ×25. want= makes a 429 (data:null) / empty body retry
        # and, if it persists, report "unknown" instead of a false all-clear.
        # The normal payload always carries ~25 snapshots: an EMPTY list is treated as
        # a bad response (retried, then "unknown"), not as "no alerts".
        fd = curl_json("https://api-open.data.gov.sg/v2/real-time/api/weather/flood-alerts",
                       want=lambda x: bool(((x or {}).get("data") or {}).get("records"))
                       and isinstance(x["data"]["records"], list))
        records = ((fd or {}).get("data") or {}).get("records")
        snaps = [r for r in records if isinstance(r, dict)] if isinstance(records, list) else []
        stamped = [(_parse_ts(r.get("datetime")), r) for r in snaps]
        # newest by timestamp; if any stamp is unusable fall back to the API's documented
        # newest-first order rather than guessing
        newest = (max(stamped, key=lambda t: t[0])[1] if stamped and all(t[0] for t in stamped)
                  else (snaps[0] if snaps else None))

        def _rd(r):
            it = r.get("item") if isinstance(r, dict) else None
            return it.get("readings") if isinstance(it, dict) else None
        # the NEWEST snapshot must be well-formed; a malformed OLDER one is just skipped
        # (it must not hide a live alert in the newest)
        if newest is None or not isinstance(_rd(newest), list):
            flood = "unknown"
        elif _rd(newest):
            flood = "active"
        elif any(_rd(r) for r in snaps if r is not newest and isinstance(_rd(r), list)):
            # Only older snapshots carry readings. Whether a snapshot lists every
            # alert still active (state) or only newly-issued ones (event) is not
            # verified against a real alert, so don't claim either way.
            flood = "recent"
        # A stalled feed says nothing about now. With no usable stamp, still report
        # an active alert but never an all-clear.
        at = _parse_ts(newest.get("datetime")) if newest is not None else None
        if at is not None and datetime.now(SGT) - at > FLOOD_MAX_AGE:
            flood = "unknown"
            notes.append("Floods: last update %s" % at.strftime("%d %b %H:%M"))
        elif at is None and flood != "active":
            flood = "unknown"
    except Exception:
        flood = "unknown"
    return {"mm": mm, "window": window, "flood": flood, "notes": notes}


def fetch_pm25():
    """Home-region (East) 1-hour PM2.5."""
    try:
        d = curl_json("https://api-open.data.gov.sg/v2/real-time/api/pm25",
                      want=lambda x: ((x or {}).get("data") or {}).get("items"))
        items = ((d or {}).get("data") or {}).get("items") or []
        if not items:
            raise ValueError("empty pm25 payload")
        at = _parse_ts(items[0].get("timestamp"))
        if at is None or datetime.now(SGT) - at > PM_MAX_AGE:
            raise ValueError("last reading %s" % (at.strftime("%d %b %H:%M") if at else "has no time"))
        v = items[0]["readings"]["pm25_one_hourly"].get(HOME_REGION)
        if (not isinstance(v, (int, float)) or isinstance(v, bool)
                or not math.isfinite(v) or v < 0):
            raise ValueError("no East reading")
        return {"value": v, "err": None}
    except Exception as e:
        return {"value": None, "err": _safe_err(e)}


def render(label, place, route, forecast, nowcast, rain, pm):
    """Compose the message. Whatever needs attention (route warning, rain, flood)
    sits directly under the drive time, rain above flood; bad air is bolded. A
    source that failed says so — it is never folded into an all-clear."""
    lines, notes = [], []
    if route["err"]:
        lines.append("## ⚠️ %s drive time unavailable" % label)
        notes.append("Route: %s" % route["err"])
    elif route["delta"] is None:
        lines.append("## 🔵 %d min to %s (no traffic data)" % (route["minutes"], label))
    else:
        lines.append("## %s %d min to %s (%+dmin)" % (
            route["emoji"], route["minutes"], label, route["delta"]))
    lines += ["⚠️ " + w for w in route["warnings"]]

    mm, flood = rain["mm"], rain["flood"]
    raining = mm is not None and mm > 0
    no_floods = " · no floods" if flood == "clear" else ""
    if raining:
        if rain["window"] is None:
            word, em = rain_emoji_label(mm * 12.0)    # 5-minute total → mm/h
            lines.append("%s **%s at %s · %.1fmm/5min**%s" % (
                em, word.capitalize(), place, mm, no_floods))
        else:
            lines.append("🌧️ **Rain at %s · %.1fmm** (%s)%s" % (
                place, mm, rain["window"], no_floods))
    if flood == "active":
        lines.append("⚠️ **Flood alert in effect**")
    elif flood == "recent":
        lines.append("⚠️ **Flood alert in the last 45 min** (may have cleared)")

    if pm["value"] is None:
        lines.append("⚠️ PM2.5 unavailable")
        notes.append("PM2.5: %s" % pm["err"])
    else:
        level, dot = pm_level(pm["value"])
        air = "PM2.5: %s (%s)" % (level, pm["value"])
        lines.append("%s %s" % (dot, "**%s**" % air if pm["value"] > 19 else air))

    sky = "🏠 Now %s › 🏢 PM %s › 🏠 Night %s" % (
        wx_icon(nowcast["text"]), wx_icon(forecast["pm"]), wx_icon(forecast["night"]))
    if forecast["temp"]:
        sky += " · " + forecast["temp"]
    lines.append(sky)

    if not raining:
        if is_wet(forecast["outlook"]):
            lines.append("%s %s possible today" % (
                wx_emoji(forecast["outlook"]), forecast["outlook"].capitalize()))
        if mm is None:
            lines.append("⚠️ No rain reading at %s%s" % (place, no_floods))
        else:
            lines.append("✅ %s rain %.1fmm%s" % (place, mm, no_floods))
    if flood == "unknown":
        lines.append("⚠️ Flood status unavailable")
    notes += rain["notes"]

    if forecast["err"]:
        notes.append("Forecast: %s" % forecast["err"])
    elif forecast["stale"]:
        notes.append("Forecast: NEA last updated %s" % forecast["stale"])
    elif not forecast["outlook"] or not forecast["temp"]:
        notes.append("Forecast: outlook or temperature missing")
    if nowcast["err"] or nowcast["note"]:
        notes.append("Now: %s" % (nowcast["err"] or nowcast["note"]))
    return "\n".join(lines + ["-# " + n for n in notes])


def traffic_color(normal_secs, traffic_secs):
    if not traffic_secs or normal_secs == 0:
        return "0x1565C0", "\U0001F535"  # blue / 🔵
    ratio = traffic_secs / normal_secs
    # Thresholds per SKILL.md (2026-05-28): green <1.10 / amber 1.10–1.35 / red ≥1.35
    if ratio < 1.10:
        return "0x00C853", "\U0001F7E2"  # green / 🟢
    if ratio < 1.35:
        return "0xFFAB00", "\U0001F7E1"  # amber / 🟡
    return "0xD50000", "\U0001F534"      # red / 🔴


def route_has_detour(legs):
    """True if the route leaves the expressway and weaves back — the tell-tale of a
    via: waypoint that snapped to a service road/ramp (e.g. the old ECP `via:` that
    forced ECP exit 13 → Marina East Dr → U-turn → back to MCE). A clean, all-
    expressway route contains no U-turn and never drives those local roads. Scans
    each step's instruction text; used to reject a forced route and fall back to the
    natural no-waypoint route so the delivered map is never the ugly loop."""
    tag = re.compile(r"<[^>]+>")
    for l in (legs or []):
        for s in l.get("steps", []):
            instr = re.sub(r"\s+", " ", tag.sub(" ", s.get("html_instructions", ""))).strip().lower()
            if "u-turn" in instr or "make a u turn" in instr:
                return True
            # Local roads the ECP↔MCE service-road detour weaves through; a route
            # that stays on the expressway never traverses these.
            if any(rd in instr for rd in ("marina east dr", "marina e dr",
                                          "east coast park service")):
                return True
    return False


def route_summary(address, slug):
    try:
        is_innovis = address == INNOVIS
        # Innovis: keep the ECP → MCE corridor (the user's preferred drive). Google
        # won't choose it unaided (KPE/PIE comes out a few km shorter), so we pin via
        # points to the ECP and MCE *mainline*. A single via near the ECP↔MCE
        # interchange snaps to the parallel East Coast Park Service Rd, making Google
        # exit + U-turn to reach it (the old `via:1.292,103.885` U-turn bug). TWO
        # points that bracket the interchange — one on ECP westbound east of it, one
        # on MCE west of it — hold the route on the expressway.
        #
        # Coordinates VERIFIED on the Pi 2026-07-01 (verify_ecp_route.py, derived from
        # the legacy route's own ECP/MCE step geometry — so they sit on the mainline,
        # not the service road): this pair holds the route on ECP until exit 14B for
        # MCE — 34.89 km, no detour (vs 36.59 km + U-turn for the old single via). If a
        # future Google reroute ever makes the forced route weave (route_has_detour) or
        # come back short, the block below auto-falls back to the clean no-waypoint
        # route, so the delivered map is NEVER the U-turn loop.
        INNOVIS_VIA = "via:1.30860,103.93347|via:1.27616,103.86845"

        def fetch_route(waypoint):
            url = ("https://maps.googleapis.com/maps/api/directions/json"
                   "?origin=%s&destination=%s%s&mode=driving"
                   "&departure_time=now&traffic_model=best_guess&key=%s" % (
                       urllib.parse.quote(ORIGIN, safe=""),
                       urllib.parse.quote(address, safe=""),
                       ("&waypoints=%s" % waypoint) if waypoint else "", API_KEY))
            # want= retries a transient non-OK status (OVER_QUERY_LIMIT/UNKNOWN_ERROR);
            # a persistent one raises with Google's own status instead of an opaque
            # "list index out of range".
            # retry only a transient status / no response; a definitive one (OK,
            # REQUEST_DENIED, ZERO_RESULTS, …) is final — retrying it just bills 4×
            data = curl_json(url, want=lambda x: (x or {}).get("status") not in (
                None, "OVER_QUERY_LIMIT", "UNKNOWN_ERROR"))
            if (data or {}).get("status") != "OK":
                raise ValueError("Directions %s" % ((data or {}).get("status") or "no response"))
            if not data.get("routes"):
                raise ValueError("Directions returned no routes")
            route = data["routes"][0]
            legs = route["legs"]
            dist_km = sum(l["distance"]["value"] for l in legs) / 1000
            normal_secs = sum(l["duration"]["value"] for l in legs)
            tvals = [l.get("duration_in_traffic", {}).get("value") for l in legs]
            traffic_secs = sum(tvals) if all(v is not None for v in tvals) else None
            polyline = route["overview_polyline"]["points"]
            return dist_km, normal_secs, traffic_secs, polyline, legs

        # Floor 25 km catches a truncated/wrong Innovis route (ECP corridor ~33 km,
        # no-waypoint fallback ~30 km); AMK 8 km.
        min_dist = 25 if is_innovis else 8
        warnings = []

        if is_innovis:
            # Prefer the ECP→MCE corridor, but never ship a weaving route silently.
            # (1) try the forced ECP route; (2) if it detours / is short / errors,
            # fall back to the natural no-waypoint route; (3) if the fallback is also
            # unavailable, ship the best we have but ALWAYS flag it — a U-turn
            # polyline must never be delivered without a caveat.
            forced, why = None, []
            try:
                forced = fetch_route(INNOVIS_VIA)
            except Exception as e:
                forced = None
                why.append(_safe_err(e))
            if forced and not route_has_detour(forced[4]) and forced[0] >= min_dist:
                dist_km, normal_secs, traffic_secs, polyline, legs = forced
            else:
                fb = None
                try:
                    fb = fetch_route(None)
                except Exception as e:
                    fb = None
                    why.append(_safe_err(e))
                if fb is not None:
                    dist_km, normal_secs, traffic_secs, polyline, legs = fb
                    warnings.append("ECP route unavailable — showing fastest route")
                elif forced is not None:
                    dist_km, normal_secs, traffic_secs, polyline, legs = forced
                    warnings.append("Route may be inaccurate — verify manually")
                else:
                    raise ValueError("no route available%s" % (   # both fetches failed
                        (" — " + "; ".join(dict.fromkeys(why))) if why else ""))
        else:
            dist_km, normal_secs, traffic_secs, polyline, legs = fetch_route(None)

        # Final safety: flag the SHIPPED route if it's implausibly short, or (Innovis
        # only — AMK's natural route may legitimately contain a U-turn) if it still
        # weaves. Append regardless of any ECP-fallback note already set, so a
        # weaving/short *fallback* is never delivered as though it were fine.
        flag_bad = dist_km < min_dist or (is_innovis and route_has_detour(legs))
        if flag_bad and not any("inaccurate" in w for w in warnings):
            warnings.append("Route may be inaccurate — verify manually")

        color, t_emoji = traffic_color(normal_secs, traffic_secs)

        # Static map → /tmp/route_<slug>.png
        map_url = ("https://maps.googleapis.com/maps/api/staticmap"
                   "?size=640x450&scale=2&format=png32"
                   "&markers=color:green%%7Clabel:H%%7C%s"
                   "&markers=color:red%%7Clabel:W%%7C%s"
                   "&path=color:%s%%7Cweight:7%%7Cenc:%s&key=%s" % (
                       urllib.parse.quote(ORIGIN, safe=""),
                       urllib.parse.quote(address, safe=""),
                       color, urllib.parse.quote(polyline, safe=""), API_KEY))
        png = "/tmp/route_%s.png" % slug
        # -f makes curl fail (non-zero) on HTTP >=400 instead of saving the error
        # body. But Static Maps also returns an 88-byte text error with exit 0 on
        # some failures, and the cron media filter does NOT magic-byte-check — so
        # validate the PNG signature here, else a broken "image" ships to Discord.
        map_ok = False
        try:
            # own guard: a map failure (incl. a TimeoutExpired whose repr holds the
            # key-bearing URL) must cost only the image, never the computed route
            mr = subprocess.run(["curl", "-f", "-s", "--max-time", "20", "-o", png, map_url],
                                timeout=60)
            map_ok = mr.returncode == 0   # curl 28 mid-download leaves a truncated file
        except Exception as e:
            print("morning_commute: static map fetch failed: %s" % _safe_err(e), file=sys.stderr)

        minutes = round((traffic_secs or normal_secs) / 60)
        summary = {"minutes": minutes,
                   "delta": minutes - round(normal_secs / 60) if traffic_secs else None,
                   "emoji": t_emoji, "warnings": warnings, "err": None}
        has_png = False
        if map_ok and os.path.exists(png) and os.path.getsize(png) > 0:
            try:
                with open(png, "rb") as fh:
                    data_png = fh.read()
                # signature AND the IEND trailer — a truncated download has the first, not the second
                has_png = (data_png[:8] == b"\x89PNG\r\n\x1a\n"
                           and data_png.rstrip(b"\x00")[-8:] == b"IEND\xaeB`\x82")
            except OSError:
                has_png = False
        return summary, (png if has_png else None)
    except Exception as e:
        return {"minutes": None, "delta": None, "emoji": "", "warnings": [],
                "err": _safe_err(e)}, None


def discord_post(channel, text, png=None):
    """Post the report as one message (text + map attached); split only if the text
    exceeds Discord's 2000-char limit, map on the last part. Returns (ok, note)."""
    token = _env_val("DISCORD_BOT_TOKEN")
    if not token:
        return False, "no DISCORD_BOT_TOKEN"
    chunks, cur = [], ""
    for line in text.split("\n"):
        if cur and len(cur) + len(line) + 1 > 1900:
            chunks.append(cur)
            cur = ""
        cur += line + "\n"
    chunks.append(cur)
    for i, chunk in enumerate(chunks):
        payload = json.dumps({"content": chunk.strip(), "allowed_mentions": {"parse": []}}).encode()
        if png and i == len(chunks) - 1:
            b = uuid.uuid4().hex.encode()
            with open(png, "rb") as f:
                img = f.read()
            body = (b"--" + b + b'\r\nContent-Disposition: form-data; name="payload_json"\r\n'
                    b"Content-Type: application/json\r\n\r\n" + payload + b"\r\n--" + b +
                    b'\r\nContent-Disposition: form-data; name="files[0]"; filename="route_map.png"\r\n'
                    b"Content-Type: image/png\r\n\r\n" + img + b"\r\n--" + b + b"--\r\n")
            ctype = "multipart/form-data; boundary=" + b.decode()
        else:
            body, ctype = payload, "application/json"
        for attempt in range(2):
            req = urllib.request.Request(
                "https://discord.com/api/v10/channels/%s/messages" % channel, data=body,
                headers={"Authorization": "Bot " + token, "Content-Type": ctype,
                         "User-Agent": "DiscordBot (hermes-morning-commute, 1.0)"})
            try:
                urllib.request.urlopen(req, timeout=30).read()
                break
            except urllib.error.HTTPError as e:
                if e.code == 429 and attempt == 0:   # rate-limited: one bounded retry
                    try:
                        wait = float(json.loads(e.read() or b"{}").get("retry_after", 2))
                    except Exception:
                        wait = 2.0
                    time.sleep(min(max(wait, 0.5), 10))
                    continue
                return False, "part %d/%d: HTTP %s" % (i + 1, len(chunks), e.code)
            except Exception as e:
                return False, "part %d/%d: %s" % (i + 1, len(chunks), e.__class__.__name__)
        time.sleep(0.5)
    return True, "Sent %d/%d to %s%s" % (len(chunks), len(chunks), channel, " (+map)" if png else "")


def paused(report, at, now=None):
    """What a scheduled run prints instead of its report on a public holiday,
    leave or a trip (commute_pause.py); None to send. Never blocks a report."""
    try:
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        import commute_pause
        return commute_pause.check(report, at, now)
    except Exception as e:
        print("pause check failed (%s); sending the report" % _safe_err(e), file=sys.stderr)
        return None


def main():
    args = sys.argv[1:]
    post_to = None
    if "--post-to" in args:
        i = args.index("--post-to")
        post_to = args[i + 1] if i + 1 < len(args) else None
        del args[i:i + 2]
        if not post_to:
            sys.exit("usage: morning_commute.py [innovis|amk] [--post-to CHANNEL_ID]")
    override = (args[0] if args else os.environ.get("DEST", "")).strip().lower()
    slug = override if override in DEST_PROFILES else SCHEDULE.get(datetime.now().weekday())
    if slug not in DEST_PROFILES:
        # Not a commute day and no override — stay silent (no delivery).
        return
    p = DEST_PROFILES[slug]
    if post_to is None and not override:
        quiet = paused("morning", datetime.now(SGT).replace(hour=7, minute=25))
        if quiet:
            print(quiet)
            return

    # Cleanup stale artifacts.
    subprocess.run("rm -f /tmp/route_*.json /tmp/route_innovis.png "
                   "/tmp/route_amk.png /tmp/route_map.png /tmp/rainfall.json",
                   shell=True, timeout=10)

    # All sources are independent network fetches, and curl_json retries flaky
    # endpoints with 1.5s sleeps — run them concurrently so total wall-clock is the
    # slowest one, not the sum. Each has its own try/except, so threading is safe.
    with ThreadPoolExecutor(max_workers=5) as ex:
        f_fc = ex.submit(fetch_forecast, p["region"])
        f_now = ex.submit(fetch_nowcast)
        f_rain = ex.submit(fetch_rain_flood, p["station"])
        f_pm = ex.submit(fetch_pm25)
        f_route = ex.submit(route_summary, p["address"], slug)
        route, png = f_route.result()
        text = render(p["label"], p["rain_place"], route, f_fc.result(),
                      f_now.result(), f_rain.result(), f_pm.result())
    # Cron mode (no destination override) and --post-to self-post; an override
    # alone stays print-only so off-schedule test runs never reach #alerts.
    if post_to is None and not override:
        post_to = ALERTS_CHANNEL
    if post_to:
        ok, note = discord_post(post_to, text, png)
        if ok:
            # [SILENT] on the first line = the scheduler delivers nothing; the
            # rest of stdout is kept in the cron output archive.
            print("[SILENT]\n%s\n\n%s" % (note, text))
            return
        print("morning_commute: self-post failed (%s); scheduler delivers instead" % note,
              file=sys.stderr)
    # Print-only, or the fallback after a failed self-post: the scheduler posts the
    # text, then attaches the MEDIA file as a separate message.
    print(text + ("\nMEDIA:%s" % png if png else ""))


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        # Last-resort guard: an uncaught exception would exit non-zero and the
        # cron would deliver the traceback as a "script failed" alert. Emit a
        # minimal valid report instead (exit 0). Same in evening_weather.py.
        print("## ⚠️ Commute report unavailable right now")
        print("morning_commute fatal: %s" % e, file=sys.stderr)
