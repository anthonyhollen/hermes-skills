#!/usr/bin/env python3
"""Should a scheduled report stay quiet? Public holidays, leave and trips.

Used by morning_commute.py, evening_weather.py and task_nudge.py. Reads two
Google calendars through the google-workspace skill (read-only):
  - "Holidays in Singapore": only events marked "Public holiday";
  - the primary calendar: flights ("Flight to ..." events, as Gmail adds them)
    and leave entries: all-day events, or timed ones of 8 hours or more (Hermes
    can only create timed events), titled as LEAVE_RE below allows.
It fails open: if a calendar can't be read, nothing is paused because of it.
"""
import json, os, re, subprocess, sys
from collections import namedtuple
from datetime import datetime, timedelta, timezone
from pathlib import Path

SGT = timezone(timedelta(hours=8))
HERMES_HOME = Path(os.environ.get("HERMES_HOME") or Path.home() / ".hermes")
GAPI = HERMES_HOME / "skills" / "productivity" / "google-workspace" / "scripts" / "google_api.py"
STATE_FILE = HERMES_HOME / "data" / "commute-pause.json"
HOLIDAY_CAL = "en.singapore#holiday@group.v.calendar.google.com"

LOOKAROUND = timedelta(days=45)       # how far to search for a trip's two flights
# A longer gap is more likely two unrelated flights; past this the reports send.
MAX_TRIP = timedelta(days=21)
LANDING_BUFFER = timedelta(hours=2)   # just landed = not commuting yet
LONG_ENTRY = timedelta(hours=8)
# The title must be one of these names, alone or followed by a separator
# ("Away - Tokyo", "Leave (half day)"), so reminders like "Leave car at
# workshop" or "Annual leave balance expires" don't pause anything.
_ALONE = r"(?=\s*$|\s*[:(]|\s+[-–—]\s)"
LEAVE_RE = re.compile(
    r"^\s*(?:(?P<leave>annual leave|on leave|off in lieu|wfh|work from home|leave)"
    r"|(?P<trip>business trip|work trip|trip|away|vacation))" + _ALONE, re.I)

# The scheduler's slot for each report: weekdays (Mon=0), first and last start
# time (SGT). Any other run was asked for by hand, so it always sends.
WINDOWS = {"morning": ((1, 2, 3), (7, 25), (7, 45)), "evening": ((0, 1, 2), (22, 0), (22, 20))}

# kind: "trip" (not at home), "leave" or "holiday". key: one notice per key.
Pause = namedtuple("Pause", "kind key label")


def calendar_events(calendar, start, end):
    r = subprocess.run(
        [sys.executable, str(GAPI), "calendar", "list", "--calendar", calendar,
         "--start", start.isoformat(), "--end", end.isoformat(), "--max", "250"],
        capture_output=True, text=True, timeout=45)
    if r.returncode != 0:
        raise RuntimeError("calendar lookup exited %d" % r.returncode)
    out = r.stdout.strip()
    if not out or out == "No events found.":
        return []
    events = json.loads(out)
    if not isinstance(events, list):
        raise RuntimeError("calendar lookup returned no event list")
    return events


def _timed(value):
    """Aware datetime for a timed value; None for an all-day date."""
    if not value or len(value) <= 10:
        return None
    when = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return when if when.tzinfo else when.replace(tzinfo=SGT)


def _all_day_covers(event, day):
    start, end = str(event.get("start", "")), str(event.get("end", ""))
    return len(start) == 10 and start <= day.isoformat() < end  # end is exclusive


def flight_trip(events, at):
    """A trip that spans `at`: a flight out of Singapore before it and the flight
    back landing after it. Without a flight back nothing is paused."""
    out, home = [], []
    for e in events:
        title = str(e.get("summary", ""))
        if not title.startswith("Flight to "):
            continue
        dep, arr = _timed(e.get("start")), _timed(e.get("end"))
        if dep is None or arr is None:
            continue
        if title.startswith("Flight to Singapore"):
            home.append((dep, arr))
        elif re.search(r"\bSIN\b|Singapore", str(e.get("location", ""))):
            out.append((dep, arr, title))
    for dep, _, title in sorted(out):
        back = min((h for h in home if h[0] > dep), default=None)
        if back is None or back[1] - dep > MAX_TRIP:
            continue
        if any(dep < other[0] < back[0] for other in out):
            continue  # this departure's own return isn't in the calendar
        if dep < at < back[1] + LANDING_BUFFER:
            city = re.sub(r"\s*\(.*\)$", "", title[len("Flight to "):])
            return Pause("trip", "trip:" + dep.isoformat(),
                         "flight to %s, back %s" % (city, back[1].astimezone(SGT).strftime("%-d %b")))
    return None


def _long_entry_covers(event, day):
    """An all-day event, or a timed one of LONG_ENTRY or more, that includes `day`."""
    start, end = _timed(event.get("start")), _timed(event.get("end"))
    if start is None or end is None:
        return _all_day_covers(event, day)
    if end - start < LONG_ENTRY:
        return False
    return start.astimezone(SGT).date() <= day <= (end - timedelta(seconds=1)).astimezone(SGT).date()


def leave_entry(events, day):
    """The leave or away entry covering `day`; a trip outranks leave."""
    found = None
    for e in events:
        title = str(e.get("summary", "")).strip()
        match = LEAVE_RE.match(title)
        if not match or not _long_entry_covers(e, day):
            continue
        kind = "trip" if match.group("trip") else "leave"
        if found is None or kind == "trip":
            key = "%s:%s" % (kind, e.get("id") or (e.get("start"), title))
            found = Pause(kind, key, '"%s" is on your calendar' % title[:60])
        if kind == "trip":
            break
    return found


def public_holiday(events, day):
    for e in events:
        if str(e.get("description", "")).startswith("Public holiday") and _all_day_covers(e, day):
            return Pause("holiday", "holiday:" + day.isoformat(), str(e.get("summary", "public holiday")))
    return None


def find(at, fetch=None):
    """The reason to stay quiet at moment `at`, or None. A trip outranks leave,
    which outranks a public holiday."""
    fetch = fetch or calendar_events
    day = at.astimezone(SGT).date()
    midnight = datetime(day.year, day.month, day.day, tzinfo=SGT)
    try:
        mine = fetch("primary", midnight - LOOKAROUND, midnight + LOOKAROUND)
        found = flight_trip(mine, at) or leave_entry(mine, day)
        if found:
            return found
    except Exception as e:
        print("commute_pause: primary calendar unreadable (%s)" % e.__class__.__name__, file=sys.stderr)
    try:
        return public_holiday(fetch(HOLIDAY_CAL, midnight, midnight + timedelta(days=1)), day)
    except Exception as e:
        print("commute_pause: holiday calendar unreadable (%s)" % e.__class__.__name__, file=sys.stderr)
    return None


def _notice(report, reason):
    anyway = ' Say "morning commute" on an office day if you want it anyway.'
    if reason.kind == "holiday":
        if report == "morning":
            return "🎌 No commute report today: %s (public holiday).%s" % (reason.label, anyway)
        return "🎌 No evening forecast: tomorrow is %s (public holiday)." % reason.label
    icon = "✈️" if reason.kind == "trip" else "🌴"
    return "%s Commute reports are paused: %s.%s" % (icon, reason.label, anyway)


def check(report, at, now=None, fetch=None, state_file=None):
    """For the report `report` ("morning" / "evening") about the commute at `at`:
    None means send it; otherwise the job prints the returned text instead.
    Each pause is announced once, then the runs are silent. A second run on the
    same day means it was asked for, so it sends."""
    now = now or datetime.now(SGT)
    state_file = Path(state_file or STATE_FILE)
    days, first, last = WINDOWS[report]
    if now.weekday() not in days or not first <= (now.hour, now.minute) <= last:
        return None
    try:
        state = json.loads(state_file.read_text(encoding="utf-8"))
        skipped, announced = dict(state["skipped"]), list(state["announced"])
    except (OSError, ValueError, KeyError, TypeError):
        skipped, announced = {}, []
    today = now.date().isoformat()
    if skipped.get(report) == today:
        return None
    reason = find(at, fetch)
    if reason is None:
        return None
    new = reason.key not in announced
    skipped[report] = today
    if new:
        announced = (announced + [reason.key])[-50:]
    try:
        state_file.parent.mkdir(parents=True, exist_ok=True)
        tmp = state_file.with_name(state_file.name + ".tmp")
        tmp.write_text(json.dumps({"skipped": skipped, "announced": announced}), encoding="utf-8")
        os.replace(tmp, state_file)
    except OSError as e:
        # Without the record, asking again would be refused too: send instead.
        print("commute_pause: could not save state (%s); sending" % e.__class__.__name__, file=sys.stderr)
        return None
    if new:
        return _notice(report, reason)
    return "[SILENT]\npaused: %s" % reason.label
