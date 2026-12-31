---
name: hermes-upgrade-monitor
category: software-development
version: 1.2.0
description: Post-upgrade watch for the Hermes agent on this Pi. After every Hermes core version change a crontab sentinel arms two paused no-agent cron jobs — an hourly check that is silent unless a cron job failed, went silent, was missed or slowed down, a new error shows in the Hermes logs, a service restarted or gateway memory/CPU/LLM spend drifted (an odd output that your own skill update accounts for is not reported), and a 23:30 daily summary — until every job that runs at least weekly has had a clean run (8 days at most), then pauses them. Zero LLM tokens.
author: ham
triggers:
  - "post-upgrade monitor"
  - "post-upgrade watch"
  - "is the upgrade monitor running"
  - "upgrade monitoring status"
  - "arm the upgrade monitor"
  - "stop the post-upgrade watch"
metadata:
  hermes:
    tags: [hermes, upgrade, monitoring, cron, watchdog, maintenance]
    related_skills: [hermes-upgrade-analysis, hermes-skill-tuneup, backup-cleaner]
---

# Hermes upgrade monitor

## Overview
An upgrade can break things quietly: a cron script that loses an import in the new dependency
environment, a job that exits 0 but never posts, a scheduler that stops ticking, a memory leak.
This skill watches for exactly that after every Hermes core version change, stays silent while
everything is fine, and switches itself off once every scheduled job has proven itself.
**Pure Python, stdlib only, zero LLM tokens.**

| Part | Where | Runs | Does |
|---|---|---|---|
| Sentinel | user crontab (`7-59/15 * * * *`, outside Hermes) | always | detects a version change and arms the watch; samples gateway RSS/CPU (the baseline for the next upgrade); snapshots config.yaml + plugin versions; while armed, watchdogs the cron ticker, the gateway and the hourly check and posts straight to #alerts if they stall; keeps the two jobs paused/resumed in line with the watch |
| `Post-upgrade monitor (hourly)` | Hermes no-agent job, `0 * * * *`, script `upgrade_monitor_check.py` | only while armed | evaluates everything since the last check; posts alerts to #alerts, or nothing |
| `Post-upgrade monitor (23:30 summary)` | Hermes no-agent job, `30 23 * * *`, script `upgrade_monitor_eod.py` | only while armed | posts the day's observations as one embed in #alerts |

Engine: `scripts/upgrade_monitor.py` (the two cron wrappers in `~/.hermes/scripts/` import it) and
`scripts/update_check.py` (the check against your own updates).
State: `~/.hermes/upgrade-monitor/` (state.json, baseline.json, samples.jsonl, config_snapshot.json,
monitor.log, sentinel.log). Not mirrored to git.

## Lifecycle
1. **Detect.** The sentinel compares `git rev-parse HEAD` of `~/.hermes/hermes-agent` with the last
   commit it saw (update receipts are not used: `hermes update --check` overwrites `latest.json`).
   Any core commit change counts — upgrade, rollback or a reinstall. Plugin updates don't arm it;
   they show up as observations.
2. **Settle.** It arms only when no `hermes update` process is running, no unfinished-update marker
   exists (`fleet_restart_pending`, `installs/*/source-completion-pending`), and the gateway has
   restarted onto the new code (process start ≥ the HEAD move from `git reflog`) and been up 3 min.
   If that doesn't happen within 90 min it posts once to #alerts saying why.
3. **Arm.** The watch window starts at the HEAD move, so runs missed or failed during the update
   count; a *clean* run only counts toward completion once the gateway runs the new code. A baseline is built from the 14 days before it: per job (from `cron/executions.db` and
   the saved outputs) median/p95 runtime and start delay, silent rate, output size, "usual
   completion lines", known error-looking lines; Hermes log error signatures and their daily rate;
   daily LLM tokens/cost; the previous version's gateway RSS-by-uptime curve and CPU. Both jobs
   are resumed (plain `hermes cron resume`) and the first hourly check is started at once with a
   detached `hermes cron run`.
4. **Start notice.** The first hourly run posts one message — titled "started automatically" (sentinel,
   after an upgrade) or "started manually" (`arm`): versions, how many jobs are watched,
   the 8-day cap, the monthly jobs that are import-checked only, the pre-flight import check,
   gateway size, and the config/plugin changes the upgrade made.
5. **Watch.** Hourly: silent unless there is a *new* finding. Each issue alerts once; it alerts
   again only if it gets worse or comes back after clearing. An issue that already cleared before
   the check (a failure, then a clean run 15 min later) is still reported once, marked "cleared".
   At most 10 lines per check; the rest follow next hour. 23:30: always posts while armed.
   A new error-looking output line, once reported, is learned for that job, so a benign new line
   doesn't keep the job from counting as clean.

   **Layout:** every message is a Discord embed in the same tile style — a row of small inline tiles
   (e.g. 👀 Watching · ⏳ Ends by · 🧪 Pre-flight; 🧭 Coverage · 📆 Day · 📋 Next summary), then issues
   grouped under emoji headers (❌ Failed or stuck · 🤫 Silent failures · 🧪 Pre-flight · 📜 Hermes
   logs · 🐢 Performance · 🖥️ System · ⚙️ Monitor), each line `🔴 **Job** · what happened`. The 23:30
   summary opens with six tiles (🏃 Runs today · 🧭 Coverage · 🚨 Open issues · 🤖 LLM today · 💾 Host ·
   🔄 Restarts); sentinel posts are a red 🚨 embed.

   **Summary digest (23:30):** the `📜 Hermes logs` field is a verdict, not a log dump — one
   `Quiet — …` line when the logs need no look, otherwise at most a few lines for what does (a
   new error signature, an error-rate spike, a day well above the usual error rate), followed by
   one counts line. Log findings appear only there, never also under the issue headers.
   `🔍 Other observations` collapses each kind to one line (new warning types grouped by logger,
   plugin version changes, upgrade config changes on the first summary only, sentinel events)
   and is left out when there is nothing to say. Say it only when the detail would change what
   Ham does.

   **Delivery:** every post goes through the bot's REST API (to #alerts; #playground for a test
   watch), so alerts don't depend on the Hermes delivery path being monitored. If a post fails,
   the text goes to stdout and the cron job delivers it to #alerts as a backup.
6. **Complete.** When every enabled job that fires at least weekly (day-of-month and month `*`)
   has had a clean run since the upgrade — a job whose last run failed has to run cleanly again —
   or after 8 days, the hourly check posts a wrap-up embed and pauses both jobs. The sentinel
   goes back to sampling. A second upgrade during a watch restarts it for the new version
   (the pre-upgrade baseline and open state issues carry over).

Monthly jobs (SG Economy Barometer, Food Expense reminder) don't hold the watch open: they are
import-checked on day 1 and daily, and watched normally if they fire inside the window.

## Your own updates are checked first
These skills change often, so the pre-upgrade baseline goes stale. Before a **missing usual line,
short output, unexpected silence or slow run** is reported, the engine asks whether your own update
to that job accounts for it. Evidence is the skills repo on the Pi (`code_repo`, default
`~/hermes-skills-repo`): its reflog says what code was live at the last normal run and at the odd one.

| Verdict | When | What you see |
|---|---|---|
| Proven | the diff explains it: a line that vanished carries text the update removed, or a new line carries text it added | one line in the next 23:30 summary |
| Timed | the job ran normally on this Hermes, then a file it actually runs changed, but the text doesn't show why (never for silence) | the same, worded "worth a glance" |
| Not explained | anything else | the alert, saying the job was updated if it was |

- **Never excused:** a failed, missed, stuck or undelivered run; a new error-looking line; a new line
  that is one of the job's own fallback messages ("… unavailable", "did not complete", "⚠️ …"); a
  slow run over half the script timeout. A failure or new error after an update says so
  (`since your update: …`).
- **Already odd before the update:** an update pushed after a job went wrong (a fix that didn't
  work, or something unrelated) doesn't clear it. This lasts until the job looks normal again, or
  shows new text that an update added (a redesign).
- **Slow runs** are only excused by timing (text says nothing about speed), and need a normal run on
  this Hermes first.
- **Job code** = its cron script, sibling scripts it imports, and the code files of every skill
  folder it names (not docs or tests). "A file it runs" = what the script imports or names, followed
  on from there. Only repo-tracked files count, so nothing the Hermes upgrade rewrites (bundled
  skills, plugins) can excuse itself. Edits on the Pi count before they are committed.
- **New normal:** an accepted run is what later runs are compared with, also across a second upgrade
  during a watch. A run much shorter, silent or far slower than that is checked afresh. A run from
  before the upgrade is only taken as the new normal when it shows text that an update added.
- **Limits:** text proof accepts the whole run, so a second, unrelated change in that same run is
  covered too (the summary line still names the job). The old "usual line" can't be checked for a
  reformatted job until the next upgrade builds a new baseline; failures, errors and delivery are
  still watched.
- If the check itself breaks, findings are reported as before, plus one "your updates" monitor line.

## What it flags

| Category | Signal | Severity | Default threshold |
|---|---|---|---|
| Failures | run failed / cancelled / unknown state | 🔴 | any |
| | result not delivered (`delivery_outcome` failed/unknown) | 🔴 | any |
| | run stuck in claimed/running | 🔴 | script timeout (600 s) + 5 min |
| Silent failures | run booked as `missed` | 🟡 | any |
| | job overdue (`next_run_at` passed, no run) | 🔴 | 10 min grace |
| | ran but posted nothing, when it normally posts | 🟡 | baseline silent rate ≤ 10 % |
| | output much shorter than usual | 🟡 | < 50 % of the baseline 10th-percentile size, unless that exact short output occurred before the upgrade ("No new receipts to process.") |
| | usual completion line missing (e.g. "Morning brief pipeline complete.") | 🟡 | line in ≥ 95 % of baseline outputs and status-like (`marker_regex`) |
| | new error-looking output line never seen before the upgrade | 🟡 | `error_line_regex`, digits/ids masked |
| Pre-flight | a job script's imports don't resolve on its real interpreter, or it doesn't compile | 🔴 | daily + at arm |
| Errors | new ERROR/CRITICAL signature in `logs/errors.log` | 🟡 | first occurrence |
| | known signature's rate spikes | 🟡 | ≥ 3 in 24 h and > 3× the baseline daily rate |
| | user service down / restarted by systemd (crash per journal) | 🔴 / 🟡 | `units` in config |
| | update left unfinished (marker files) | 🔴 | any |
| Performance | run much slower than usual | 🟡 | > max(2× median, 1.5× p95) and +30 s |
| | late start | 🟡 | > 180 s and > baseline p95 + 60 s |
| | gateway RSS vs the previous version at the same uptime | 🟡 | > 1.3× and +100 MB, after 1 h uptime |
| | gateway RSS climbing (leak) | 🟡 | > 8 MB/h and +50 MB over 6 h |
| | gateway CPU | 🟡 | 2-h average > max(6 %, 3× baseline) |
| | disk / RAM | 🔴/🟡 | < 1 / 2 GB free · < 600 MB available |
| | LLM tokens/cost today | 🟡 | > max(3× baseline daily mean, 150k tokens / $0.10) |
| Info (summary only) | new warning signatures (one grouped line), planned restarts, plugin version changes | ℹ️ | — |

Every collector is guarded: if one crashes, that becomes a 🟡 "Monitor check … failed" finding,
so a blind spot is never silent. Thresholds live in `DEFAULT_CONFIG` and can be overridden in
`config.json` (`thresholds`, `job_overrides: {"<job id>": {"skip": ["marker", "newerr", ...]}}`).

The sentinel covers what the hourly job can't report about itself (direct REST post to #alerts,
repeated at most every 6 h): cron ticker heartbeat older than 10 min, gateway down on two ticks,
hourly check not run for 75 min, hourly check's last run ending in error / delivery failure.

## Commands (on the Pi)
```bash
M=~/.hermes/skills/software-development/hermes-upgrade-monitor/scripts/upgrade_monitor.py
/usr/bin/python3 $M status                     # phase, jobs, crontab, coverage, findings
/usr/bin/python3 $M simulate --since "2026-12-21 08:00" -v   # pretend an upgrade happened then (read-only)
/usr/bin/python3 $M simulate --since "..." --post-test       # same, and post the messages to #playground
/usr/bin/python3 $M arm --test                 # real watch on the current version, every post to #playground
/usr/bin/python3 $M disarm --reason "done testing"
/usr/bin/python3 $M check --dry-run            # what the next hourly run would post (state untouched)
/usr/bin/python3 $M resend-start [--dry-run]   # post the armed watch's start notice again
/usr/bin/python3 $M eod --dry-run --force      # the summary, any time of day
/usr/bin/python3 $M install [--dry-run]        # create both jobs (paused) + crontab line if missing
```
Stopping a watch: `disarm`, or pause either job by hand (`hermes cron pause <id>`): the sentinel
treats a pause after it resumed the job as "stop", and pauses the other one too. If Hermes itself
paused the job (a `paused_reason` that isn't ours), it also posts why to #alerts. A `--test` watch
never carries over: a real upgrade during it starts a real watch.

## Install (once)
1. Deploy the skill + `scripts/upgrade_monitor_check.py` / `upgrade_monitor_eod.py` (git push).
2. `/usr/bin/python3 $M install` — creates both jobs paused with `--no-agent --catch-up off
   --no-wrap-response --interpreter /usr/bin/python3 --deliver discord:<#alerts>`, adds the
   crontab line (previous crontab saved as `~/.hermes/upgrade-monitor/crontab.before-install`).
3. The first sentinel tick records the current version; nothing is armed until it changes.

## Gotchas
- `hermes cron pause` has no reason flag; manual pauses are recognised by `paused_at` being later
  than the sentinel's own resume.
- `hermes cron resume --run-now` / `--at` are one-shot-only (recurring jobs refuse them), so arming
  uses a plain resume plus a detached `hermes cron run` (which blocks until the job ends). A resumed
  job whose `next_run_at` is in the past keeps it due; the jobs use `--catch-up off` (the stale slot
  is booked as missed), and the EOD script refuses to post outside 23:15–23:59 anyway.
- A job can pause itself from inside its own run (verified 2026-12-24 on v1.0.0): the scheduler's
  post-run bookkeeping keeps `state: paused`.
- The jobs run on `/usr/bin/python3`, not Hermes' dependency env: the monitor must keep working
  when the upgrade breaks that env. The wrappers strip any `.hermes/installs` / repo paths from
  `sys.path`, and child processes get no `PYTHONPATH`.
- Hermes keeps only the last 50 output files per job and ~1000 execution rows (about 14 days):
  the baseline is computed and frozen at arm time.
- The hourly check at :00 judges runs that finished before it; a job that fires at :00 is judged
  an hour later. The sentinel runs at :07/:22/:37/:52 to stay clear of :00 and :30.
- The 23:30 digest is the only place `log`/`lograte` findings are shown: `build_eod` drops
  them from the issue groups (they used to render as a second `📜 Hermes logs` field) and
  passes them to `_log_lines`. Whatever the digest displays must go into `_eod_shown` too —
  `cmd_eod` only marks what is in that list as reported, else the next hourly check re-alerts
  the same finding. The "errors above the usual day" line reuses `log_rate_min` /
  `log_rate_ratio` so the config overrides still tune it.
- A skill that keeps code outside the repo can't be checked: its changes are never excused.
- The update check runs only when a run looks odd; it reads git, costs no tokens and never writes to
  the repo.
- Release-specific notes (e.g. the v1.0 `hermes cron run` blocking change) belong in the
  hermes-upgrade-analysis records, not here.

## Testing
`python3 scripts/test_upgrade_monitor.py` — offline tests on a synthetic Hermes home (no Pi,
Discord or hermes CLI). On the Pi, `simulate` against a past window is the false-positive check:
2026-12-24 calibration over 143 / 324 / 470 real runs (3, 7 and 10 days) raised 0 / 1 / 2 alerts,
all genuine (a news feed down, one 35 s triage run). The monitor never renames or rewrites Hermes'
own files (jobs.json etc.); a half-written read is retried and otherwise ignored.
