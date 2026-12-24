# Changelog — hermes-upgrade-monitor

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
