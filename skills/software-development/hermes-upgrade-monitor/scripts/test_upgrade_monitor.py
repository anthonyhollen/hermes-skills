#!/usr/bin/env python3
"""Offline tests for upgrade_monitor.py (synthetic Hermes home; no Pi, Discord or hermes CLI).

Run: python3 skills/software-development/hermes-upgrade-monitor/scripts/test_upgrade_monitor.py
"""
import io
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stdout

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import upgrade_monitor as um  # noqa: E402

NOW = time.time()
CFG = um.load_config()
CFG["code_repo"] = ""    # no skills repo unless a test builds one


def mk_exec(jid, t, dur=10.0, status="completed", error=None, delivery="delivered", sched=True, eid=None):
    return {"id": eid or "%s-%d" % (jid, t), "job_id": jid, "status": status,
            "claimed_at": um.iso_local(t - 2), "started_at": um.iso_local(t) if status != "missed" else None,
            "finished_at": um.iso_local(t + dur) if status not in ("missed", "running") else None,
            "error": error, "delivery_outcome": delivery,
            "scheduled_instant": um.iso_local(t - 3) if sched else None}


class Home(object):
    """A throwaway Hermes home with jobs.json, executions.db, outputs and errors.log."""

    def __init__(self):
        self.dir = tempfile.mkdtemp(prefix="um-test-")
        for d in ("cron/output", "logs", "scripts"):
            os.makedirs(os.path.join(self.dir, d))
        um.set_home(self.dir)
        self.jobs = []
        self.execs = []
        self.log_lines = []

    def job(self, jid, name, expr="0 * * * *", script=None, enabled=True, **kw):
        j = {"id": jid, "name": name, "enabled": enabled, "state": "scheduled" if enabled else "paused",
             "schedule": {"kind": "cron", "expr": expr}, "script": script or (jid + ".py"),
             "next_run_at": um.iso_local(NOW + 1800)}
        j.update(kw)
        self.jobs.append(j)
        return j

    def output(self, jid, t, body=None, silent=False):
        d = os.path.join(self.dir, "cron", "output", jid)
        os.makedirs(d, exist_ok=True)
        name = time.strftime("%Y-%m-%d_%H-%M-%S", time.localtime(t)) + ".md"
        head = "# Cron Job: %s\n\n**Job ID:** %s\n**Run Time:** x\n**Mode:** no_agent (script)\n" % (jid, jid)
        if silent:
            txt = head + "**Status:** silent (empty output)\n"
        else:
            txt = head + "\n---\n\n" + "\n".join(body or []) + "\n"
        with open(os.path.join(d, name), "w") as f:
            f.write(txt)

    def run(self, jid, t, body=None, silent=False, **kw):
        e = mk_exec(jid, t, **kw)
        self.execs.append(e)
        if e["status"] == "completed":
            self.output(jid, t + kw.get("dur", 10.0), body, silent)
        return e

    def log(self, t, lvl, logger, msg):
        self.log_lines.append("%s,123 %s %s: %s" % (time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(t)), lvl, logger, msg))

    def flush(self):
        with open(os.path.join(self.dir, "cron", "jobs.json"), "w") as f:
            json.dump({"jobs": self.jobs}, f)
        db = os.path.join(self.dir, "cron", "executions.db")
        if os.path.exists(db):
            os.remove(db)
        c = sqlite3.connect(db)
        c.execute("create table executions (id text primary key, job_id text, source text, status text, claimed_at text, "
                  "started_at text, finished_at text, error text, delivery_outcome text, scheduled_instant text)")
        for e in self.execs:
            c.execute("insert into executions values (?,?,?,?,?,?,?,?,?,?)",
                      (e["id"], e["job_id"], "builtin", e["status"], e["claimed_at"], e["started_at"], e["finished_at"],
                       e["error"], e["delivery_outcome"], e["scheduled_instant"]))
        c.commit()
        c.close()
        with open(os.path.join(self.dir, "logs", "errors.log"), "w") as f:
            f.write("\n".join(sorted(self.log_lines)) + "\n")

    def close(self):
        shutil.rmtree(self.dir, ignore_errors=True)


def offline(test):
    """Stub every host/subprocess touchpoint."""
    test.calls = []
    test.posts = []
    test.triggered = []
    test._saved = {k: getattr(um, k) for k in ("unit_props", "gateway_info", "hermes", "discord_post", "run_cmd",
                                                 "env_python", "update_markers", "read_ticker", "trigger_run",
                                                 "collect_smoke")}
    um.trigger_run = lambda cfg, jid: test.triggered.append(jid)
    um.unit_props = lambda unit: None
    um.gateway_info = lambda cfg: {"pid": 0, "active": True}
    um.hermes = lambda cfg, *a, **k: (test.calls.append(a) or (0, "ok", ""))
    um.discord_post = lambda ch, content=None, embed=None: (test.posts.append((ch, content, embed)) or (True, "sent"))
    um.run_cmd = lambda argv, **k: (1, "", "stubbed")
    um.env_python = lambda: None
    um.update_markers = lambda: []
    um.read_ticker = lambda: NOW


def restore(test):
    for k, v in test._saved.items():
        setattr(um, k, v)


WORDS = "alpha bravo charlie delta echo foxtrot golf hotel india juliet kilo lima mike november oscar papa".split()
BRIEF = (["→ fetch_rss.py", "Fetching RSS feeds...", "  CleanTechnica: 45 articles"]
         + ["  story: %s %s camera news" % (WORDS[i % 16], WORDS[(i * 7) % 16]) for i in range(30)]
         + ["✓ footer sent (107 units). ID: 1585439679916806167", "Morning brief pipeline complete."])


class Pure(unittest.TestCase):
    def test_norm_line_masks_volatile_parts(self):
        a = um.norm_line("[2026-12-24 07:00:57 SGT] Triage complete (2s).")
        b = um.norm_line("[2026-12-23 19:00:01 SGT] Triage complete (14s).")
        self.assertEqual(a, b)
        self.assertEqual(um.norm_line("ID: 1585439679916806167 sent"), um.norm_line("ID: 1585439676767146042 sent"))
        self.assertEqual(um.norm_line("Job 'f5e75496918a' ok"), um.norm_line("Job 'afdb0b06e11a' ok"))

    def test_redact_strips_tokens_and_truncates(self):
        s = um.redact("token=abcdefghijklmnopqrstuvwxyz0123456789ABCD and more " * 5, 60)
        self.assertNotIn("abcdefghijklmnopqrstuvwxyz", s)
        self.assertLessEqual(len(s), 60)

    def test_is_weekly(self):
        mk = lambda e: {"schedule": {"kind": "cron", "expr": e}}
        self.assertTrue(um.is_weekly(mk("0 * * * *")))
        self.assertTrue(um.is_weekly(mk("5 11 * * 0")))
        self.assertTrue(um.is_weekly(mk("25 7 * * 2,3,4")))
        self.assertFalse(um.is_weekly(mk("30 9 27 * *")))
        self.assertFalse(um.is_weekly(mk("0 9 1-5 * *")))
        self.assertTrue(um.is_weekly({"schedule": {"kind": "interval"}}))
        self.assertFalse(um.is_weekly({"schedule": {"kind": "once"}}))

    def test_update_cmdline_detection(self):
        self.assertTrue(um.is_update_cmdline(["/home/amh/.hermes/hermes-agent/.hermes/bin/hermes", "update", "--yes"]))
        self.assertTrue(um.is_update_cmdline(["python3", "-I", "-c", "import x; main(['hermes_cli','update','--yes'])"]))
        self.assertFalse(um.is_update_cmdline(["python3", "-c", "import hermes\n# launch again once the update that owns it finishes"]))
        self.assertFalse(um.is_update_cmdline(["apt", "update"]))
        self.assertFalse(um.is_update_cmdline(["/usr/bin/python3", "upgrade_monitor.py", "update"]))
        self.assertFalse(um.is_update_cmdline(["hermes", "cron", "list"]))

    def test_ref_at_interpolates(self):
        ref = [[1, 400], [3, 400], [333, 540]]
        self.assertEqual(um.ref_at(ref, 0.5), 400)
        self.assertAlmostEqual(um.ref_at(ref, 168), 470, delta=1)
        self.assertEqual(um.ref_at(ref, 999), 540)
        self.assertIsNone(um.ref_at([], 5))

    def test_config_diff_hashes_secrets(self):
        old = {"lsp.enabled": "true", "dashboard.basic_auth.password_hash": "sha:aaa", "x": "1"}
        new = {"lsp.enabled": "false", "dashboard.basic_auth.password_hash": "sha:bbb", "y": "2"}
        d = um.config_diff(old, new)
        self.assertIn("config lsp.enabled true → false", d)
        self.assertIn("config x removed", d)
        self.assertTrue(any(s.startswith("config y added") for s in d))
        self.assertEqual(um.plugin_diff({"spotify": "2.2.1"}, {"spotify": "2.2.2", "new": "1.0"}),
                         ["plugin new installed (1.0)", "plugin spotify 2.2.1 → 2.2.2"])

    def test_findings_alert_once_reopen_escalate(self):
        w = {"findings": {}}
        f = um.upsert(w, "fail:j", "amber", "fail", "x", NOW)
        self.assertTrue(um.needs_alert(f))
        um.mark_alerted([f], NOW)
        um.upsert(w, "fail:j", "amber", "fail", "x again", NOW + 1)
        self.assertFalse(um.needs_alert(w["findings"]["fail:j"]))
        um.upsert(w, "fail:j", "red", "fail", "worse", NOW + 2)
        self.assertTrue(um.needs_alert(w["findings"]["fail:j"]))
        um.mark_alerted([w["findings"]["fail:j"]], NOW)
        um.resolve(w, "fail:j", NOW + 3)
        self.assertFalse(um.needs_alert(w["findings"]["fail:j"]))
        f2 = um.upsert(w, "fail:j", "amber", "fail", "back", NOW + 4)
        self.assertTrue(f2["reopened"])
        self.assertTrue(um.needs_alert(f2))
        info = um.upsert(w, "logw:k", "info", "logw", "w", NOW)
        self.assertFalse(um.needs_alert(info))

    def test_field_and_text_limits(self):
        lines = ["line %03d " % i + "x" * 60 for i in range(100)]
        f = um.field("Big", lines)
        self.assertLessEqual(len(f["value"]), 1024)
        self.assertIn("more", f["value"])
        t = um.fit_text(lines)
        self.assertLessEqual(len(t), 1900)
        e = {"title": "t", "description": "d", "fields": [f] * 6, "footer": {"text": "f"}}
        self.assertLessEqual(len(um.embed_to_text(e)), 1900)


class RunEval(unittest.TestCase):
    def setUp(self):
        self.h = Home()
        offline(self)

    def tearDown(self):
        restore(self)
        self.h.close()

    def baseline_for(self, jid, body=BRIEF, n=8, dur=20.0, silent=False):
        outs, execs = [], []
        for i in range(n):
            t = NOW - (20 - i) * 86400
            execs.append({"id": str(i), "job": jid, "status": "completed", "started": t, "finished": t + dur + i % 3,
                          "sched": t - 3, "t": t, "error": None, "delivery": "suppressed"})
            outs.append({"silent": silent, "failed": False, "lines": list(body), "size": sum(len(x) + 1 for x in body)})
        return um.job_baseline(execs, outs, CFG)

    def test_clean_run_has_no_findings(self):
        bl = self.baseline_for("mb")
        out = {"silent": False, "failed": False, "lines": BRIEF, "size": 900}
        e = {"id": "x", "status": "completed", "started": NOW, "finished": NOW + 21, "sched": NOW - 3, "t": NOW}
        res, dur = um.eval_run(e, bl, out, CFG, "Morning Brief")
        self.assertEqual(res, [])
        self.assertEqual(bl["markers"][-1], um.norm_line("Morning brief pipeline complete."))

    def test_silent_failures_are_flagged(self):
        bl = self.baseline_for("mb")
        e = {"id": "x", "status": "completed", "started": NOW, "finished": NOW + 21, "sched": NOW - 3, "t": NOW}
        res, _ = um.eval_run(e, bl, {"silent": True, "failed": False, "lines": [], "size": 0}, CFG, "MB")
        self.assertEqual([r[0] for r in res], ["silent"])
        short = BRIEF[:2] + ["Spotify token refresh failed: [Errno 101] Network is unreachable"]
        res, _ = um.eval_run(e, bl, {"silent": False, "failed": False, "lines": short, "size": 120}, CFG, "MB")
        kinds = sorted(r[0] for r in res)
        self.assertEqual(kinds, ["marker", "newerr", "short"])

    def test_known_short_state_is_not_flagged(self):
        outs, execs = [], []
        long_body = ["[FoodPanda] Found: 2026-12-%02d | Shop %s | 16.1 | order: k4hn" % (i, WORDS[i % 16]) for i in range(1, 9)]
        for i in range(12):
            body = ["No new receipts to process."] if i == 3 else long_body
            outs.append({"silent": False, "failed": False, "lines": body, "size": sum(len(x) + 1 for x in body)})
        bl = um.job_baseline(execs, outs, CFG)
        e = {"id": "x", "status": "completed", "started": NOW, "finished": NOW + 2, "sched": NOW - 3, "t": NOW}
        res, _ = um.eval_run(e, bl, {"silent": False, "failed": False, "lines": ["No new receipts to process."], "size": 28}, CFG, "FP")
        self.assertEqual(res, [])
        res, _ = um.eval_run(e, bl, {"silent": False, "failed": False, "lines": ["partial"], "size": 8}, CFG, "FP")
        self.assertEqual([r[0] for r in res], ["short"])

    def test_known_error_lines_are_not_new(self):
        body = BRIEF + ["  PetaPixel: feed failed: HTTP 503 (skipped)"]
        bl = self.baseline_for("mb", body=body)
        e = {"id": "x", "status": "completed", "started": NOW, "finished": NOW + 21, "sched": NOW - 3, "t": NOW}
        res, _ = um.eval_run(e, bl, {"silent": False, "failed": False, "lines": body, "size": 950}, CFG, "MB")
        self.assertEqual(res, [])

    def test_failure_slow_and_late(self):
        bl = self.baseline_for("mb")
        e = {"id": "x", "status": "failed", "error": "Script exited with code 1\nstderr:\nTraceback ...secret...",
             "started": NOW, "finished": NOW + 5, "sched": NOW - 3, "t": NOW}
        res, _ = um.eval_run(e, bl, None, CFG, "MB")
        self.assertEqual(res[0][0], "fail")
        self.assertNotIn("secret", res[0][2])
        self.assertIn("Script exited with code 1", res[0][2])
        e = {"id": "y", "status": "completed", "started": NOW, "finished": NOW + 200, "sched": NOW - 400, "t": NOW}
        res, _ = um.eval_run(e, bl, {"silent": False, "failed": False, "lines": BRIEF, "size": 900}, CFG, "MB")
        self.assertEqual(sorted(r[0] for r in res), ["late", "slow"])

    def test_usually_silent_job_may_stay_silent(self):
        bl = self.baseline_for("chol", silent=True)
        e = {"id": "x", "status": "completed", "started": NOW, "finished": NOW + 2, "sched": NOW - 3, "t": NOW}
        res, _ = um.eval_run(e, bl, {"silent": True, "failed": False, "lines": [], "size": 0}, CFG, "Chol")
        self.assertEqual(res, [])


class WatchFlow(unittest.TestCase):
    def setUp(self):
        self.h = Home()
        offline(self)
        h = self.h
        self.ws = NOW - 3 * 3600
        h.job("hourly", "Gmail Hourly Triage", "0 * * * *")
        h.job("brief", "Morning Brief", "30 7 * * *")
        h.job("monthly", "SG Economy Barometer (monthly)", "30 9 27 * *")
        h.job("off", "Paused job", "0 18 * * *", enabled=False)
        h.job("mchk", "Post-upgrade monitor (hourly)", script=CFG["check_script"], enabled=False, state="paused")
        h.job("meod", "Post-upgrade monitor (23:30 summary)", "30 23 * * *", script=CFG["eod_script"], enabled=False, state="paused")
        for d in range(1, 10):
            h.run("brief", self.ws - d * 86400, BRIEF, dur=20.0 + d % 3)
            for k in range(6):
                h.run("hourly", self.ws - d * 86400 + k * 3600, ["Found 0 inbox email(s)", "Triage complete (2s)."], dur=3.0)
        h.log(self.ws - 86400, "ERROR", "gateway.run", "Fatal discord adapter error (discord_websocket_health_stale)")
        h.flush()

    def tearDown(self):
        restore(self)
        self.h.close()

    def arm(self):
        st = um.new_state()
        st["last_seen"] = {"commit": "a" * 40, "version": "v1.0.0", "head_moved_at": self.ws}
        cur = {"commit": "b" * 40, "version": "v1.1.0", "head_moved_at": self.ws}
        um.do_arm(st, CFG, cur, self.ws, "upgrade")
        return st

    def check(self):
        n = len(self.posts)
        buf = io.StringIO()
        with redirect_stdout(buf):
            um.cmd_check(CFG)
        self.stdout = buf.getvalue()
        return "\n".join((p[1] or "") + (um.embed_to_text(p[2], limit=6000) if p[2] else "") for p in self.posts[n:])

    def test_arm_start_notice_then_silence(self):
        st = self.arm()
        um.save_state(st)
        self.h.run("hourly", self.ws + 3600, ["Found 1 inbox email(s)", "Triage complete (3s)."], dur=3.0)
        self.h.flush()
        out = self.check()
        self.assertIn("🔎 Post-upgrade watch started automatically", out)
        self.assertIn("Hermes v1.0.0 → v1.1.0", out)
        self.assertIn("**2** weekly jobs", out)
        self.assertIn("SG Economy Barometer", out)
        self.assertEqual(self.check().strip(), "", "second check with nothing new must be silent")

    def test_failure_alerts_once_and_blocks_coverage(self):
        um.save_state(self.arm())
        self.check()
        self.h.run("hourly", self.ws + 3600, status="failed", error="Script exited with code 1")
        self.h.flush()
        out = self.check()
        self.assertIn("🔴 **Gmail Hourly Triage** · the", out)
        self.assertIn("❌ Failed or stuck", out)
        self.assertIn("**0/2** weekly jobs", out)
        self.assertEqual(self.check().strip(), "")
        self.h.run("hourly", self.ws + 7200, ["Found 0 inbox email(s)", "Triage complete (2s)."], dur=3.0)
        self.h.flush()
        self.assertEqual(self.check().strip(), "")
        w = um.load_state()["watch"]
        self.assertTrue(w["findings"]["fail:hourly"]["resolved_at"])
        _, _, cov, todo = um.coverage_info(w, um.load_jobs(), CFG)
        self.assertEqual([j["id"] for j in cov], ["hourly"])

    def test_completion_posts_wrapup_and_pauses(self):
        um.save_state(self.arm())
        self.check()
        self.h.run("hourly", self.ws + 3600, ["Found 0 inbox email(s)", "Triage complete (2s)."], dur=3.0)
        self.h.run("brief", self.ws + 4000, BRIEF, dur=21.0)
        for j in self.h.jobs:
            if j["id"] in ("mchk", "meod"):
                j["enabled"], j["state"] = True, "scheduled"
        self.h.flush()
        self.check()
        st = um.load_state()
        self.assertEqual(st["phase"], "idle")
        self.assertEqual(st["history"][-1]["why"], "all")
        self.assertTrue(any(p[2] and "complete" in p[2]["title"] for p in self.posts))
        self.assertIn(("cron", "pause", "mchk"), self.calls)
        self.assertIn(("cron", "pause", "meod"), self.calls)

    def test_cap_ends_watch(self):
        st = self.arm()
        st["watch"]["cap_at"] = NOW - 1
        um.save_state(st)
        self.check()
        st = um.load_state()
        self.assertEqual(st["history"][-1]["why"], "cap")
        self.assertTrue(any(p[2] and "cap" in p[2]["title"] for p in self.posts))
        wrap = [p[2] for p in self.posts if p[2] and "cap" in p[2]["title"]][0]
        self.assertIn("⏭️ Never ran cleanly", [f["name"] for f in wrap["fields"]])

    def test_new_log_error_alerts_known_does_not(self):
        um.save_state(self.arm())
        self.check()
        self.h.log(NOW - 60, "ERROR", "gateway.run", "Fatal discord adapter error (discord_websocket_health_stale)")
        self.h.log(NOW - 50, "ERROR", "cron.scheduler", "Job 'abc12345ff' crashed: KeyError 'x'")
        self.h.log(NOW - 40, "WARNING", "cron.scheduler", "something new but only a warning")
        self.h.flush()
        out = self.check()
        self.assertIn("**New error in Hermes logs** · cron.scheduler", out)
        self.assertIn("📜 Hermes logs", out)
        self.assertNotIn("discord", out.lower())
        self.assertNotIn("only a warning", out)

    def test_missed_and_overdue(self):
        um.save_state(self.arm())
        self.check()
        self.h.execs.append(mk_exec("hourly", self.ws + 3600, status="missed"))
        for j in self.h.jobs:
            if j["id"] == "brief":
                j["next_run_at"] = um.iso_local(NOW - 3600)
        self.h.flush()
        out = self.check()
        self.assertIn("skipped (booked as missed)", out)
        self.assertIn("**Morning Brief** · overdue", out)

    def test_eod_summary_embed(self):
        um.save_state(self.arm())
        self.check()
        self.h.run("hourly", self.ws + 3600, ["Found 0 inbox email(s)", "Triage complete (2s)."], dur=3.0)
        self.h.flush()
        buf = io.StringIO()
        with redirect_stdout(buf):
            um.cmd_eod(CFG, force=True)
        embed = self.posts[-1][2]
        self.assertIn("Post-upgrade watch · day", embed["title"])
        self.assertIn("v1.1.0", embed["description"])
        names = [f["name"] for f in embed["fields"]]
        for n in ("🏃 Runs today", "🧭 Coverage", "🚨 Open issues", "🤖 LLM today", "💾 Host", "🔄 Restarts",
                  "⚡ Performance", "📜 Hermes logs"):
            self.assertIn(n, names)
        self.assertEqual(sum(1 for f in embed["fields"][:6] if f["inline"]), 6)
        self.assertLessEqual(sum(len(f["value"]) + len(f["name"]) for f in embed["fields"]) + len(embed["title"]), 6000)
        self.assertTrue(all(len(f["value"]) <= 1024 for f in embed["fields"]))
        self.assertEqual(self.posts[-1][0], CFG["alert_channel"])

    def test_eod_logs_are_a_short_digest_not_a_dump(self):
        um.save_state(self.arm())
        self.check()
        self.h.run("hourly", self.ws + 3600, ["Found 0 inbox email(s)", "Triage complete (2s)."], dur=3.0)
        self.h.log(NOW - 30, "WARNING", "cron.scheduler", "a warning line that must not be dumped")
        self.h.flush()
        buf = io.StringIO()
        with redirect_stdout(buf):
            um.cmd_eod(CFG, force=True)
        embed = self.posts[-1][2]
        fields = {f["name"]: f["value"] for f in embed["fields"]}
        self.assertEqual(len(fields["📜 Hermes logs"].splitlines()), 1)
        self.assertIn("Quiet", fields["📜 Hermes logs"])
        self.assertNotIn("a warning line that must not be dumped", fields["📜 Hermes logs"])
        self.assertIn("New log warnings: 1 type — cron.scheduler ×1", fields["🔍 Other observations"])

    def test_eod_log_digest_summarises_a_new_error(self):
        um.save_state(self.arm())
        self.check()
        self.h.log(NOW - 60, "ERROR", "cron.scheduler", "Job 'abc12345ff' crashed: KeyError 'x'")
        self.h.log(NOW - 50, "WARNING", "agent.auxiliary_client", "Auxiliary title_generation: request timed out")
        self.h.flush()
        buf = io.StringIO()
        with redirect_stdout(buf):
            um.cmd_eod(CFG, force=True)
        embed = self.posts[-1][2]
        names = [f["name"] for f in embed["fields"]]
        self.assertEqual(names.count("📜 Hermes logs"), 1, "log findings must not also appear as a second issue field")
        logs = [f["value"] for f in embed["fields"] if f["name"] == "📜 Hermes logs"][0]
        self.assertIn("New error in Hermes logs", logs)
        self.assertIn("Today: 1 error, 1 warning", logs)
        other = [f["value"] for f in embed["fields"] if f["name"] == "🔍 Other observations"][0]
        self.assertIn("New log warnings: 1 type — agent.auxiliary_client ×1", other)

    def test_eod_other_observations_are_one_line_per_kind(self):
        st = self.arm()
        w = st["watch"]
        for i in range(4):
            um.upsert(w, "logw:%d" % i, "info", "logw",
                      "New warning in Hermes logs: agent.auxiliary_client: Auxiliary title_generation: timed out %d" % i,
                      NOW - 100 + i)
        um.upsert(w, "plugin:x", "info", "plugin", "Plugin spotify 2.2.1 → 2.2.2", NOW - 50)
        um.upsert(w, "plugin:y", "info", "plugin", "Plugin google 1.0.2 → 1.2.0", NOW - 40)
        w["changes"] = ["config lsp.enabled true → false", "config voice.voice_chat_mode added (\"chained\")"]
        um.save_state(st)
        self.check()
        buf = io.StringIO()
        with redirect_stdout(buf):
            um.cmd_eod(CFG, force=True)
        embed = self.posts[-1][2]
        other = [f["value"] for f in embed["fields"] if f["name"] == "🔍 Other observations"][0].splitlines()
        self.assertEqual(len(other), 3)
        self.assertIn("New log warnings: 4 types", other[0])
        self.assertIn("agent.auxiliary_client ×4", other[0])
        self.assertIn("Plugins updated: google 1.0.2 → 1.2.0; spotify 2.2.1 → 2.2.2", other[1])
        self.assertIn("Config changed with the upgrade: lsp.enabled true → false", other[2])

    def test_eod_outside_window_is_noop(self):
        um.save_state(self.arm())
        if um.in_window(time.time(), CFG["eod_window"]):
            self.skipTest("running inside the EOD window")
        um.cmd_eod(CFG)
        self.assertEqual(self.posts, [])

    def test_test_mode_posts_to_playground_only(self):
        st = self.arm()
        st["watch"]["test"] = True
        um.save_state(st)
        self.check()
        self.assertEqual(self.stdout.strip(), "")
        self.assertTrue(self.posts and all(p[0] == CFG["test_channel"] for p in self.posts))
        self.assertIn("[TEST]", self.posts[0][2]["title"])

    def test_posts_go_to_alerts_and_stdout_only_on_failure(self):
        um.save_state(self.arm())
        self.check()
        self.assertEqual(self.posts[0][0], CFG["alert_channel"])
        self.assertEqual(self.stdout.strip(), "")
        um.discord_post = lambda ch, content=None, embed=None: (False, "HTTP 500")
        self.h.run("hourly", self.ws + 3600, status="failed", error="Script exited with code 1")
        self.h.flush()
        um.cmd_check.__globals__  # noqa
        buf = io.StringIO()
        with redirect_stdout(buf):
            um.cmd_check(CFG)
        self.assertIn("Gmail Hourly Triage", buf.getvalue())
        self.assertLessEqual(len(buf.getvalue()), 2000)

    def test_failure_then_clean_before_check_still_alerts(self):
        um.save_state(self.arm())
        self.check()
        self.h.run("hourly", self.ws + 3600, status="failed", error="Script exited with code 1")
        self.h.run("hourly", self.ws + 4500, ["Found 0 inbox email(s)", "Triage complete (2s)."], dur=3.0)
        self.h.flush()
        out = self.check()
        self.assertIn("failed", out)
        self.assertIn("cleared", out)
        self.assertEqual(self.check().strip(), "")

    def test_corrupt_jobs_json_is_left_alone(self):
        path = os.path.join(self.h.dir, "cron", "jobs.json")
        with open(path, "w") as f:
            f.write('{"jobs": [{"id": "x"')
        self.assertEqual(um.load_jobs(), [])
        self.assertTrue(os.path.exists(path))
        self.assertEqual([n for n in os.listdir(os.path.dirname(path)) if "corrupt" in n], [])

    def test_real_rearm_does_not_inherit_test_mode(self):
        st = self.arm()
        st["watch"]["test"] = True
        st["watch"]["resumed"] = {"check": NOW - 100, "eod": NOW - 100}
        w = um.do_arm(st, CFG, {"commit": "d" * 40, "version": "v1.1.1", "head_moved_at": NOW}, NOW, "upgrade")
        self.assertFalse(w["test"])
        self.assertEqual(w["resumed"], {"check": NOW - 100, "eod": NOW - 100})

    def test_norm_line_masks_uuids_and_mixed_ids(self):
        a = um.norm_line("task 3f2b8c1e-9a7d-4e21-b0c4-1d2e3f4a5b6c failed at 0x7f3a9c2b10 id a1b2c3")
        b = um.norm_line("task 9b1c2d3e-4f5a-4b6c-8d7e-9f0a1b2c3d4e failed at 0x7fffe0012340 id z9y8x7")
        self.assertEqual(a, b)

    def test_benign_new_error_line_is_learned_after_alert(self):
        um.save_state(self.arm())
        self.check()
        body = ["Found 0 inbox email(s)", "WARNING: cache refused stale entry", "Triage complete (2s)."]
        self.h.run("hourly", self.ws + 3600, body, dur=3.0)
        self.h.flush()
        self.assertIn("new error-looking output", self.check())
        self.h.run("hourly", self.ws + 7200, body, dur=3.0)
        self.h.flush()
        self.check()
        js = um.load_state()["watch"]["jobs"]["hourly"]
        self.assertGreater(js["last_clean"], js["last_bad"])

    def test_user_pause_stops_watch(self):
        st = self.arm()
        st["watch"]["resumed"] = {"check": NOW - 600, "eod": NOW - 600}
        for j in self.h.jobs:
            if j["id"] == "mchk":
                j["paused_at"] = um.iso_local(NOW - 60)
        self.h.flush()
        um.reconcile(st, CFG, um.load_jobs(), NOW)
        self.assertEqual(st["phase"], "idle")
        self.assertIn("by hand", st["history"][-1]["why"])

    def test_hermes_auto_pause_stops_watch_with_notice(self):
        st = self.arm()
        st["watch"]["resumed"] = {"check": NOW - 600, "eod": NOW - 600}
        for j in self.h.jobs:
            if j["id"] == "meod":
                j["paused_at"] = um.iso_local(NOW - 60)
                j["paused_reason"] = "3 consecutive failures"
            if j["id"] == "mchk":
                j["enabled"], j["state"] = True, "scheduled"
        self.h.flush()
        trig, notes = um.reconcile(st, CFG, um.load_jobs(), NOW)
        self.assertEqual(st["phase"], "idle")
        self.assertTrue(notes and "3 consecutive failures" in notes[0])
        self.assertIn(("cron", "pause", "mchk"), self.calls)

    def test_reconcile_resumes_when_armed_and_pauses_when_idle(self):
        st = self.arm()
        trig, notes = um.reconcile(st, CFG, um.load_jobs(), NOW, run_now=True)
        self.assertIn(("cron", "resume", "mchk"), self.calls)
        self.assertIn(("cron", "resume", "meod"), self.calls)
        self.assertEqual(trig, "mchk")
        self.calls[:] = []
        st2 = um.new_state()
        for j in self.h.jobs:
            if j["id"] == "mchk":
                j["enabled"], j["state"] = True, "scheduled"
        self.h.flush()
        um.reconcile(st2, CFG, um.load_jobs(), NOW)
        self.assertEqual(self.calls, [("cron", "pause", "mchk")])

    def test_rearm_keeps_baseline_and_carries_state_findings(self):
        st = self.arm()
        um.upsert(st["watch"], "disk", "amber", "disk", "Disk low", NOW)
        um.upsert(st["watch"], "fail:hourly", "red", "fail", "failed", NOW)
        before = um.load_json(um.BASELINE_FILE, None)["watch_start"]
        cur = {"commit": "c" * 40, "version": "v1.1.1", "head_moved_at": NOW - 600}
        w = um.do_arm(st, CFG, cur, NOW - 600, "upgrade")
        self.assertEqual(w["chain"], ["v1.0.0", "v1.1.0", "v1.1.1"])
        self.assertIn("disk", w["findings"])
        self.assertNotIn("fail:hourly", w["findings"])
        self.assertEqual(um.load_json(um.BASELINE_FILE, None)["watch_start"], before)

    def test_watchdog_ticker_and_monitor_late(self):
        st = self.arm()
        st["watch"]["armed_at"] = NOW - 2 * 3600
        for j in self.h.jobs:
            if j["id"] == "mchk":
                j["enabled"], j["state"] = True, "scheduled"
                j["last_run_at"] = um.iso_local(NOW - 2 * 3600)
        self.h.flush()
        um.read_ticker = lambda: NOW - 3600
        posts = um.watchdog(st, CFG, um.load_jobs(), NOW)
        text = " ".join(p[1] for p in posts)
        self.assertIn("scheduler looks stalled", text)
        self.assertIn("hourly check hasn't run", text)
        self.assertEqual(um.watchdog(st, CFG, um.load_jobs(), NOW + 900), [], "no repeat within 6 h")
        um.read_ticker = lambda: NOW + 1800
        um.watchdog(st, CFG, um.load_jobs(), NOW + 1800)
        self.assertTrue(any(ev["state"] == "recovered" and ev["kind"] == "ticker" for ev in st["watch"]["events"]))

    def test_collector_crash_becomes_finding(self):
        st = self.arm()
        um.save_state(st)
        orig = um.collect_tokens
        um.collect_tokens = lambda *a: 1 / 0
        try:
            out = self.check()
        finally:
            um.collect_tokens = orig
        self.assertIn("Monitor check “tokens” failed", out)


class Skills(object):
    """A throwaway skills repo; commit() writes the repo and the live copy, as the Pi sync does."""

    def __init__(self, home):
        self.dir = tempfile.mkdtemp(prefix="um-repo-")
        self.home = home
        self.git("init", "-q")

    def git(self, *args, **kw):
        env = dict(os.environ, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", GIT_AUTHOR_NAME="t",
                   GIT_AUTHOR_EMAIL="t@example.invalid", GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.invalid")
        if "at" in kw:
            env["GIT_AUTHOR_DATE"] = env["GIT_COMMITTER_DATE"] = "@%d +0800" % kw["at"]
        subprocess.run(["git", "-C", self.dir] + list(args), check=True, capture_output=True, env=env)

    def write(self, root, rel, text, t):
        path = os.path.join(root, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            f.write(text)
        os.utime(path, (t, t))

    def commit(self, t, msg, files):
        for rel, text in files.items():
            self.write(self.dir, rel, text, t)
            self.write(self.home, rel, text, t)
        self.git("add", "-A")
        self.git("commit", "-qm", msg, at=t)

    def close(self):
        shutil.rmtree(self.dir, ignore_errors=True)


STORIES = ["  story %s: %s camera news today" % (WORDS[i], WORDS[(i * 7) % 16]) for i in range(10)]
OLD = ["## Hot Hits Updated!", "Playlist link: https://example.invalid/p"] + STORIES
NEW = ["[SILENT]", "posted the card; 2 thread messages confirmed"]
WRAPPER = 'SRC = "/home/x/.hermes/skills/media/demo/src"\nfrom post import report\n'
V1 = ('def report(stories):\n    print("## Hot Hits Updated!")\n    print("Playlist link: https://example.invalid/p")\n'
      '    for s, w in stories:\n        print("  story %s: %s camera news today" % (s, w))\n')
V2 = ('FALLBACK = "## Hot Hits Updated!"\ndef report(n, card):\n    if card:\n'
      '        print("[SILENT]\\nposted the card; %d thread messages confirmed" % n)\n'
      '    else:\n        print("The card post failed, plain banner follows")\n        print(FALLBACK)\n')
POST = "skills/media/demo/src/post.py"


class OwnUpdates(unittest.TestCase):
    """An odd output that Ham's own update accounts for is not upgrade breakage."""

    def setUp(self):
        self.h = Home()
        offline(self)
        um.collect_smoke = lambda *a: None
        self.ws = NOW - 6 * 86400
        self.repo = Skills(self.h.dir)
        self.cfg = dict(CFG, code_repo=self.repo.dir)
        self.h.job("sp", "Playlist refresh", "0 3 * * *")
        self.h.job("other", "Another daily job", "0 4 * * *")    # never runs here: keeps the watch open
        self.h.job("mchk", "Post-upgrade monitor (hourly)", script=CFG["check_script"], enabled=False, state="paused")
        self.h.job("meod", "Post-upgrade monitor (23:30 summary)", "30 23 * * *", script=CFG["eod_script"],
                   enabled=False, state="paused")
        self.repo.commit(self.ws - 30 * 86400, "demo 1.0.0: first", {
            "scripts/sp.py": WRAPPER, "skills/media/demo/SKILL.md": "---\nname: demo\n---\n", POST: V1})
        for d in range(1, 10):
            self.h.run("sp", self.ws - d * 86400, OLD)

    def tearDown(self):
        restore(self)
        self.repo.close()
        self.h.close()

    def arm(self):
        self.h.flush()
        st = um.new_state()
        st["last_seen"] = {"commit": "a" * 40, "version": "v1.0.0", "head_moved_at": self.ws}
        um.do_arm(st, self.cfg, {"commit": "b" * 40, "version": "v1.1.0", "head_moved_at": self.ws}, self.ws, "upgrade")
        um.save_state(st)
        self.check()

    def check(self, cfg=None):
        n = len(self.posts)
        with redirect_stdout(io.StringIO()):
            um.cmd_check(cfg or self.cfg)
        return "\n".join((p[1] or "") + (um.embed_to_text(p[2], limit=6000) if p[2] else "") for p in self.posts[n:])

    def eod(self):
        n = len(self.posts)
        with redirect_stdout(io.StringIO()):
            um.cmd_eod(self.cfg, force=True)
        return "\n".join(um.embed_to_text(p[2], limit=6000) for p in self.posts[n:] if p[2])

    def day(self, n, body, **kw):
        self.h.run("sp", self.ws + n * 86400, body, **kw)
        self.h.flush()
        return self.check()

    def update(self, n, msg="demo 2.0.0: post a card", files=None):
        self.repo.commit(self.ws + n * 86400, msg, files or {POST: V2})

    def watch(self):
        st = um.load_state()
        return st["watch"] or st["last_watch"]

    def note(self, start=""):
        found = [n for k, n in self.watch().get("updates", {}).items() if k.startswith("sp|" + start)]
        return found[-1] if found else None

    def open_issues(self):
        return [f for f in self.watch()["findings"].values() if not f.get("resolved_at") and f["sev"] != "info"]

    def test_without_an_update_it_still_alerts(self):
        self.arm()
        self.day(1, OLD)
        out = self.day(2, NEW)
        self.assertIn("usual line missing", out)
        self.assertNotIn("updated it", out)

    def test_update_text_proves_the_change(self):
        self.arm()
        self.day(1, OLD)
        self.update(1.5)
        out = self.day(2, NEW)
        self.assertNotIn("usual line missing", out)
        self.assertNotIn("much shorter", out)
        self.assertEqual(self.open_issues(), [])
        self.assertTrue(self.note()["proven"])
        w = self.watch()
        self.assertTrue(w["jobs"]["sp"]["last_clean"] > (w["jobs"]["sp"]["last_bad"] or 0))

    def test_summary_names_the_update_once(self):
        self.arm()
        self.day(1, OLD)
        self.update(1.5)
        self.day(2, NEW)
        first = self.eod()
        self.assertIn("✏️ Changed by your updates", first)
        self.assertIn("new output comes from your update (demo 2.0.0", first)
        self.assertIn("Nothing needs your attention", first)
        self.assertNotIn("Changed by your updates", self.eod())

    def test_names_the_update_that_changed_the_output(self):
        self.arm()
        self.day(1, OLD)
        self.update(1.5)
        self.update(1.7, "demo 2.1.0: unrelated", {POST: V2 + "LIMIT = 5\n"})
        self.day(2, NEW)
        self.assertTrue(self.note()["label"].startswith("demo 2.0.0 ("))

    def test_proven_without_any_clean_run_since_the_upgrade(self):
        self.arm()
        self.update(0.5)
        self.assertNotIn("usual line missing", self.day(1, NEW))
        self.assertEqual(self.open_issues(), [])

    def test_unproven_after_a_clean_run_is_a_note_not_an_alert(self):
        self.arm()
        self.day(1, OLD)
        self.update(1.5, "demo 1.0.1: tweak", {POST: V1 + "LIMIT = 5\n"})
        self.assertNotIn("usual line missing", self.day(2, OLD[1:]))
        self.assertFalse(self.note()["proven"])

    def test_unproven_with_no_clean_run_still_alerts(self):
        self.arm()
        self.update(0.5, "demo 1.0.1: tweak", {POST: V1 + "LIMIT = 5\n"})
        out = self.day(1, OLD[1:])
        self.assertIn("usual line missing", out)
        self.assertIn("you updated it (demo 1.0.1", out)

    def test_fallback_line_is_never_excused(self):
        self.arm()
        self.day(1, OLD)
        self.update(1.5)
        out = self.day(2, ["The card post failed, plain banner follows"])
        self.assertIn("much shorter", out)

    def test_failed_run_after_an_update_still_alerts(self):
        self.arm()
        self.day(1, OLD)
        self.update(1.5)
        out = self.day(2, None, status="failed", error="Script exited with code 1")
        self.assertIn("run failed", out)
        self.assertIn("since your update: demo 2.0.0", out)

    def test_new_error_output_after_an_update_still_alerts(self):
        self.arm()
        self.day(1, OLD)
        self.update(1.5)
        out = self.day(2, NEW + ["Traceback (most recent call last):"])
        self.assertIn("new error-looking output", out)
        self.assertIn("usual line missing", out)

    def test_new_format_stays_accepted(self):
        self.arm()
        self.day(1, OLD)
        self.update(1.5)
        self.day(2, NEW)
        self.assertNotIn("usual line", self.day(3, NEW))
        self.day(4, OLD)                              # e.g. the fallback path once
        self.assertNotIn("usual line", self.day(5, NEW))

    def test_breakage_of_the_new_format_alerts(self):
        self.arm()
        self.day(1, OLD)
        self.update(1.5)
        self.day(2, NEW)
        self.assertIn("much shorter", self.day(3, ["ok"]))

    def test_open_finding_from_before_is_judged_again(self):
        self.arm()
        self.day(1, OLD)
        self.update(1.5)
        self.h.run("sp", self.ws + 2 * 86400, NEW)
        self.h.flush()
        blind = dict(self.cfg, code_repo="")          # the monitor as it was before this check
        self.assertIn("usual line missing", self.check(blind))
        st = um.load_state()
        for f in st["watch"]["findings"].values():
            f.pop("judged", None)
        st["watch"].pop("ref", None)
        um.save_state(st)
        self.assertEqual(self.check().strip(), "")
        self.assertEqual(self.open_issues(), [])
        w = self.watch()
        self.assertGreater(w["jobs"]["sp"]["last_clean"], w["jobs"]["sp"]["last_bad"] or 0)
        self.assertNotIn("cleared", self.eod())

    def test_uncommitted_edit_on_the_pi_counts(self):
        self.arm()
        self.day(1, OLD)
        self.repo.write(self.h.dir, POST, V2, self.ws + 1.5 * 86400)
        self.assertNotIn("usual line missing", self.day(2, NEW))
        self.assertIn("edit to post.py", self.note()["label"])

    def test_docs_only_commit_does_not_count(self):
        self.arm()
        self.day(1, OLD)
        self.update(1.5, "demo 1.0.1: docs", {"skills/media/demo/CHANGELOG.md": "posted the card\n"})
        self.assertIn("usual line missing", self.day(2, NEW))

    def test_files_the_repo_does_not_track_do_not_count(self):
        self.arm()
        self.day(1, OLD)
        self.repo.write(self.h.dir, "skills/media/demo/src/vendor.py", 'X = "posted the card; "\n', self.ws + 1.5 * 86400)
        self.assertIn("usual line missing", self.day(2, NEW))

    def test_baseline_older_than_an_update(self):
        self.repo.commit(self.ws - 1.5 * 86400, "demo 2.0.0: post a card", {POST: V2})
        self.h.run("sp", self.ws - 3600, NEW)
        self.arm()
        self.assertEqual(self.day(1, NEW).strip(), "")
        self.assertEqual(self.open_issues(), [])

    def test_an_update_never_clears_what_was_already_odd(self):
        self.arm()
        self.day(1, OLD)
        self.assertIn("usual line missing", self.day(2, OLD[1:]))
        self.update(2.5, "demo 1.0.1: a fix that does not work", {POST: V1 + "LIMIT = 5\n"})
        self.day(3, OLD[1:])
        self.day(4, OLD[1:])
        self.assertEqual([f["sig"] for f in self.open_issues()], ["marker:sp"])
        self.assertIsNone(self.note())

    def test_scripts_own_failure_messages_are_never_excused(self):
        for text in ("playlist refresh did not complete (reason: %s)", "## \u26a0\ufe0f DJ Hermes: %s",
                     "chore nudge skipped: %s", "DeepSeek hasn't run since %s", "not enough eligible tracks %s"):
            sample = text.replace("%s", "x")
            code = {"scripts/sp.py": "def f(x):\n    print(%r %% x)\n" % text}
            import update_check
            self.assertTrue(update_check.degraded(code, OLD, [sample], um.norm_line), text)

    def test_silence_needs_more_than_timing(self):
        self.arm()
        self.day(1, OLD)
        self.update(1.5, "demo 1.0.1: tweak", {POST: V1 + "LIMIT = 5\n"})
        self.h.run("sp", self.ws + 2 * 86400, silent=True)
        self.h.flush()
        self.assertIn("posted nothing", self.check())

    def test_code_the_job_never_runs_does_not_excuse_it(self):
        self.arm()
        self.day(1, OLD)
        self.update(1.5, "demo 1.0.1: another tool", {"skills/media/demo/scripts/carpark.py": "LIMIT = 5\n"})
        self.assertIn("usual line missing", self.day(2, OLD[1:]))

    def test_quiet_run_before_the_upgrade_is_not_a_new_normal(self):
        self.repo.commit(self.ws - 5 * 86400, "demo 1.0.1: tweak", {POST: V1 + "LIMIT = 5\n"})
        self.h.run("sp", self.ws - 3600, ["No new songs to process."])
        self.arm()
        self.assertIn("much shorter", self.day(1, ["No new songs to process.", "extra line " * 3]))

    def test_second_upgrade_keeps_what_was_odd_and_what_was_accepted(self):
        self.arm()
        self.day(1, OLD)
        self.assertIn("usual line missing", self.day(2, OLD[1:]))
        self.update(2.5, "demo 1.0.1: tweak", {POST: V1 + "LIMIT = 5\n"})
        st = um.load_state()
        um.do_arm(st, self.cfg, {"commit": "c" * 40, "version": "v1.2.0", "head_moved_at": self.ws + 2.6 * 86400},
                  self.ws + 2.6 * 86400, "upgrade")
        um.save_state(st)
        self.check()
        self.day(3, OLD[1:])
        self.assertEqual([f["sig"] for f in self.open_issues()], ["marker:sp"])

    def test_unrelated_reworded_line_does_not_make_a_quiet_run_normal(self):
        for quiet in (["No new songs to process."], []):
            self.tearDown()
            self.setUp()
            self.repo.commit(self.ws - 5 * 86400, "demo 1.0.1: reword", {
                POST: V1.replace("Playlist link: https://example.invalid/p", "Open the playlist here")})
            self.h.run("sp", self.ws - 3600, quiet, silent=not quiet)
            self.arm()
            self.h.run("sp", self.ws + 86400, ["No new songs to process."])
            self.h.flush()
            self.check()
            self.assertIsNone(self.note(), quiet)

    def test_redesign_after_one_odd_run_is_accepted(self):
        self.arm()
        self.day(1, OLD)
        self.assertIn("usual line missing", self.day(2, OLD[1:]))
        self.update(2.5)
        self.day(3, NEW)
        self.assertEqual(self.open_issues(), [])
        self.assertTrue(self.note()["proven"])

    def test_recheck_lets_healthy_runs_reset_the_memory(self):
        self.arm()
        self.day(1, OLD[1:])
        self.day(2, OLD)
        self.update(2.5, "demo 1.0.1: tweak", {POST: V1 + "LIMIT = 5\n"})
        self.h.run("sp", self.ws + 3 * 86400, OLD[1:])
        self.h.flush()
        self.check(dict(self.cfg, code_repo=""))
        st = um.load_state()
        for f in st["watch"]["findings"].values():
            f.pop("judged", None)
        st["watch"].pop("ref", None)
        um.save_state(st)
        self.check()
        self.assertEqual(self.open_issues(), [])

    def test_deliberately_slower_job_stays_accepted(self):
        self.arm()
        self.day(1, OLD, dur=10.0)
        self.update(1.5, "demo 1.1.0: more work", {POST: V1 + "LIMIT = 5\n"})
        self.assertNotIn("took", self.day(2, OLD, dur=120.0))
        self.assertNotIn("took", self.day(3, OLD, dur=125.0))
        self.assertIn("slower since your update (demo 1.1.0", self.eod())
        self.assertIn("took", self.day(4, OLD, dur=290.0))

    def test_text_does_not_prove_a_slow_run(self):
        self.arm()
        self.update(0.5)                      # no normal run on the new Hermes to time it against
        out = self.day(1, NEW, dur=200.0)
        self.assertIn("took", out)
        self.assertNotIn("usual line missing", out)

    def test_rechecking_open_findings_waits_for_the_repo(self):
        self.arm()
        self.day(1, OLD)
        self.update(1.5)
        self.h.run("sp", self.ws + 2 * 86400, NEW)
        self.h.flush()
        blind = dict(self.cfg, code_repo="")
        self.check(blind)
        st = um.load_state()
        for f in st["watch"]["findings"].values():
            f.pop("judged", None)
        um.save_state(st)
        self.check(blind)
        self.assertNotIn("judged", self.watch()["findings"]["marker:sp"])
        self.check()
        self.assertEqual(self.open_issues(), [])

    def test_skill_paths_built_with_slashes_are_seen(self):
        self.repo.commit(self.ws - 20 * 86400, "demo 1.0.1: nudge", {
            "scripts/nudge.py": 'P = HOME / "skills" / "media" / "demo" / "src" / "post.py"\n'})
        import update_check
        code = update_check.JobCode(self.repo.dir, self.h.dir)
        self.assertIn(POST, code.paths({"script": "nudge.py"}, ("HEAD",)))

    def test_update_check_finding_clears_once_it_works_again(self):
        self.arm()
        import update_check
        real = update_check.JobCode.compare
        update_check.JobCode.compare = lambda *a: 1 / 0
        try:
            self.day(1, OLD)
            self.day(2, NEW)
        finally:
            update_check.JobCode.compare = real
        self.day(3, OLD)
        self.assertNotIn("monitor:update_check", [f["sig"] for f in self.open_issues()])

    def test_broken_check_fails_open_and_says_so_once(self):
        self.arm()
        import update_check
        real = update_check.JobCode.compare
        update_check.JobCode.compare = lambda *a: 1 / 0
        try:
            self.day(1, OLD)
            out = self.day(2, NEW)
            again = self.day(3, NEW)
        finally:
            update_check.JobCode.compare = real
        self.assertIn("usual line missing", out)
        self.assertIn("your updates", out)
        self.assertNotIn("your updates", again)


if __name__ == "__main__":
    unittest.main(verbosity=1)
