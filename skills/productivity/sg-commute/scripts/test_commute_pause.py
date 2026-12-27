#!/usr/bin/env python3
"""Tests for scripts/commute_pause.py and its use in the two commute reports.
Offline: calendars and weather are faked. Usage: python3 test_commute_pause.py"""
import contextlib, io, shutil, sys, tempfile
from datetime import date, datetime, timedelta
from pathlib import Path

sys.dont_write_bytecode = True
SCRIPTS = Path(__file__).resolve().parents[4] / "scripts"
sys.path.insert(0, str(SCRIPTS))
import commute_pause as cp
import evening_weather as ew
import morning_commute as mc

fails = []
tmp = Path(tempfile.mkdtemp(prefix="pause-test-"))


def check(name, cond, detail=""):
    print(("PASS " if cond else "FAIL ") + name + ("" if cond else "\n     %s" % (detail,)))
    if not cond:
        fails.append(name)


def ev(summary, start, end, location="", description="", id=None):
    return dict(summary=summary, start=start, end=end, location=location, description=description,
                id=id or summary + start)


def at(y, m, d, h=7, mi=25):
    return datetime(y, m, d, h, mi, tzinfo=cp.SGT)


OUT = ev("Flight to Barcelona (SQ 388)", "2026-11-13T23:30:00+08:00", "2026-11-14T13:40:00+08:00", "Singapore SIN")
BACK = ev("Flight to Singapore (SQ 387)", "2026-11-28T17:00:00+08:00", "2026-11-29T08:25:00+08:00", "Madrid MAD")
HOLIDAYS = [ev("New Year\u2019s Day", "2027-01-01", "2027-01-02", description="Public holiday"),
            ev("New Year\u2019s Eve", "2026-12-31", "2027-01-01", description="Observance\nTo hide observances..."),
            ev("Christmas Day", "2026-12-25", "2026-12-26", description="Public holiday")]


def fetch_with(mine=(), holidays=HOLIDAYS):
    return lambda cal, start, end: list(holidays if cal == cp.HOLIDAY_CAL else mine)


def kind(moment, mine=(), **kw):
    r = cp.find(moment, fetch_with(mine, **kw))
    return r and r.kind


# --- trips from flights
for day in (24, 25, 26):
    check("Italy: away on %d Nov" % day, kind(at(2026, 11, day), [OUT, BACK]) == "trip")
check("departure day, before the flight: not away", kind(at(2026, 11, 13), [OUT, BACK]) is None)
check("in the air home: still away", kind(at(2026, 11, 29), [OUT, BACK]) == "trip")
check("day after landing: home", kind(at(2026, 11, 30), [OUT, BACK]) is None)
check("no flight back in the calendar: not away", kind(at(2026, 11, 24), [OUT]) is None)
check("a return 2 months later is not this trip's", kind(at(2026, 12, 8), [
    OUT, ev("Flight to Singapore (X 1)", "2027-01-20T10:00:00+08:00", "2027-01-20T18:00:00+08:00", "Tokyo NRT")]) is None)
lost = ev("Flight to Tokyo (X 2)", "2026-11-01T10:00:00+08:00", "2026-11-01T18:00:00+08:00", "Singapore SIN")
check("outbound without its own return doesn't borrow the next trip's", kind(at(2026, 11, 7), [lost, OUT, BACK]) is None)
hop = ev("Flight to Rome (X 3)", "2026-11-20T10:00:00+08:00", "2026-11-20T12:00:00+08:00", "Barcelona BCN")
check("a flight between two places abroad changes nothing", kind(at(2026, 11, 24), [OUT, hop, BACK]) == "trip")
check("reason names the city and return date", cp.find(at(2026, 11, 24), fetch_with([OUT, BACK])).label
      == "flight to Barcelona, back 29 Nov")

# --- leave / away entries
for title, want in (("Annual leave", "leave"), ("Leave", "leave"), ("WFH", "leave"), ("Away", "trip"),
                    ("Leave (half day)", "leave"), ("Away - Tokyo", "trip"), ("Vacation", "trip"),
                    ("Leave car at workshop", None), ("Leave parcel with guard", None), ("Trip planning deadline", None),
                    ("Trip.com: free cancellation ends", None), ("Vacation care sign-up", None),
                    ("Annual leave balance expires", None), ("WFH policy review", None), ("Business trip claims due", None),
                    ("Work trip", "trip"), ("Annual leave: Bali", "leave"),
                    ("Business trip - US", "trip"), ("Skool is CLOSED: Vesak Day", None),
                    ("Penny on leave", None), ("Leaving party", None), ("Al's birthday", None)):
    got = kind(at(2027, 1, 6), [ev(title, "2027-01-05", "2027-01-08")])
    check("all-day %r -> %s" % (title, want), got == want, got)
check("leave ends where the event ends", kind(at(2027, 1, 8), [ev("Leave", "2027-01-05", "2027-01-08")]) is None)
check("a short timed 'Leave' is ignored",
      kind(at(2027, 1, 6), [ev("Leave", "2027-01-06T10:00:00+08:00", "2027-01-06T11:00:00+08:00")]) is None)
made = ev("Leave", "2027-01-05T00:00:00+08:00", "2027-01-07T23:59:00+08:00")  # what Hermes can create
check("a long timed 'Leave' counts on every day it spans",
      [kind(at(2027, 1, d), [made]) for d in (4, 5, 7, 8)] == [None, "leave", "leave", None])
check("a trip entry outranks a leave entry", kind(at(2027, 1, 6), [
    ev("Annual leave", "2027-01-05", "2027-01-08"), ev("Business trip", "2027-01-06", "2027-01-07")]) == "trip")
check("just landed: still away", kind(at(2026, 11, 29, 9, 0), [OUT, BACK]) == "trip")
check("two hours after landing: home", kind(at(2026, 11, 29, 11, 0), [OUT, BACK]) is None)
check("flights more than 3 weeks apart aren't one trip", kind(at(2026, 12, 1), [
    OUT, ev("Flight to Singapore (X 4)", "2026-12-08T10:00:00+08:00", "2026-12-08T18:00:00+08:00", "Tokyo NRT")]) is None)
asked = []
cp.find(at(2026, 11, 24), lambda cal, start, end: asked.append((cal, start, end)) or [])
check("searches the primary calendar for both ends of a long trip", asked[0][0] == "primary"
      and asked[0][1] <= at(2026, 11, 3) and asked[0][2] >= at(2026, 12, 15), asked)

real_run = cp.subprocess.run
cp.subprocess.run = lambda *a, **k: type("R", (), {"returncode": 1, "stdout": "[]", "stderr": ""})()
try:
    cp.calendar_events("primary", at(2026, 1, 1), at(2026, 1, 2)); raised = False
except RuntimeError:
    raised = True
cp.subprocess.run = real_run
check("a failed lookup raises rather than reading as 'no events'", raised)

# --- holidays
check("public holiday", kind(at(2027, 1, 1)) == "holiday")
check("observance is a working day", kind(at(2026, 12, 31)) is None)
check("ordinary day", kind(at(2026, 12, 29)) is None)


def broken(cal, start, end):
    raise RuntimeError("token expired")


with contextlib.redirect_stderr(io.StringIO()):
    check("calendar unreadable: nothing paused", cp.find(at(2027, 1, 1), broken) is None)
    check("primary unreadable: holidays still apply", cp.find(at(2027, 1, 1), lambda c, s, e: HOLIDAYS
          if c == cp.HOLIDAY_CAL else broken(c, s, e)).kind == "holiday")

# --- the once-only notice and manual runs
state = tmp / "state.json"
trip = fetch_with([OUT, BACK])


def run(report, month, day, h=None, mi=None, fetch=trip):
    h, mi = (h, mi) if h is not None else ((7, 25) if report == "morning" else (22, 0))
    now = at(2026, month, day, h, mi)
    target = now if report == "morning" else at(2026, month, day) + timedelta(days=1)  # 07:25 next day
    return cp.check(report, target, now, fetch, state)


first = run("morning", 11, 17)  # Tue
check("first skipped run announces the trip", first and first.startswith("\u2708") and "back 29 Nov" in first, first)
check("asked for again that day: sends", run("morning", 11, 17, 7, 30) is None)
check("run by hand outside the window: sends", run("morning", 11, 18, 12, 0) is None)
check("run by hand just before the slot: sends", run("morning", 11, 18, 7, 22) is None)
check("next scheduled run is silent", (run("morning", 11, 18) or "").startswith("[SILENT]\n"))
check("the evening report shares the notice", (run("evening", 11, 18) or "").startswith("[SILENT]\n"))
check("a second evening run sends", run("evening", 11, 18, 22, 5) is None)
check("evening run on a day it isn't scheduled (Thu): sends", run("evening", 11, 19) is None)
check("morning run on a day it isn't scheduled (Mon): sends", run("morning", 11, 23) is None)
check("home again: sends", run("morning", 12, 1) is None)
state.write_text("{not json")
check("corrupt state file: still pauses", (run("morning", 11, 24) or "").startswith("\u2708"))
ro = tmp / "file"; ro.write_text("x")
with contextlib.redirect_stderr(io.StringIO()):
    check("state can't be saved: sends", cp.check("morning", at(2026, 11, 24), at(2026, 11, 24), trip,
                                                  ro / "state.json") is None)

# --- wiring in the reports
cp.STATE_FILE = tmp / "wired.json"
cp.calendar_events = fetch_with()
out = io.StringIO()
mc.fetch_nowcast = lambda: (_ for _ in ()).throw(AssertionError("fetched while paused"))
HOLIDAYS.append(ev("Hari Raya Puasa", "2027-03-10", "2027-03-11", description="Public holiday"))
with contextlib.redirect_stdout(out):
    ew.main(at(2027, 3, 9, 22, 0))  # Tue; Hari Raya Puasa is Wed
check("evening: the night before a holiday prints the notice only",
      out.getvalue().strip() == "\U0001F38C No evening forecast: tomorrow is Hari Raya Puasa (public holiday).",
      out.getvalue())

seen, moments = [], []
real_paused, real_argv, real_schedule = mc.paused, sys.argv, mc.SCHEDULE
mc.paused = lambda report, moment, now=None: seen.append(report) or moments.append(moment) or "quiet today"
mc.SCHEDULE = {d: "innovis" for d in range(7)}
sys.argv = ["morning_commute.py"]
out = io.StringIO()
with contextlib.redirect_stdout(out):
    mc.main()
check("morning: the scheduled run prints the notice and stops", out.getvalue() == "quiet today\n" and seen == ["morning"],
      (out.getvalue(), seen))
check("morning: the pause is judged on today's 07:25", moments[0].date() == datetime.now(mc.SGT).date()
      and (moments[0].hour, moments[0].minute) == (7, 25), moments)


class Reached(Exception):
    pass


def reached(*a, **k):
    raise Reached


real_run_mc = mc.subprocess.run
mc.subprocess.run = reached  # the first thing after the pause check
for argv in (["x", "innovis"], ["x", "--post-to", "1"]):
    seen.clear(); sys.argv = argv
    try:
        mc.main(); got = False
    except Reached:
        got = True
    check("morning: %s is never paused" % argv[1:], got and not seen, seen)
mc.subprocess.run = real_run_mc
mc.paused, sys.argv, mc.SCHEDULE = real_paused, real_argv, real_schedule
real_check = cp.check
cp.check = lambda *a: 1 / 0
with contextlib.redirect_stderr(io.StringIO()):
    check("a crash in the pause check still sends the report", mc.paused("morning", at(2026, 11, 24)) is None)
cp.check = real_check

shutil.rmtree(tmp)
print("\n%s" % ("ALL PASS" if not fails else "%d FAILED: %s" % (len(fails), ", ".join(fails))))
sys.exit(1 if fails else 0)
