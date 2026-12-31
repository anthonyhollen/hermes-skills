# Changelog — hermes-upgrade-monitor

## 1.2.0 — 2026-12-31
Notify: the post-upgrade watch now checks your own skill updates before calling a changed output a problem.
- New `scripts/update_check.py`: before a missing-line, short, silent or slow finding, compare the
  job's code at its last normal run with its code at the odd one (skills repo reflog + live files).
  Set aside when the diff's own text explains the difference, or when the job had run normally on
  this Hermes before a file it runs changed; one line in the next summary. Failures, new errors, the
  job's own fallback messages and anything already odd before the update are never excused; silence
  is never excused on timing, slowness never by text.
- Findings already open when this ships get the same test once.
- Trigger: two false alarms in the v1.1.1 watch, both after deliberate updates (the Spotify 03:00
  post became a card, 2.31.0; the commute report got a short layout, sg-commute 1.15.0).
- Two independent reviews before release found, and these are fixed: an unrelated push cleared an
  already-alerted breakage; a quiet run before an upgrade could make silence normal; script failure
  messages printed with exit 0 passed; task-tracker's path style was invisible; a check error stayed
  open for the whole watch.
- Tests: `OwnUpdates` cases on a throwaway skills repo.

## 1.1.2 — 2026-12-30
Notify: the 23:30 post-upgrade summary keeps the Hermes-logs and other-observations sections short — only what deserves a look gets a line.
- 23:30 summary: the 📜 Hermes logs field is a digest, not a log dump. One `Quiet — …` line (counts
  only) unless a new error signature, an error-rate spike or a day well above the usual error rate
  needs a look — then at most three short lines plus a counts line. Log findings now appear only
  there, never also as a second issue field (both headers were `📜 Hermes logs`).
- 23:30 summary: 🔍 Other observations collapses each kind to one line — new warning types grouped
  by logger (with the top message as gist), plugin version changes, upgrade config changes (first
  summary only) and sentinel events — and the field is left out when there is nothing to say.
- Tests: three new EOD cases (quiet digest, new-error digest, one-line-per-kind observations).
  User request after the day-5 summary was a wall of warning signatures.

## 1.1.1 — 2026-12-25
- Start notice title says how the watch began: "started automatically" (the sentinel, after an
  upgrade) or "started manually" (`arm`), instead of "started" / "started by hand".
- New `resend-start [--dry-run]`: post the armed watch's start notice again (state untouched).

## 1.1.0 — 2026-12-25
- Readable messages (user request after the first live start notice was a wall of text): the start
  notice, hourly alerts, sentinel posts and wrap-up are now embeds in the same tile layout as the
  23:30 summary — inline tiles up top, issues grouped by type under emoji headers, one line per issue
  with the job in bold, spacing between sections. The summary gains a six-tile headline row.
- Only the alerts that actually fit in a message are marked as reported.
- First live run: armed itself on the v1.0.0 → v1.1.1 upgrade (2026-12-25 10:37; the 10:22 tick
  correctly waited for `source-completion-pending` to clear).

## 1.0.1 — 2026-12-24
- Fix: "is `hermes update` still running" matched the gateway itself (it is launched as
  `python -c <code>` whose text mentions "the update"), so a real upgrade would never have armed.
  Now only a `hermes … update` argument or the updater's `'update','--…` form counts, and the
  gateway's own pid is skipped. Found by the post-install live check of upgrade_settled().

## 1.0.0 — 2026-12-24
- New skill: post-upgrade watch. Crontab sentinel (version-change detection, gateway sampling,
  config/plugin snapshots, scheduler watchdog) + two paused no-agent cron jobs (hourly check,
  23:30 summary) that run only while a watch is armed and pause themselves when every weekly job
  has had a clean run (8-day cap).
- Calibrated with `simulate` on past windows of live data (143/324/470 runs → 0/1/2 alerts, all
  genuine). Tuning from that: "usual completion lines" must be status-like (`marker_regex`; the
  commute/weather data lines false-alarmed); short outputs seen before the upgrade are known states.
- Independent review fixes before release: never rename Hermes' jobs.json on a bad read; report a
  failure even if the job already ran cleanly again before the check; a test watch never captures
  a real upgrade; hand-pause detection survives a re-arm; stronger id masking (UUIDs, 0x addresses,
  mixed tokens) so one error doesn't look new every time; issues are only marked reported when the
  message actually shows them; embed size budget; first check triggered after the state lock is
  released; all posts via the REST API with stdout as the backup path; coverage counts clean runs
  only after the gateway restarted onto the new code.
- Verified on the Pi (v1.0.0): a no-agent job can pause itself mid-run; `cron resume --run-now/--at`
  are one-shot-only, so arming uses plain resume + a detached `cron run`.
