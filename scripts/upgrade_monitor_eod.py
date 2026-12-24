#!/usr/bin/env python3
"""Cron entry point: post-upgrade watch, 23:30 daily summary.

Paused between upgrades; the hermes-upgrade-monitor sentinel (user crontab) resumes it after a
Hermes version change and it pauses itself when the watch completes. Engine and docs:
~/.hermes/skills/software-development/hermes-upgrade-monitor/
"""
import os
import sys

# Keep Hermes' dependency-env paths (if the scheduler injected any) away from this stdlib-only engine.
sys.path = [p for p in sys.path if "/.hermes/installs/" not in p and not p.rstrip("/").endswith("/.hermes/hermes-agent")]
sys.path.insert(0, os.path.expanduser("~/.hermes/skills/software-development/hermes-upgrade-monitor/scripts"))

import upgrade_monitor  # noqa: E402

sys.exit(upgrade_monitor.main(["eod"]))
