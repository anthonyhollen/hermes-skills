#!/usr/bin/env python3
"""Monday chore nudge (no_agent cron): a thread in #general listing the chores
due by Sunday. Skipped while you're away on a trip.

Prints [SILENT] when there is nothing for the scheduler to post; a failure is
printed so it reaches the job's delivery channel.
"""
import os, subprocess, sys
from datetime import datetime
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

GENERAL_CHANNEL = "1499951470521483408"  # #general
HERMES_HOME = Path(os.environ.get("HERMES_HOME") or Path.home() / ".hermes")
TRACKER = HERMES_HOME / "skills" / "productivity" / "task-tracker" / "scripts" / "task-tracker.py"


def away(now):
    """The trip in progress, if any. Holidays and leave at home don't count."""
    try:
        import commute_pause
        reason = commute_pause.find(now)
        return reason if reason and reason.kind == "trip" else None
    except Exception as e:
        print("away check failed (%s); nudging anyway" % e.__class__.__name__, file=sys.stderr)
        return None


def main(now=None):
    trip = away(now or datetime.now().astimezone())
    if trip:
        print("[SILENT]\nchore nudge skipped: %s" % trip.label)
        return
    # The table renderer needs the system Python's packages, not the scheduler's.
    env = {k: v for k, v in os.environ.items() if k not in ("PYTHONPATH", "PYTHONHOME")}
    r = subprocess.run(["/usr/bin/python3", str(TRACKER), "--nudge", GENERAL_CHANNEL],
                       env=env, capture_output=True, text=True, timeout=300)
    if r.returncode != 0:
        lines = r.stderr.strip().splitlines()
        print("⚠️ Monday chore nudge failed: %s" % (lines[-1][:300] if lines else "exit %d" % r.returncode))
        return
    print("[SILENT]\n" + r.stderr.strip())


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        print("⚠️ Monday chore nudge failed: %s" % e.__class__.__name__)
        print("task_nudge fatal: %s" % e, file=sys.stderr)
