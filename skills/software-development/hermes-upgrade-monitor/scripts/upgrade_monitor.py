#!/usr/bin/env python3
"""hermes-upgrade-monitor: post-upgrade watch for the Hermes agent on this Pi.

After every Hermes core version change it watches the cron jobs, the Hermes logs, the user
services and gateway performance until every job that runs at least weekly has had a clean run
(8 days at most), then pauses itself. Zero LLM tokens.

Subcommands (details in ../SKILL.md):
  sentinel   user crontab, every 15 min, OUTSIDE Hermes: detect a version change and arm the
             watch, sample gateway metrics (the baseline for the next upgrade), watchdog the
             cron scheduler and the hourly check while armed, keep both jobs' paused state in
             line with the watch.
  check      Hermes no-agent cron job, hourly at :00: evaluate; print alerts, or nothing.
  eod        Hermes no-agent cron job, 23:30: post the day's summary (embed) while armed.
  status     show the watch state.
  arm        start a watch by hand (--test sends every post to the playground channel).
  disarm     stop the watch and pause the jobs.
  simulate   dry-run a watch that started at --since against live data (read-only).
  install    create the two cron jobs (paused) and the crontab line if missing.

Stdlib only (PyYAML optional, for the config diff). Runs on /usr/bin/python3 (3.11) and on
Hermes' managed 3.14.
"""
from __future__ import annotations

import argparse
import ast
import copy
import fcntl
import glob
import hashlib
import json
import os
import re
import sqlite3
import statistics
import subprocess
import sys
import time
import traceback
import urllib.error
import urllib.request
from collections import Counter
from datetime import datetime, timezone

VERSION = "1.2.0"
SKILL_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CONFIG_FILE = os.path.join(SKILL_DIR, "config.json")


def set_home(hermes_home):
    """Point every path at a Hermes home (tests use a temp dir)."""
    g = globals()
    g["H"] = hermes_home
    g["STATE_DIR"] = os.path.join(hermes_home, "upgrade-monitor")
    g["STATE_FILE"] = os.path.join(g["STATE_DIR"], "state.json")
    g["BASELINE_FILE"] = os.path.join(g["STATE_DIR"], "baseline.json")
    g["SAMPLES_FILE"] = os.path.join(g["STATE_DIR"], "samples.jsonl")
    g["CONFIG_SNAPSHOT"] = os.path.join(g["STATE_DIR"], "config_snapshot.json")
    g["LOCK_FILE"] = os.path.join(g["STATE_DIR"], ".lock")
    g["LOG_FILE"] = os.path.join(g["STATE_DIR"], "monitor.log")
    g["JOBS_FILE"] = os.path.join(hermes_home, "cron", "jobs.json")
    g["EXEC_DB"] = os.path.join(hermes_home, "cron", "executions.db")
    g["OUTPUT_DIR"] = os.path.join(hermes_home, "cron", "output")
    g["TICKER_FILE"] = os.path.join(hermes_home, "cron", "ticker_heartbeat")
    g["ERRORS_LOG"] = os.path.join(hermes_home, "logs", "errors.log")


set_home(os.path.expanduser("~/.hermes"))

SEV_RANK = {"info": 0, "amber": 1, "red": 2}
EMOJI = {"red": "🔴", "amber": "🟡", "info": "ℹ️"}
COLORS = {"green": 0x2ECC71, "amber": 0xF1C40F, "red": 0xE74C3C, "blue": 0x3498DB}
# Run-level finding kinds. The first seven mean "this run did not do its job" (a silent or
# loud failure) and keep the job from counting as covered; slow/late are performance only.
EVENT_KINDS = ("fail", "missed", "delivery", "silent", "short", "marker", "newerr", "slow", "late")
FAILURE_KINDS = ("fail", "missed", "delivery", "silent", "short", "marker", "newerr")
# What Ham's own update to a job can account for (see update_check.py), and what rules that out.
SHAPE_KINDS = ("marker", "short", "silent")
EXPLAINABLE_KINDS = SHAPE_KINDS + ("slow",)
BLOCKER_KINDS = ("fail", "missed", "delivery", "newerr")
KIND_WORDS = {"fail": "failed", "missed": "skipped", "delivery": "not delivered",
              "silent": "posted nothing", "short": "short output", "marker": "usual line missing",
              "newerr": "new error output", "slow": "slow", "late": "late start"}

DEFAULT_CONFIG = {
    "alert_channel": "1499972245437550602",
    "test_channel": "1501742338639401071",
    "check_script": "upgrade_monitor_check.py",
    "eod_script": "upgrade_monitor_eod.py",
    "check_name": "Post-upgrade monitor (hourly)",
    "eod_name": "Post-upgrade monitor (23:30 summary)",
    "check_schedule": "0 * * * *",
    "eod_schedule": "30 23 * * *",
    "eod_window": ["23:15", "23:59"],
    "sentinel_cron": "7-59/15 * * * *",
    "job_interpreter": "/usr/bin/python3",
    "hermes_bin": "~/.local/bin/hermes",
    "hermes_repo": "~/.hermes/hermes-agent",
    "code_repo": "~/hermes-skills-repo",
    "gateway_unit": "hermes-gateway",
    "units": ["hermes-gateway", "spotify-sampler", "restartgw-bot"],
    "cap_days": 8,
    "baseline_days": 14,
    "settle_minutes": 3,
    "pending_alert_minutes": 90,
    "script_timeout_s": 600,
    "thresholds": {
        "min_baseline_runs": 5,
        "usual_line_share": 0.95,
        "silent_rate_max": 0.1,
        "size_ratio_of_p10": 0.5,
        "size_min_median": 300,
        "duration_ratio": 2.0,
        "duration_min_extra_s": 30,
        "delay_alert_s": 180,
        "overdue_grace_s": 600,
        "stuck_extra_s": 300,
        "log_rate_ratio": 3.0,
        "log_rate_min": 3,
        "rss_ratio": 1.3,
        "rss_min_extra_mb": 100,
        "rss_min_uptime_h": 1.0,
        "rss_slope_mb_h": 8.0,
        "rss_slope_min_growth_mb": 50,
        "rss_slope_window_h": 6.0,
        "cpu_pct": 6.0,
        "cpu_ratio": 3.0,
        "disk_amber_gb": 2.0,
        "disk_red_gb": 1.0,
        "mem_amber_mb": 600,
        "tokens_ratio": 3.0,
        "tokens_floor": 150000,
        "cost_floor_usd": 0.10,
        "ticker_stale_s": 600,
        "monitor_overdue_min": 75,
        "max_alert_lines": 10,
    },
    "error_line_regex": (r"(Traceback \(most recent|\b[A-Z]\w*Error\b|\bError:|\bERROR\b|\bException\b"
                         r"|\bfailed:|\bfailed to\b|\bFAILED\b|✗|❌|exit code|timed out|[Uu]nreachable"
                         r"|[Rr]efused|[Dd]enied|Errno)"),
    # A "usual completion line" must look like a status line, not content that varies (weather, traffic).
    "marker_regex": (r"(?i)\b(complete|completed|done|finished|success|successfully|sent|posted|recorded|saved"
                     r"|updated|delivered|wrote|written|uploaded|synced)\b"),
    "smoke": {"extra_paths": ["~/.hermes/hermes-agent"], "ignore_modules": []},
    "job_overrides": {},
    "rss_reference_seed": {},
}


# ---------------------------------------------------------------- small helpers

def load_config():
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    try:
        with open(CONFIG_FILE, encoding="utf-8") as f:
            user = json.load(f)
    except FileNotFoundError:
        user = {}
    for k, v in user.items():
        if k.startswith("_"):
            continue
        if isinstance(v, dict) and isinstance(cfg.get(k), dict):
            merged = dict(cfg[k])
            merged.update(v)
            cfg[k] = merged
        else:
            cfg[k] = v
    return cfg


def log(msg):
    try:
        os.makedirs(STATE_DIR, exist_ok=True)
        if os.path.exists(LOG_FILE) and os.path.getsize(LOG_FILE) > 1000000:
            with open(LOG_FILE, "rb") as f:
                f.seek(-200000, 2)
                tail = f.read()
            with open(LOG_FILE, "wb") as f:
                f.write(tail)
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write("%s %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg))
    except OSError:
        pass


def parse_ts(v):
    """ISO-8601 string / epoch number -> epoch float (None if unparseable)."""
    if v is None or v == "":
        return None
    if isinstance(v, (int, float)):
        return float(v)
    s = str(v).strip()
    try:
        return float(s)
    except ValueError:
        pass
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def hhmm(ts):
    return time.strftime("%H:%M", time.localtime(ts)) if ts else "?"


def dshort(ts):
    return time.strftime("%a %m-%d %H:%M", time.localtime(ts)) if ts else "?"


def day_str(ts):
    return time.strftime("%Y-%m-%d", time.localtime(ts))


def local_midnight(ts):
    lt = time.localtime(ts)
    return time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 0, 0, 0, 0, 0, -1))


def iso_local(ts):
    return datetime.fromtimestamp(ts).astimezone().isoformat(timespec="seconds")


def iso_utc(ts):
    return datetime.fromtimestamp(ts, timezone.utc).isoformat(timespec="seconds")


def fmt_dur(s):
    if s is None:
        return "?"
    s = abs(s)
    if s < 90:
        return "%.0f s" % s
    if s < 5400:
        return "%.0f min" % (s / 60)
    if s < 172800:
        return "%.1f h" % (s / 3600)
    return "%.1f days" % (s / 86400)


def fmt_num(n):
    n = n or 0
    if n >= 1000000:
        return "%.1fM" % (n / 1e6)
    if n >= 1000:
        return "%.0fk" % (n / 1e3)
    return str(int(n))


def median(vals):
    vals = [v for v in vals if v is not None]
    return statistics.median(vals) if vals else None


def percentile(vals, q):
    s = sorted(v for v in vals if v is not None)
    if not s:
        return None
    k = (len(s) - 1) * q
    lo = int(k)
    hi = min(lo + 1, len(s) - 1)
    return s[lo] + (s[hi] - s[lo]) * (k - lo)


_TS_PREFIX = re.compile(r"^\[?\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}(:\d{2})?[^\]\s]*( [A-Z]{2,5})?\]?\s*")
_UUID = re.compile(r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b")
_HEXADDR = re.compile(r"\b0x[0-9a-fA-F]+\b")
_HEXISH = re.compile(r"\b(?=[0-9a-fA-F]*\d)[0-9a-fA-F]{8,}\b")
_DIGITWORD = re.compile(r"\b[A-Za-z_]*\d[\w]*\b")   # any token holding a digit: ids, counts, a1b2c3
_TOKENISH = re.compile(r"[A-Za-z0-9_\-+/=]{28,}")


def norm_line(s):
    """A line with its volatile parts (timestamps, ids, numbers) masked, for comparisons."""
    s = _TS_PREFIX.sub("", s.strip())
    s = _UUID.sub("@", s)
    s = _HEXADDR.sub("@", s)
    s = _HEXISH.sub("@", s)
    s = _DIGITWORD.sub("#", s)
    s = re.sub(r"\s+", " ", s)
    return s[:160]


def norm_body(lines):
    return "\n".join(norm_line(x) for x in lines)[:600]


def redact(s, n=110):
    """Short, token-free excerpt of script/log text that may leave the host."""
    s = _TOKENISH.sub("…", re.sub(r"\s+", " ", str(s)).strip())
    return s if len(s) <= n else s[:n - 1] + "…"


def run_cmd(argv, timeout=60, env=None, inp=None):
    try:
        p = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, env=env, input=inp)
        return p.returncode, p.stdout, p.stderr
    except (OSError, subprocess.TimeoutExpired) as e:
        return -1, "", "%s: %s" % (e.__class__.__name__, e)


def child_env():
    """Environment for systemctl --user / the hermes CLI / smoke interpreters: user-bus vars set,
    and no PYTHONPATH/PYTHONHOME inherited from a cron-run parent."""
    env = dict(os.environ)
    for k in ("PYTHONPATH", "PYTHONHOME", "PYTHONSTARTUP"):
        env.pop(k, None)
    rt = env.get("XDG_RUNTIME_DIR") or "/run/user/%d" % os.getuid()
    env["XDG_RUNTIME_DIR"] = rt
    env.setdefault("DBUS_SESSION_BUS_ADDRESS", "unix:path=%s/bus" % rt)
    env["PATH"] = env.get("PATH", "") + ":" + os.path.expanduser("~/.local/bin") + ":/usr/local/bin:/usr/bin:/bin"
    env.setdefault("HOME", os.path.expanduser("~"))
    return env


def hermes(cfg, *args, **kw):
    exe = os.path.expanduser(cfg["hermes_bin"])
    if not os.path.exists(exe):
        exe = os.path.join(os.path.expanduser(cfg["hermes_repo"]), "venv", "bin", "hermes")
    return run_cmd([exe] + list(args), timeout=kw.get("timeout", 150), env=child_env())


def load_json(path, default, own=False):
    """Read JSON. A corrupt file is set aside only if it is ours (own=True); Hermes' files
    (jobs.json, facts.json) are never touched — a half-written read just returns the default."""
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return default
    except (ValueError, UnicodeDecodeError):
        if not own:
            log("could not parse %s (left alone)" % path)
            return default
        bad = "%s.corrupt-%d" % (path, time.time())
        try:
            os.replace(path, bad)
        except OSError:
            pass
        log("corrupt %s moved to %s" % (path, bad))
        return default


def save_json(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, indent=1, sort_keys=True, ensure_ascii=False)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


class StateLock(object):
    """Serialises the sentinel (crontab) and the two cron-job runs."""

    def __init__(self, wait=300):
        self.wait = wait
        self.f = None

    def __enter__(self):
        os.makedirs(STATE_DIR, exist_ok=True)
        self.f = open(LOCK_FILE, "a")
        deadline = time.time() + self.wait
        while True:
            try:
                fcntl.flock(self.f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return self
            except BlockingIOError:
                if time.time() > deadline:
                    raise RuntimeError("upgrade-monitor state lock busy for %d s" % self.wait)
                time.sleep(1)

    def __exit__(self, *exc):
        try:
            fcntl.flock(self.f, fcntl.LOCK_UN)
        finally:
            self.f.close()


def new_state():
    return {"schema": 1, "phase": "idle", "last_seen": None, "pending": None, "watch": None,
            "history": [], "last_watch": None, "sample_last": 0, "plugins_snapshot": None}


def load_state():
    st = new_state()
    st.update(load_json(STATE_FILE, {}, own=True) or {})
    return st


def save_state(st):
    save_json(STATE_FILE, st)


# ---------------------------------------------------------------- Discord

def env_val(name):
    v = os.environ.get(name)
    if v:
        return v.strip()
    try:
        with open(os.path.join(H, ".env"), encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line.startswith(name + "="):
                    return line.split("=", 1)[1].strip().strip('"').strip("'")
    except OSError:
        pass
    return None


def discord_post(channel, content=None, embed=None):
    """One message to a channel via the bot's REST API. Returns (ok, note)."""
    token = env_val("DISCORD_BOT_TOKEN")
    if not token:
        return False, "no DISCORD_BOT_TOKEN"
    payload = {"allowed_mentions": {"parse": []}}
    if content:
        payload["content"] = content[:1990]
    if embed:
        payload["embeds"] = [embed]
    body = json.dumps(payload).encode()
    for attempt in range(3):
        req = urllib.request.Request(
            "https://discord.com/api/v10/channels/%s/messages" % channel, data=body,
            headers={"Authorization": "Bot " + token, "Content-Type": "application/json",
                     "User-Agent": "DiscordBot (hermes-upgrade-monitor, %s)" % VERSION})
        try:
            urllib.request.urlopen(req, timeout=30).read()
            return True, "sent"
        except urllib.error.HTTPError as e:
            if e.code == 429 and attempt < 2:
                try:
                    wait = float(json.loads(e.read() or b"{}").get("retry_after", 2))
                except Exception:
                    wait = 2.0
                time.sleep(min(max(wait, 0.5), 10))
                continue
            if e.code >= 500 and attempt < 2:
                time.sleep(3)
                continue
            return False, "HTTP %s" % e.code
        except Exception as e:
            if attempt < 2:
                time.sleep(3)
                continue
            return False, e.__class__.__name__
    return False, "gave up"


def out_channel(w, cfg):
    return cfg["test_channel"] if (w or {}).get("test") else cfg["alert_channel"]


def field(name, lines, limit=1000):
    out, n = [], 0
    for i, line in enumerate(lines):
        if n + len(line) + 1 > limit - 24:
            out.append("… +%d more" % (len(lines) - i))
            break
        out.append(line)
        n += len(line) + 1
    return {"name": name[:250], "value": ("\n".join(out) or "—")[:1024], "inline": False}


def fit_count(lines, limit=1000):
    """How many of lines field() shows."""
    n = 0
    for i, line in enumerate(lines):
        if n + len(line) + 1 > limit - 24:
            return i
        n += len(line) + 1
    return len(lines)


def budget_fields(fields, total=5200):
    """Keep an embed under Discord's 6000-character total by trimming the longest fields."""
    while sum(len(f["name"]) + len(f["value"]) for f in fields) > total:
        f = max(fields, key=lambda x: len(x["value"]))
        cut = max(80, len(f["value"]) - 200)
        f["value"] = f["value"][:cut].rsplit("\n", 1)[0] + "\n… (trimmed)"
        if len(f["value"]) <= 100 and all(len(x["value"]) <= 100 for x in fields):
            break
    return fields


def embed_to_text(e, limit=1900):
    parts = ["**%s**" % e.get("title", "")]
    if e.get("description"):
        parts.append(e["description"])
    for f in e.get("fields", []):
        parts.append("**%s**\n%s" % (f["name"], f["value"]))
    if e.get("footer"):
        parts.append("_%s_" % e["footer"]["text"])
    t = "\n\n".join(parts)
    return t if len(t) <= limit else t[:limit - 16] + "\n… (truncated)"


def fit_text(lines, limit=1900):
    out, n = [], 0
    for i, line in enumerate(lines):
        if n + len(line) + 1 > limit - 40:
            out.append("… +%d more line(s) — see the 23:30 summary" % (len(lines) - i))
            break
        out.append(line)
        n += len(line) + 1
    return "\n".join(out)


# ---------------------------------------------------------------- Hermes data

def load_jobs():
    for attempt in range(3):
        d = load_json(JOBS_FILE, None)
        if d is not None or not os.path.exists(JOBS_FILE):
            break
        time.sleep(1)   # Hermes may be mid-write
    if d is None:
        return []
    return d.get("jobs", []) if isinstance(d, dict) else (d or [])


def job_enabled(j):
    return bool(j.get("enabled", True)) and j.get("state") != "paused"


def monitor_jobs(jobs, cfg):
    out = {"check": None, "eod": None}
    for j in jobs:
        s = os.path.basename(j.get("script") or "")
        if s == cfg["check_script"]:
            out["check"] = j
        elif s == cfg["eod_script"]:
            out["eod"] = j
    return out


def monitor_ids(jobs, cfg):
    return {j["id"] for j in monitor_jobs(jobs, cfg).values() if j}


def watched_jobs(jobs, cfg):
    mon = monitor_ids(jobs, cfg)
    return [j for j in jobs if j.get("id") not in mon and job_enabled(j)]


def is_weekly(job):
    """True when the job fires at least once a week (counts toward completing the watch)."""
    sch = job.get("schedule") or {}
    kind = sch.get("kind")
    if kind == "interval":
        return True
    if kind != "cron":
        return False
    f = (sch.get("expr") or "").split()
    return len(f) == 5 and f[2] == "*" and f[3] == "*"


def jname(jmap, jid):
    return (jmap.get(jid) or {}).get("name") or jid


def load_execs():
    if not os.path.exists(EXEC_DB):
        return []
    c = sqlite3.connect("file:%s?mode=ro" % EXEC_DB, uri=True, timeout=20)
    c.row_factory = sqlite3.Row
    try:
        rows = [dict(r) for r in c.execute("select * from executions")]
    finally:
        c.close()
    out = []
    for d in rows:
        e = {"id": d.get("id"), "job": d.get("job_id"), "status": d.get("status"),
             "claimed": parse_ts(d.get("claimed_at")), "started": parse_ts(d.get("started_at")),
             "finished": parse_ts(d.get("finished_at")), "error": d.get("error"),
             "delivery": d.get("delivery_outcome"), "sched": parse_ts(d.get("scheduled_instant"))}
        e["t"] = e["claimed"] or e["started"] or e["sched"] or 0.0
        out.append(e)
    out.sort(key=lambda e: e["t"])
    return out


_OUT_NAME = re.compile(r"(\d{4}-\d{2}-\d{2})_(\d{2})-(\d{2})-(\d{2})\.md$")


def list_outputs(job_id, since=None, until=None):
    d = os.path.join(OUTPUT_DIR, job_id)
    try:
        names = os.listdir(d)
    except OSError:
        return []
    res = []
    for n in names:
        m = _OUT_NAME.search(n)
        if not m:
            continue
        ts = time.mktime(time.strptime("%s %s:%s:%s" % m.groups(), "%Y-%m-%d %H:%M:%S"))
        if (since is not None and ts < since) or (until is not None and ts >= until):
            continue
        res.append((ts, os.path.join(d, n)))
    res.sort()
    return res


def parse_output(path):
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            text = f.read()
    except OSError:
        return None
    lines = text.splitlines()
    try:
        i = lines.index("---")
        header, body = lines[:i], lines[i + 1:]
    except ValueError:
        header, body = lines, []
    status = None
    for line in header:
        m = re.match(r"\*\*Status:\*\*\s*(.+)", line.strip())
        if m:
            status = m.group(1).strip().lower()
    body = [line for line in body if line.strip()]
    return {"silent": bool(status and status.startswith("silent")),
            "failed": bool(status and ("fail" in status or "error" in status)),
            "lines": body, "size": sum(len(line) + 1 for line in body), "status": status}


def find_output(e, outs):
    """The saved output file of execution e (outputs are named by run end time)."""
    start = (e.get("started") or e.get("claimed") or e["t"]) - 5
    end = (e.get("finished") or e["t"]) + 180
    best = None
    for ts, p in outs:
        if start <= ts <= end:
            d = abs(ts - (e.get("finished") or ts))
            if best is None or d < best[0]:
                best = (d, p)
    return best[1] if best else None


# ---------------------------------------------------------------- host / process data

def unit_props(unit):
    rc, out, _ = run_cmd(["systemctl", "--user", "show", unit, "-p", "LoadState", "-p", "ActiveState",
                          "-p", "SubState", "-p", "NRestarts", "-p", "MainPID"], timeout=20, env=child_env())
    if rc != 0:
        return None
    return dict(line.split("=", 1) for line in out.splitlines() if "=" in line)


def _btime():
    with open("/proc/stat") as f:
        for line in f:
            if line.startswith("btime"):
                return float(line.split()[1])
    return 0.0


def proc_stats(pid):
    try:
        with open("/proc/%d/stat" % pid) as f:
            rest = f.read().rsplit(")", 1)[1].split()
        clk = os.sysconf("SC_CLK_TCK")
        ticks = int(rest[11]) + int(rest[12])
        start = _btime() + int(rest[19]) / float(clk)
        with open("/proc/%d/status" % pid) as f:
            status = f.read()
        rss = re.search(r"VmRSS:\s+(\d+)", status)
        thr = re.search(r"Threads:\s+(\d+)", status)
        fds = len(os.listdir("/proc/%d/fd" % pid))
        return {"rss_mb": round(int(rss.group(1)) / 1024.0, 1) if rss else None,
                "threads": int(thr.group(1)) if thr else None, "fds": fds, "ticks": ticks,
                "clk": clk, "start": start, "up_h": (time.time() - start) / 3600.0}
    except (OSError, ValueError, IndexError, AttributeError):
        return None


def find_pid(pattern):
    rx = re.compile(pattern)
    for d in glob.glob("/proc/[0-9]*"):
        try:
            with open(d + "/cmdline", "rb") as f:
                cmd = f.read().replace(b"\0", b" ").decode("utf-8", "replace")
        except OSError:
            continue
        if rx.search(cmd) and "upgrade_monitor" not in cmd:
            return int(os.path.basename(d))
    return 0


def gateway_info(cfg):
    p = unit_props(cfg["gateway_unit"]) or {}
    pid_s = p.get("MainPID") or "0"
    pid = int(pid_s) if pid_s.isdigit() else 0
    if not pid:
        pid = find_pid(r"hermes\S* .*gateway run|gateway run.*hermes")
    info = {"pid": pid, "active": (p.get("ActiveState") == "active") if p else bool(pid),
            "unit_state": p.get("ActiveState")}
    if pid:
        ps = proc_stats(pid)
        if ps:
            info.update(ps)
    return info


_UPDATER_ARGS = re.compile(r"""['"]update['"]\s*,\s*['"]--""")


def is_update_cmdline(argv):
    """argv (list) of a running `hermes update`: the CLI (`hermes ... update ...` as its own
    argument) or the detached updater (`python3 -I -c ... 'update','--yes'`). Not a process whose
    inline code merely mentions the word (the gateway is started as `python -c <code>`)."""
    joined = " ".join(argv)
    if "upgrade_monitor" in joined or "hermes" not in joined:
        return False
    if "update" in argv[1:] and any("hermes" in os.path.basename(x) for x in argv[:3]):
        return True
    return any(_UPDATER_ARGS.search(x) for x in argv)


def update_running(skip_pids=()):
    for d in glob.glob("/proc/[0-9]*"):
        if int(os.path.basename(d)) in skip_pids:
            continue
        try:
            with open(d + "/cmdline", "rb") as f:
                argv = [x.decode("utf-8", "replace") for x in f.read().split(b"\0") if x]
        except OSError:
            continue
        if argv and is_update_cmdline(argv):
            return True
    return False


def update_markers():
    cands = [os.path.join(H, "fleet_restart_pending")] + glob.glob(
        os.path.join(H, "installs", "*", "source-completion-pending"))
    return [p for p in cands if os.path.exists(p)]


def disk_free_gb():
    try:
        s = os.statvfs(H)
        return round(s.f_bavail * s.f_frsize / float(1024 ** 3), 2)
    except OSError:
        return None


def mem_available_mb():
    try:
        with open("/proc/meminfo") as f:
            for line in f:
                if line.startswith("MemAvailable:"):
                    return int(line.split()[1]) // 1024
    except OSError:
        pass
    return None


def read_ticker():
    try:
        with open(TICKER_FILE) as f:
            return float(f.read().split()[0])
    except (OSError, ValueError, IndexError):
        return None


def git(repo, *args):
    rc, out, _ = run_cmd(["git", "-C", repo] + list(args), timeout=20, env=child_env())
    return out.strip() if rc == 0 else None


def read_version(cfg):
    """Installed Hermes core: commit, version label and when HEAD last moved."""
    repo = os.path.expanduser(cfg["hermes_repo"])
    commit = git(repo, "rev-parse", "HEAD")
    if not commit:
        return None
    ver = git(repo, "describe", "--tags", "--match", "v[0-9]*", "HEAD") or commit[:10]
    moved = None
    m = re.search(r"\{(\d+)\}", git(repo, "reflog", "-1", "--date=unix", "--format=%gd") or "")
    if m:
        moved = float(m.group(1))
    if moved is None:
        try:
            moved = os.path.getmtime(os.path.join(repo, ".git", "HEAD"))
        except OSError:
            moved = None
    return {"commit": commit, "version": ver, "head_moved_at": moved}


def plugin_versions():
    out = {}
    for p in glob.glob(os.path.join(H, "plugins", "*", "plugin.yaml")):
        try:
            with open(p, encoding="utf-8") as f:
                txt = f.read()
        except OSError:
            continue
        m = re.search(r"(?m)^version:\s*['\"]?([^'\"\s]+)", txt)
        out[os.path.basename(os.path.dirname(p))] = m.group(1) if m else "?"
    return out


_SECRETISH = re.compile(r"(?i)(pass|secret|token|api_?key|hash|cookie|credential|auth)")


def _flatten(d, prefix=""):
    out = {}
    for k, v in d.items():
        kk = "%s.%s" % (prefix, k) if prefix else str(k)
        if isinstance(v, dict) and v:
            out.update(_flatten(v, kk))
        else:
            out[kk] = v
    return out


def config_flat():
    """config.yaml flattened to dotted keys; values of secret-looking keys are hashed."""
    try:
        import yaml
    except Exception:
        return None
    try:
        with open(os.path.join(H, "config.yaml"), encoding="utf-8") as f:
            d = yaml.safe_load(f) or {}
    except Exception:
        return None
    if not isinstance(d, dict):
        return None
    flat = {}
    for k, v in _flatten(d).items():
        s = json.dumps(v, sort_keys=True, default=str)
        if _SECRETISH.search(k.split(".")[-1]):
            s = "sha:" + hashlib.sha256(s.encode()).hexdigest()[:10]
        flat[k] = s
    return flat


def _short(v, n=40):
    return v if len(v) <= n else v[:n - 1] + "…"


def config_diff(old, new):
    if old is None or new is None:
        return []
    out = []
    for k in sorted(set(old) | set(new)):
        a, b = old.get(k), new.get(k)
        if a == b:
            continue
        if a is None:
            out.append("config %s added (%s)" % (k, _short(b)))
        elif b is None:
            out.append("config %s removed" % k)
        else:
            out.append("config %s %s → %s" % (k, _short(a), _short(b)))
    return out


def plugin_diff(old, new):
    if old is None:
        return []
    out = []
    for k in sorted(set(old) | set(new)):
        if k not in old:
            out.append("plugin %s installed (%s)" % (k, new[k]))
        elif k not in new:
            out.append("plugin %s removed" % k)
        elif old[k] != new[k]:
            out.append("plugin %s %s → %s" % (k, old[k], new[k]))
    return out


# ---------------------------------------------------------------- samples (sentinel)

def load_samples():
    out = []
    try:
        with open(SAMPLES_FILE, encoding="utf-8") as f:
            for line in f:
                try:
                    out.append(json.loads(line))
                except ValueError:
                    continue
    except OSError:
        pass
    return out


def maybe_sample(st, cfg, cur, now, force=False):
    busy = st.get("phase") == "armed" or bool(st.get("pending"))
    if not force and not busy and now - (st.get("sample_last") or 0) < 55 * 60:
        return
    gw = gateway_info(cfg)
    s = {"t": round(now), "v": (cur or {}).get("version"), "c": ((cur or {}).get("commit") or "")[:12],
         "pid": gw.get("pid"), "active": gw.get("active")}
    for k_out, k_in in (("up_h", "up_h"), ("rss", "rss_mb"), ("thr", "threads"), ("fds", "fds"),
                        ("ticks", "ticks"), ("clk", "clk")):
        if gw.get(k_in) is not None:
            s[k_out] = round(gw[k_in], 3) if isinstance(gw[k_in], float) else gw[k_in]
    s["mem"] = mem_available_mb()
    s["disk"] = disk_free_gb()
    os.makedirs(STATE_DIR, exist_ok=True)
    with open(SAMPLES_FILE, "a", encoding="utf-8") as f:
        f.write(json.dumps(s) + "\n")
    os.chmod(SAMPLES_FILE, 0o600)
    st["sample_last"] = now
    if os.path.getsize(SAMPLES_FILE) > 3000000:
        keep = [x for x in load_samples() if x.get("t", 0) > now - 60 * 86400]
        with open(SAMPLES_FILE + ".tmp", "w", encoding="utf-8") as f:
            f.write("".join(json.dumps(x) + "\n" for x in keep))
        os.replace(SAMPLES_FILE + ".tmp", SAMPLES_FILE)


def rss_reference(cfg, from_version, from_commit):
    """RSS-vs-uptime points (hours, MB) of the version before the upgrade: sentinel samples of
    that commit, plus seeded points from config for uptimes the samples don't cover."""
    buckets = {}
    c12 = (from_commit or "")[:12]
    for s in load_samples():
        if c12 and s.get("c") == c12 and s.get("rss") and s.get("up_h") is not None:
            u = float(s["up_h"])
            b = round(u * 4) / 4.0 if u < 2 else (float(round(u)) if u < 48 else float(round(u / 6) * 6))
            buckets.setdefault(b, []).append(float(s["rss"]))
    ref = [[b, round(statistics.median(v), 1)] for b, v in buckets.items()]
    for u, r in (cfg.get("rss_reference_seed") or {}).get(from_version or "", []):
        if not any(abs(u - b) <= max(0.25, 0.1 * u) for b, _ in ref):
            ref.append([float(u), float(r)])
    ref.sort()
    return ref


def ref_at(ref, u):
    if not ref or u is None:
        return None
    if u <= ref[0][0]:
        return ref[0][1]
    for (u0, r0), (u1, r1) in zip(ref, ref[1:]):
        if u0 <= u <= u1:
            return r0 + (r1 - r0) * (u - u0) / ((u1 - u0) or 1.0)
    return ref[-1][1]


def _cpu_pairs(samples):
    out = []
    for a, b in zip(samples, samples[1:]):
        if (a.get("pid") and a.get("pid") == b.get("pid") and a.get("ticks") is not None
                and b.get("ticks") is not None and b["t"] - a["t"] >= 300):
            out.append((b["t"], 100.0 * (b["ticks"] - a["ticks"]) / float(b.get("clk") or 100) / (b["t"] - a["t"])))
    return out


def cpu_baseline(from_commit):
    c12 = (from_commit or "")[:12]
    vals = [v for _, v in _cpu_pairs([s for s in load_samples() if s.get("c") == c12])]
    return round(statistics.median(vals), 2) if len(vals) >= 3 else None


def cpu_recent(gw, now, hours=2.0):
    pts = [s for s in load_samples() if s.get("pid") == gw.get("pid") and s.get("t", 0) >= now - hours * 3600]
    if gw.get("ticks") is not None:
        pts.append({"t": now, "pid": gw["pid"], "ticks": gw["ticks"], "clk": gw.get("clk")})
    if len(pts) < 2 or pts[-1]["t"] - pts[0]["t"] < 3000:
        return None
    a, b = pts[0], pts[-1]
    if a.get("ticks") is None:
        return None
    return round(100.0 * (b["ticks"] - a["ticks"]) / float(b.get("clk") or 100) / (b["t"] - a["t"]), 2)


def rss_slope(gw, cfg, now):
    th = cfg["thresholds"]
    win = th["rss_slope_window_h"]
    pts = [(s["t"], s["rss"]) for s in load_samples()
           if s.get("pid") == gw.get("pid") and s.get("rss") and (s.get("up_h") or 0) >= 1
           and s.get("t", 0) >= now - win * 3600]
    if gw.get("rss_mb") and (gw.get("up_h") or 0) >= 1:
        pts.append((now, gw["rss_mb"]))
    if len(pts) < 4 or pts[-1][0] - pts[0][0] < 0.8 * win * 3600:
        return None
    xs = [(t - pts[0][0]) / 3600.0 for t, _ in pts]
    ys = [r for _, r in pts]
    mx, my = sum(xs) / len(xs), sum(ys) / len(ys)
    den = sum((x - mx) ** 2 for x in xs) or 1.0
    slope = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / den
    return [round(slope, 2), round(ys[-1] - ys[0], 1), round(xs[-1], 1)]


# ---------------------------------------------------------------- logs & tokens

_LOG_RX = re.compile(r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}),(\d{1,3}) (ERROR|CRITICAL|WARNING) (\S+?):? (.*)$")


def iter_log_events():
    try:
        f = open(ERRORS_LOG, encoding="utf-8", errors="replace")
    except OSError:
        return
    with f:
        for line in f:
            m = _LOG_RX.match(line)
            if not m:
                continue
            try:
                ts = time.mktime(time.strptime(m.group(1), "%Y-%m-%d %H:%M:%S")) + int(m.group(2)) / 1000.0
            except ValueError:
                continue
            yield ts, m.group(3), m.group(4), m.group(5).rstrip()


def log_sig(logger, msg):
    return "%s: %s" % (logger, norm_line(msg)[:120])


def sig_key(s):
    return hashlib.sha1(s.encode("utf-8")).hexdigest()[:10]


def log_baseline(lo, ws):
    sigs, earliest = {}, None
    for ts, lvl, lg, msg in iter_log_events():
        earliest = ts if earliest is None else min(earliest, ts)
        if lo <= ts < ws:
            s = log_sig(lg, msg)
            d = sigs.setdefault(sig_key(s), {"sig": s, "level": lvl, "n": 0})
            d["n"] += 1
    start = max(lo, earliest if earliest is not None else lo)
    return {"span_days": max(1.0, (ws - start) / 86400.0), "sigs": sigs}


def state_dbs():
    cands = [os.path.join(H, "state.db")] + sorted(glob.glob(os.path.join(H, "profiles", "*", "state.db")))
    return [p for p in cands if os.path.exists(p)]


def token_days(lo, hi):
    """{local date: [tokens, usd, sessions]} of agent sessions started in [lo, hi)."""
    per = {}
    for p in state_dbs():
        try:
            c = sqlite3.connect("file:%s?mode=ro" % p, uri=True, timeout=10)
            try:
                cols = {r[1] for r in c.execute("pragma table_info(sessions)")}
                if not {"started_at", "input_tokens", "output_tokens"} <= cols:
                    continue
                cost = "coalesce(estimated_cost_usd,0)" if "estimated_cost_usd" in cols else "0"
                rows = c.execute("select started_at, coalesce(input_tokens,0)+coalesce(output_tokens,0), %s "
                                 "from sessions" % cost).fetchall()
            finally:
                c.close()
        except sqlite3.Error:
            continue
        for started, tok, usd in rows:
            ts = parse_ts(started)
            if ts is None or ts < lo or ts >= hi:
                continue
            a = per.setdefault(day_str(ts), [0, 0.0, 0])
            a[0] += int(tok or 0)
            a[1] += float(usd or 0)
            a[2] += 1
    return per


def token_baseline(lo, ws, days):
    per = token_days(lo, ws)
    return {"days": days, "tok_mean": sum(v[0] for v in per.values()) / float(days),
            "usd_mean": sum(v[1] for v in per.values()) / float(days),
            "sessions_mean": sum(v[2] for v in per.values()) / float(days)}


# ---------------------------------------------------------------- baseline

def job_baseline(execs, outs, cfg):
    th = cfg["thresholds"]
    done = [e for e in execs if e["status"] == "completed" and e.get("started") and e.get("finished")]
    durs = [e["finished"] - e["started"] for e in done]
    delays = [e["started"] - e["sched"] for e in done if e.get("sched")]
    nons = [o for o in outs if not o["silent"] and not o["failed"]]
    sizes = [o["size"] for o in nons]
    markers = []
    if len(nons) >= th["min_baseline_runs"]:
        cnt = Counter()
        for o in nons:
            cnt.update(set(norm_line(line) for line in o["lines"]))
        need = th["usual_line_share"] * len(nons)
        mrx = re.compile(cfg["marker_regex"])
        usual = set(k for k, v in cnt.items() if v >= need and len(k) >= 6 and mrx.search(k))
        seen = []
        for line in nons[-1]["lines"]:
            n = norm_line(line)
            if n in usual and n not in seen:
                seen.append(n)
        markers = seen[-2:]
    msz = median(sizes)
    # Whole outputs that were already short before the upgrade ("No new receipts to process.")
    # are known states, not a sign of a broken run.
    short_bodies = sorted(set(norm_body(o["lines"]) for o in nons if msz and o["size"] < 0.6 * msz))[:50]
    rx = re.compile(cfg["error_line_regex"])
    errs = set()
    for o in outs:
        for line in o["lines"]:
            if rx.search(line):
                errs.add(norm_line(line))
    return {"runs": len(execs), "done": len(done),
            "fails": sum(1 for e in execs if e["status"] in ("failed", "unknown", "cancelled")),
            "dur_med": median(durs), "dur_p95": percentile(durs, 0.95),
            "delay_med": median(delays), "delay_p95": percentile(delays, 0.95),
            "outs": len(outs), "silent_rate": (sum(1 for o in outs if o["silent"]) / float(len(outs))) if outs else None,
            "size_med": median(sizes), "size_p10": percentile(sizes, 0.10),
            "markers": markers, "err_lines": sorted(errs)[:500], "short_bodies": short_bodies}


def build_baseline(cfg, ws, from_version, from_commit):
    days = cfg["baseline_days"]
    lo = ws - days * 86400
    jobs = load_jobs()
    mon = monitor_ids(jobs, cfg)
    by_job = {}
    for e in load_execs():
        if lo <= e["t"] < ws and e["job"] not in mon:
            by_job.setdefault(e["job"], []).append(e)
    jb = {}
    for j in jobs:
        jid = j.get("id")
        if not jid or jid in mon:
            continue
        outs = [parse_output(p) for _, p in list_outputs(jid, lo, ws)]
        jb[jid] = job_baseline(by_job.get(jid, []), [o for o in outs if o], cfg)
    return {"built_at": time.time(), "watch_start": ws, "from_version": from_version,
            "from_commit": from_commit, "window_days": days, "jobs": jb, "logs": log_baseline(lo, ws),
            "tokens": token_baseline(lo, ws, days), "rss_ref": rss_reference(cfg, from_version, from_commit),
            "cpu_med": cpu_baseline(from_commit)}


# ---------------------------------------------------------------- findings

def upsert(w, sig, sev, kind, title, now, job=None):
    f = w["findings"].get(sig)
    if f is None or f.get("resolved_at"):
        f = {"sig": sig, "kind": kind, "job": job, "first_seen": now, "count": 0, "alerted_sev": None,
             "alerted_at": None, "alerted_count": 0, "reopened": f is not None, "sev": sev}
        w["findings"][sig] = f
    if SEV_RANK[sev] > SEV_RANK[f.get("sev", "info")]:
        f["sev"] = sev
    f["title"] = title
    f["last_seen"] = now
    f["resolved_at"] = None
    f["count"] = f.get("count", 0) + 1
    return f


def resolve(w, sig, now):
    f = w["findings"].get(sig)
    if f and not f.get("resolved_at"):
        f["resolved_at"] = now


def needs_alert(f):
    if f.get("sev") not in ("amber", "red"):
        return False
    if f.get("resolved_at"):
        # cleared before any check reported it (e.g. a failure, then a clean run 15 min later)
        return f.get("alerted_sev") is None
    if f.get("alerted_sev") is None:
        return True
    if SEV_RANK[f["sev"]] > SEV_RANK[f["alerted_sev"]]:
        return True
    return f.get("kind") == "svc_restart" and f.get("count", 0) >= f.get("alerted_count", 0) + 3


def pending_alerts(w):
    al = [f for f in w["findings"].values() if needs_alert(f)]
    al.sort(key=lambda f: (-SEV_RANK[f["sev"]], f.get("first_seen") or 0))
    return al


def mark_alerted(alerts, now, w=None):
    for f in alerts:
        f["alerted_sev"] = f["sev"]
        f["alerted_at"] = now
        f["alerted_count"] = f.get("count", 0)
        if w is not None and f.get("kind") == "newerr" and f.get("job"):
            lines = (w.get("pending_err") or {}).pop(f["job"], [])
            if lines:
                le = w.setdefault("learned_err", {})
                le[f["job"]] = sorted(set(le.get(f["job"], [])) | set(lines))[:300]


# ---------------------------------------------------------------- run evaluation

def eval_run(e, bl, out, cfg, name, skip=()):
    """Findings for one finished execution: [(kind, severity, title)], plus its duration."""
    th = cfg["thresholds"]
    bl = bl or {}
    res = []
    when = hhmm(e.get("sched") or e.get("started") or e["t"])
    st = e.get("status")
    err = (e.get("error") or "").strip()
    if st in ("failed", "unknown", "cancelled") or (st == "completed" and err):
        head = err.splitlines()[0] if err else st
        verb = "was cancelled" if st == "cancelled" else ("ended in an unknown state" if st == "unknown" else "failed")
        res.append(("fail", "red", "%s: the %s run %s (%s)" % (name, when, verb, redact(head, 70))))
    elif st == "missed":
        res.append(("missed", "amber", "%s: the %s run was skipped (booked as missed)" % (name, when)))
    if e.get("delivery") in ("failed", "unknown"):
        res.append(("delivery", "red", "%s: the %s result may not have reached Discord (delivery %s)" % (name, when, e["delivery"])))
    if st == "completed" and not err and out is not None and not out["failed"]:
        enough = (bl.get("outs") or 0) >= th["min_baseline_runs"]
        if out["silent"]:
            if enough and bl.get("silent_rate") is not None and bl["silent_rate"] <= th["silent_rate_max"]:
                res.append(("silent", "amber", "%s: ran at %s but posted nothing (it posts on %d%% of runs)"
                            % (name, when, round(100 * (1 - bl["silent_rate"])))))
        else:
            p10, msz = bl.get("size_p10"), bl.get("size_med")
            if (enough and p10 and msz and msz >= th["size_min_median"] and out["size"] < th["size_ratio_of_p10"] * p10
                    and norm_body(out["lines"]) not in set(bl.get("short_bodies") or [])):
                res.append(("short", "amber", "%s: output at %s much shorter than usual (%d chars; usually %d+)"
                            % (name, when, out["size"], int(p10))))
            norm = set(norm_line(line) for line in out["lines"])
            missing = [m for m in (bl.get("markers") or []) if m not in norm]
            if missing:
                res.append(("marker", "amber", "%s: usual line missing from the %s output: “%s”"
                            % (name, when, redact(missing[-1], 80))))
            rx = re.compile(cfg["error_line_regex"])
            known = set(bl.get("err_lines") or [])
            new, new_norm = [], set()
            for line in out["lines"]:
                n = norm_line(line)
                if rx.search(line) and n not in known and n not in new_norm:
                    new.append(line)
                    new_norm.add(n)
            if new:
                more = " (+%d more)" % (len(new) - 1) if len(new) > 1 else ""
                res.append(("newerr", "amber", "%s: new error-looking output at %s: “%s”%s"
                            % (name, when, redact(new[0], 100), more)))
    dur = (e["finished"] - e["started"]) if (e.get("finished") and e.get("started")) else None
    med, p95 = bl.get("dur_med"), bl.get("dur_p95")
    if st == "completed" and dur is not None and med and (bl.get("done") or 0) >= th["min_baseline_runs"]:
        limit = max(th["duration_ratio"] * med, 1.5 * (p95 or med))
        if dur > limit and dur - med > th["duration_min_extra_s"]:
            res.append(("slow", "amber", "%s: the %s run took %s (usually %s, %.1f×)"
                        % (name, when, fmt_dur(dur), fmt_dur(med), dur / med)))
    if e.get("started") and e.get("sched"):
        delay = e["started"] - e["sched"]
        if delay > th["delay_alert_s"] and delay > (bl.get("delay_p95") or 0) + 60:
            res.append(("late", "amber", "%s: started %s after its %s slot" % (name, fmt_dur(delay), when)))
    return [r for r in res if r[0] not in skip], dur


# ---------------------------------------------------------------- Ham's own updates

def job_ref(w, bl, jid):
    """A job's baseline, with the error lines learned since."""
    jb = ((bl or {}).get("jobs") or {}).get(jid)
    learned = (w.get("learned_err") or {}).get(jid)
    if learned:
        jb = dict(jb or {}, err_lines=list((jb or {}).get("err_lines") or []) + learned)
    return jb


def job_skip(cfg, jid):
    return ((cfg.get("job_overrides") or {}).get(jid) or {}).get("skip", [])


def run_record(start, out, dur, post):
    """What a later run is compared with."""
    return {"t": start, "lines": [x[:300] for x in out["lines"][-200:]], "size": out["size"],
            "silent": out["silent"], "dur": dur, "post": post}


def output_of(e, jid, since):
    p = find_output(e, list_outputs(jid, since))
    return parse_output(p) if p else None


def first_refs(w, cfg, job, jid, start, code):
    """The runs to compare with when none is remembered. "last": the newest earlier run that looked
    normal, on the new Hermes if there is one. "upd": the newest run before the upgrade, when it
    shows text that one of Ham's updates added, so the baseline predates the job's new output."""
    for r in reversed(w["runs"]):
        if r["job"] != jid or r["status"] != "completed" or r["end"] > start or set(r["kinds"]) & set(FAILURE_KINDS):
            continue
        out = output_of({"started": r["t"], "finished": r["end"], "t": r["t"]}, jid, w["watch_start"] - 300)
        if out:
            return {"last": run_record(r["t"], out, r.get("dur"), True), "upd": None}
    lo = w["watch_start"] - cfg["baseline_days"] * 86400
    prior = [(ts, parse_output(p)) for ts, p in list_outputs(jid, lo, w["watch_start"])]
    prior = [(ts, out) for ts, out in prior if out and not out["failed"]]
    if not prior:
        return {"last": None, "upd": None}
    (first_t, first), (ts, out) = prior[0], prior[-1]
    rec, upd = run_record(ts, out, None, False), None
    change = code.compare(job, first_t, ts) if first_t < ts else None
    if change:
        import update_check
        had = set(map(norm_line, first["lines"]))
        came = [x for x in out["lines"] if norm_line(x) not in had]
        # lines the old run had and this one lacks prove nothing: a broken run lacks them too
        text = (came or not out["lines"]) and update_check.accounts_for(change, [], came, norm_line)
        if text:
            upd = dict(rec, label=code.label(change["revs"], change["changed"], text), proven=True)
    return {"last": rec, "upd": upd}


def same_shape(kind, run, ref, markers, th):
    """Does run look like ref in the respect that was flagged?"""
    if kind == "marker":
        have, had = set(map(norm_line, run["lines"])), set(map(norm_line, ref["lines"]))
        return not any(m in had for m in markers if m not in have)
    if kind == "short":
        return run["size"] >= th["size_ratio_of_p10"] * ref["size"]
    if kind == "silent":
        return ref["silent"]
    return bool(ref["dur"]) and run["dur"] <= max(th["duration_ratio"] * ref["dur"], ref["dur"] + th["duration_min_extra_s"])


def note_update(w, jid, name, label, proven, kind):
    """Remember what was set aside, for one line in the next summary."""
    n = w.setdefault("updates", {}).setdefault(
        "%s|%s" % (jid, label), {"name": name, "label": label, "proven": False, "kinds": [], "announced": False})
    n["proven"] = n["proven"] or proven
    n["kinds"] = sorted(set(n["kinds"]) | {kind})


def explain_run(w, cfg, job, e, out, res, dur, jb, code):
    """Ham changes these skills often. Before an odd output or a slow run counts against the
    upgrade, ask whether his own update to that job accounts for it. Returns (results still to
    report, the kinds accounted for)."""
    if code is None:    # evaluate() already reports that as a failed monitor check
        return res, set()
    import update_check
    jid = e["job"]
    name = (job or {}).get("name") or jid
    start = e.get("started") or e["t"]
    post = (e.get("finished") or e["t"]) >= (w.get("coverage_start") or w["watch_start"])
    rec = run_record(start, out, dur, post) if out and e["status"] == "completed" else None
    refs = (w.get("ref") or {}).get(jid) or {}
    odd = dict(refs.get("odd") or {})    # kind -> the run where it first went unexplained
    kinds = set(k for k, _, _ in res)
    accepted, fresh = set(), {}
    if job and kinds & set(EXPLAINABLE_KINDS + ("fail", "newerr")):
        if not refs.get("last"):
            found = first_refs(w, cfg, job, jid, start, code)
            refs = dict(refs, last=found["last"], upd=refs.get("upd") or found["upd"])
        last = refs["last"]
        change = code.compare(job, last["t"], start) if last else None
        if rec and not kinds & set(BLOCKER_KINDS):
            for k in sorted(kinds & set(EXPLAINABLE_KINDS)):
                if k == "slow" and dur > 0.5 * cfg["script_timeout_s"]:
                    continue    # close to being killed: say so whatever changed
                new_normal = refs.get("slow" if k == "slow" else "upd")
                if (new_normal and same_shape(k, rec, new_normal, (jb or {}).get("markers") or [], cfg["thresholds"])
                        and not update_check.degraded(code.snapshot(job, start), new_normal["lines"], rec["lines"], norm_line)):
                    accepted.add(k)
                    note_update(w, jid, name, new_normal["label"], new_normal["proven"], k)
                    continue
                # an output that was already odd before an update can't be that update's doing
                before = change
                if k in odd:
                    before = code.compare(job, last["t"], odd[k]) if last and odd[k] > last["t"] else None
                    if not before and change and k != "slow":    # unless it now shows text the update added
                        had = set(map(norm_line, last["lines"]))
                        came = [x for x in rec["lines"] if norm_line(x) not in had]
                        if came and update_check.accounts_for(change, [], came, norm_line):
                            before = change
                if not before or update_check.degraded(before["new"], last["lines"], rec["lines"], norm_line):
                    continue
                # text says nothing about speed; silence on timing alone is how real breakage looks
                text = None if k == "slow" else update_check.accounts_for(before, last["lines"], rec["lines"], norm_line)
                if text or (k != "silent" and last["post"] and before["runs"]):
                    accepted.add(k)
                    fresh[k] = {"label": code.label(before["revs"], before["changed"], text), "proven": bool(text)}
                    note_update(w, jid, name, fresh[k]["label"], fresh[k]["proven"], k)
        res = [x for x in res if x[0] not in accepted]
        if change:
            why = dict((k, " · you updated it (%s), but that doesn't explain this") for k in EXPLAINABLE_KINDS)
            why["fail"] = why["newerr"] = " · since your update: %s"
            res = [(k, sev, title + why[k] % change["label"]) if k in why else (k, sev, title) for k, sev, title in res]
    refs = dict(refs)
    refs.setdefault("last", None)
    if rec:
        left = set(k for k, _, _ in res)
        refs["odd"] = dict((k, odd.get(k, start)) for k in left & set(EXPLAINABLE_KINDS))
        if not left & set(FAILURE_KINDS):
            refs["last"] = rec
            shape = [fresh[k] for k in SHAPE_KINDS if k in fresh]
            if shape:
                refs["upd"] = dict(rec, **shape[0])
            if "slow" in fresh:
                refs["slow"] = dict(rec, **fresh["slow"])
    w.setdefault("ref", {})[jid] = refs
    return res, accepted


def checked_run(w, cfg, job, e, out, res, dur, jb, code, now):
    """explain_run, failing open: if the update check breaks, report as before and say so."""
    try:
        return explain_run(w, cfg, job, e, out, res, dur, jb, code)
    except Exception as ex:
        log("update check failed for %s:\n%s" % (e["job"], traceback.format_exc()))
        w["update_check_failed_at"] = now
        upsert(w, "monitor:update_check", "amber", "monitor", "Monitor check “your updates” failed (%s) — a change of "
               "yours may show up as a problem" % redact("%s: %s" % (ex.__class__.__name__, ex), 90), now)
        return res, set()


def set_aside(w, sig, now):
    """A finding Ham's update accounts for stops being an issue."""
    f = w["findings"].get(sig)
    if f and (not f.get("resolved_at") or needs_alert(f)):
        f["sev"], f["resolved_at"] = "info", now


def recount(w, jid):
    """A job's coverage, rebuilt from its run records."""
    runs = [r for r in w["runs"] if r["job"] == jid]
    start = w.get("coverage_start") or w["watch_start"]
    clean = [r["end"] for r in runs if r["clean"] and r["end"] >= start]
    bad = [r["end"] for r in runs if not r["clean"]]
    js = w["jobs"].setdefault(jid, {"runs": len(runs), "clean": 0, "last_clean": None, "last_bad": None})
    js.update(clean=len(clean), last_clean=max(clean) if clean else None, last_bad=max(bad) if bad else None)


def rejudge_open(w, bl, cfg, now, jmap, execs, code):
    """Open findings raised before this check existed get the same test, once."""
    if code is None or not code.rev_at(now):
        return    # no skills repo to ask: try again next time rather than use up the one test
    todo = {}
    for f in w["findings"].values():
        if f.get("judged") or f.get("kind") not in EXPLAINABLE_KINDS or not f.get("job"):
            continue
        if f.get("resolved_at") and not needs_alert(f):
            continue
        f["judged"] = True
        todo.setdefault(f["job"], []).append(f)
    byid = dict((e["id"], e) for e in execs) if todo else {}
    for jid, found in todo.items():
        (w.get("ref") or {}).pop(jid, None)
        kinds, verdict = set(f["kind"] for f in found), {}
        for r in [r for r in w["runs"] if r["job"] == jid]:    # healthy runs too: they reset "odd"
            flagged = kinds & set(r["kinds"])
            e = byid.get(r["id"])
            out = output_of(e, jid, w["watch_start"] - 300) if e else None
            accepted = set()
            if out is not None:
                jb = job_ref(w, bl, jid)
                res, dur = eval_run(e, jb, out, cfg, jname(jmap, jid), job_skip(cfg, jid))
                _, accepted = checked_run(w, cfg, jmap.get(jid), e, out, res, dur, jb, code, now)
                r["kinds"] = sorted(set(r["kinds"]) - accepted)
                r["clean"] = r["status"] == "completed" and not set(r["kinds"]) & set(FAILURE_KINDS)
            verdict.update((k, k in accepted) for k in flagged)    # the latest run decides
        for f in found:
            if verdict.get(f["kind"]):
                set_aside(w, f["sig"], now)
        recount(w, jid)


def collect_runs(w, bl, cfg, now, jmap, mon, execs, code):
    ws = w["watch_start"]
    seen = set(w.get("seen_exec") or [])
    outs_cache = {}
    for e in execs:
        if e["job"] in mon or e["t"] < ws - 60 or e["id"] in seen or e["status"] in ("claimed", "running"):
            continue
        jid = e["job"]
        name = jname(jmap, jid)
        out = None
        if e["status"] == "completed":
            if jid not in outs_cache:
                outs_cache[jid] = list_outputs(jid, ws - 300)
            p = find_output(e, outs_cache[jid])
            out = parse_output(p) if p else None
        jb = job_ref(w, bl, jid)
        res, dur = eval_run(e, jb, out, cfg, name, job_skip(cfg, jid))
        res, accepted = checked_run(w, cfg, jmap.get(jid), e, out, res, dur, jb, code, now)
        if out is not None and any(k == "newerr" for k, _, _ in res):
            rx = re.compile(cfg["error_line_regex"])
            known = set((jb or {}).get("err_lines") or [])
            new = [norm_line(x) for x in out["lines"] if rx.search(x) and norm_line(x) not in known]
            w.setdefault("pending_err", {}).setdefault(jid, [])
            w["pending_err"][jid] = sorted(set(w["pending_err"][jid]) | set(new))[:200]
        kinds = set(k for k, _, _ in res)
        for k, sev, title in res:
            upsert(w, "%s:%s" % (k, jid), sev, k, title, now, job=jid)["judged"] = True
        for k in EVENT_KINDS:
            if k in accepted:
                set_aside(w, "%s:%s" % (k, jid), now)
            elif k not in kinds:
                resolve(w, "%s:%s" % (k, jid), now)
        clean = e["status"] == "completed" and not (kinds & set(FAILURE_KINDS))
        end = e.get("finished") or e["t"]
        js = w["jobs"].setdefault(jid, {"runs": 0, "clean": 0, "last_clean": None, "last_bad": None})
        js["runs"] += 1
        if clean and end >= (w.get("coverage_start") or ws):
            js["clean"] += 1
            js["last_clean"] = max(js["last_clean"] or 0, end)
        elif not clean:
            js["last_bad"] = max(js["last_bad"] or 0, end)
        delay = (e["started"] - e["sched"]) if (e.get("started") and e.get("sched")) else None
        w["runs"].append({"id": e["id"], "job": jid, "t": e["t"], "end": end, "status": e["status"],
                          "dur": dur, "delay": delay, "clean": clean, "kinds": sorted(kinds)})
        seen.add(e["id"])
    w["seen_exec"] = sorted(seen)[-5000:] if len(seen) > 5000 else list(seen)
    w["runs"] = w["runs"][-4000:]


def collect_schedule(w, cfg, now, jobs, jmap, mon, execs):
    th = cfg["thresholds"]
    for j in jobs:
        jid = j.get("id")
        if not jid or jid in mon:
            continue
        nxt = parse_ts(j.get("next_run_at"))
        sig = "overdue:" + jid
        if job_enabled(j) and nxt and nxt < now - th["overdue_grace_s"]:
            upsert(w, sig, "red", "overdue", "%s: overdue — was due %s and hasn't run" % (jname(jmap, jid), dshort(nxt)), now, job=jid)
        else:
            resolve(w, sig, now)
    stuck = set()
    for e in execs:
        if e["job"] in mon or e["status"] not in ("claimed", "running") or e["t"] < w["watch_start"] - 60:
            continue
        if now - e["t"] > cfg["script_timeout_s"] + th["stuck_extra_s"]:
            stuck.add(e["job"])
            upsert(w, "stuck:" + e["job"], "red", "stuck", "%s: the run that started %s still hasn't finished"
                   % (jname(jmap, e["job"]), dshort(e["t"])), now, job=e["job"])
    for sig, f in list(w["findings"].items()):
        if f.get("kind") == "stuck" and f.get("job") not in stuck:
            resolve(w, sig, now)


def collect_logs(w, bl, cfg, now):
    th = cfg["thresholds"]
    base = (bl or {}).get("logs") or {"sigs": {}, "span_days": 1.0}
    ws = w["watch_start"]
    cursor = w.get("log_cursor") or ws
    today = day_str(now)
    if w.get("log_today_day") != today:
        w["log_today"], w["log_today_day"] = {}, today
    day0 = local_midnight(now)
    last24 = Counter()
    newest = cursor
    new_errs = 0
    for ts, lvl, lg, msg in iter_log_events():
        if ts < ws:
            continue
        s = log_sig(lg, msg)
        k = sig_key(s)
        known = base["sigs"].get(k)
        if lvl != "WARNING" and ts >= now - 86400:
            last24[k] += 1
        if ts <= cursor:
            continue
        newest = max(newest, ts)
        if ts >= day0:
            d = w["log_today"].setdefault(k, {"sig": s, "lvl": lvl, "n": 0, "new": known is None})
            d["n"] += 1
        if known is None:
            if lvl in ("ERROR", "CRITICAL"):
                if "log:" + k not in w["findings"]:
                    new_errs += 1
                upsert(w, "log:" + k, "amber", "log", "New error in Hermes logs: %s" % redact(s, 150), now)
            else:
                upsert(w, "logw:" + k, "info", "logw", "New warning in Hermes logs: %s" % redact(s, 150), now)
    for k, n in last24.items():
        known = base["sigs"].get(k)
        if not known:
            continue
        rate = known["n"] / float(base["span_days"])
        sig = "lograte:" + k
        if n >= th["log_rate_min"] and n > th["log_rate_ratio"] * max(rate, 0.34):
            upsert(w, sig, "amber", "lograte", "Error rate up: %s — %d× in 24 h (usually ~%.1f a day)"
                   % (redact(known["sig"], 110), n, rate), now)
    for sig, f in list(w["findings"].items()):
        if f.get("kind") == "lograte" and not f.get("resolved_at"):
            k = sig.split(":", 1)[1]
            known = base["sigs"].get(k) or {"n": 0}
            rate = known["n"] / float(base["span_days"])
            if not (last24.get(k, 0) >= th["log_rate_min"] and last24.get(k, 0) > th["log_rate_ratio"] * max(rate, 0.34)):
                resolve(w, sig, now)
    w["log_cursor"] = newest


def _journal_crash(unit, since):
    rc, out, _ = run_cmd(["journalctl", "--user", "-u", unit, "--since", "@%d" % int(since), "--no-pager", "-o", "cat"],
                         timeout=20, env=child_env())
    if rc != 0:
        return None
    bad = []
    for m in re.finditer(r"Main process exited, code=(\w+), status=(\S+)", out):
        if not (m.group(1) == "exited" and m.group(2).startswith("0/")):
            bad.append("%s %s" % (m.group(1), m.group(2)))
    return bad


def collect_services(w, cfg, now):
    units = w.setdefault("units", {})
    last = w.get("last_eval_at") or w["armed_at"]
    for unit in cfg["units"]:
        p = unit_props(unit)
        if not p or p.get("LoadState") in (None, "", "not-found"):
            continue
        nr = int(p.get("NRestarts") or 0) if (p.get("NRestarts") or "0").isdigit() else 0
        pid = int(p.get("MainPID") or 0) if (p.get("MainPID") or "0").isdigit() else 0
        b = units.get(unit)
        if b is None:
            units[unit] = b = {"nrestarts0": nr, "nrestarts": nr, "pid": pid, "manual": 0}
        if p.get("ActiveState") != "active":
            upsert(w, "svc_down:" + unit, "red", "svc_down", "%s is %s (%s)" % (unit, p.get("ActiveState"), p.get("SubState")), now)
        else:
            resolve(w, "svc_down:" + unit, now)
        if nr > b["nrestarts"]:
            crashes = _journal_crash(unit, last - 60)
            total = nr - b["nrestarts0"]
            if crashes is None or crashes:
                why = (" — last exit: %s" % crashes[-1]) if crashes else ""
                upsert(w, "svc_restart:" + unit, "amber", "svc_restart",
                       "%s was restarted by systemd %d× since the upgrade%s" % (unit, total, why), now)
            else:
                b["manual"] += nr - b["nrestarts"]
                upsert(w, "svc_manual:" + unit, "info", "svc_manual",
                       "%s restarted %d× since the upgrade (clean exits)" % (unit, b["manual"]), now)
        elif pid and b.get("pid") and pid != b["pid"]:
            b["manual"] += 1
            upsert(w, "svc_manual:" + unit, "info", "svc_manual",
                   "%s restarted %d× since the upgrade (planned/manual)" % (unit, b["manual"]), now)
        b["nrestarts"] = nr
        if pid:
            b["pid"] = pid


def collect_resources(w, bl, cfg, now):
    th = cfg["thresholds"]
    disk, mem = disk_free_gb(), mem_available_mb()
    w["sys"] = {"disk_gb": disk, "mem_mb": mem, "t": now}
    if disk is not None and disk < th["disk_amber_gb"]:
        upsert(w, "disk", "red" if disk < th["disk_red_gb"] else "amber", "disk", "Disk free down to %.1f GB" % disk, now)
    else:
        resolve(w, "disk", now)
    if mem is not None and mem < th["mem_amber_mb"]:
        upsert(w, "mem", "amber", "mem", "RAM available down to %d MB" % mem, now)
    else:
        resolve(w, "mem", now)
    gw = gateway_info(cfg)
    perf = w.setdefault("perf", {})
    if not gw.get("rss_mb"):
        return
    up = gw.get("up_h") or 0
    ref = ref_at((bl or {}).get("rss_ref") or [], up)
    perf.update({"rss": gw["rss_mb"], "up_h": round(up, 2), "threads": gw.get("threads"), "fds": gw.get("fds"),
                 "ref": round(ref) if ref else None, "t": now})
    if ref and up >= th["rss_min_uptime_h"] and gw["rss_mb"] > ref * th["rss_ratio"] and gw["rss_mb"] - ref > th["rss_min_extra_mb"]:
        upsert(w, "rss", "amber", "rss", "Gateway memory %d MB at %s uptime — %s used ~%d MB at the same uptime"
               % (gw["rss_mb"], fmt_dur(up * 3600), w.get("from_version") or "the previous version", ref), now)
    else:
        resolve(w, "rss", now)
    sl = rss_slope(gw, cfg, now)
    perf["slope"] = sl
    if sl and sl[0] > th["rss_slope_mb_h"] and sl[1] > th["rss_slope_min_growth_mb"]:
        upsert(w, "rss_slope", "amber", "rss_slope", "Gateway memory climbing %.0f MB/h (+%d MB over %.0f h) — possible leak"
               % (sl[0], sl[1], sl[2]), now)
    else:
        resolve(w, "rss_slope", now)
    cpu = cpu_recent(gw, now)
    base = (bl or {}).get("cpu_med")
    perf["cpu"], perf["cpu_base"] = cpu, base
    if cpu is not None and cpu > max(th["cpu_pct"], th["cpu_ratio"] * (base or 0)):
        upsert(w, "cpu", "amber", "cpu", "Gateway CPU averaging %.1f%% over 2 h%s" % (cpu, " (usually %.1f%%)" % base if base is not None else ""), now)
    else:
        resolve(w, "cpu", now)


def collect_tokens(w, bl, cfg, now):
    th = cfg["thresholds"]
    tb = (bl or {}).get("tokens") or {}
    today = day_str(now)
    tok, usd, n = token_days(local_midnight(now), now + 1).get(today, [0, 0.0, 0])
    w["tokens_today"] = {"day": today, "tok": tok, "usd": usd, "sessions": n}
    mt, mu = tb.get("tok_mean") or 0, tb.get("usd_mean") or 0
    sig = "tokens:" + today
    if tok > max(th["tokens_ratio"] * mt, th["tokens_floor"]) or usd > max(th["tokens_ratio"] * mu, th["cost_floor_usd"]):
        upsert(w, sig, "amber", "tokens", "LLM usage today %s tokens / $%.2f — usually ~%s tokens / $%.3f a day"
               % (fmt_num(tok), usd, fmt_num(mt), mu), now)
    for s, f in list(w["findings"].items()):
        if f.get("kind") == "tokens" and s != sig:
            resolve(w, s, now)


def collect_update_markers(w, now):
    m = update_markers()
    if m:
        upsert(w, "update_unfinished", "red", "update", "The Hermes update looks unfinished (marker: %s) — re-run `hermes update`"
               % ", ".join(os.path.relpath(p, H) for p in m), now)
    else:
        resolve(w, "update_unfinished", now)


def collect_plugins(w, now):
    cur = plugin_versions()
    old = w.get("plugins")
    if old is not None:
        for line in plugin_diff(old, cur):
            upsert(w, "plugin:" + sig_key(line), "info", "plugin", line.capitalize(), now)
    w["plugins"] = cur


SMOKE_CODE = (
    "import sys, json, importlib.util\n"
    "sys.path[:0] = %r\n"
    "sys.path += %r\n"
    "miss = []\n"
    "for m in %r:\n"
    "    try:\n"
    "        if importlib.util.find_spec(m) is None:\n"
    "            miss.append(m)\n"
    "    except Exception:\n"
    "        miss.append(m)\n"
    "comp = ''\n"
    "try:\n"
    "    compile(open(%r, encoding='utf-8').read(), %r, 'exec')\n"
    "except SyntaxError as e:\n"
    "    comp = 'syntax error: %%s' %% e\n"
    "print(json.dumps([miss, comp]))\n")


def env_python():
    facts = sorted(glob.glob(os.path.join(H, "installs", "*", "facts.json")), key=os.path.getmtime, reverse=True)
    for f in facts:
        try:
            with open(f, encoding="utf-8") as fh:
                env = json.load(fh)["packages"]["venv"]["environment"]
            py = os.path.join(env, "bin", "python")
            if os.path.exists(py):
                return py
        except (OSError, ValueError, KeyError, TypeError):
            continue
    return None


def script_imports(path):
    """Top-level module names a script imports (optional try/except-ImportError imports skipped),
    plus existing ~/.hermes directories named as string literals (sys.path additions)."""
    with open(path, encoding="utf-8") as f:
        tree = ast.parse(f.read())
    optional = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Try):
            names = set()
            catch_all = False
            for h in node.handlers:
                if h.type is None:
                    catch_all = True
                elif isinstance(h.type, ast.Name):
                    names.add(h.type.id)
                elif isinstance(h.type, ast.Tuple):
                    names |= set(e.id for e in h.type.elts if isinstance(e, ast.Name))
            if catch_all or names & {"ImportError", "ModuleNotFoundError", "Exception", "BaseException"}:
                for b in node.body:
                    for sub in ast.walk(b):
                        optional.add(id(sub))
    mods, paths = set(), set()
    for node in ast.walk(tree):
        if id(node) in optional:
            continue
        if isinstance(node, ast.Import):
            mods |= set(a.name.split(".")[0] for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            mods.add(node.module.split(".")[0])
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            v = node.value
            if v.startswith("~/.hermes/") or v.startswith(H + "/"):
                pth = os.path.expanduser(v)
                if os.path.isdir(pth):
                    paths.add(pth)
    return mods, paths


def collect_smoke(w, cfg, now, jobs):
    envpy = env_python()
    extra = [os.path.expanduser(p) for p in cfg["smoke"].get("extra_paths", [])]
    ignore = set(cfg["smoke"].get("ignore_modules", []))
    ok = total = 0
    bad = []
    for j in watched_jobs(jobs, cfg):
        script = j.get("script")
        if not script or not script.endswith(".py"):
            continue
        p = script if os.path.isabs(script) else os.path.join(H, "scripts", script)
        sig, name = "import:" + j["id"], j.get("name") or j["id"]
        total += 1
        problem = None
        py = j.get("interpreter") or envpy
        if not os.path.exists(p):
            problem = "its script %s is missing" % script
        elif not py or not os.path.exists(py):
            problem = "its interpreter %s is missing" % (py or "(dependency env python)")
        else:
            try:
                mods, paths = script_imports(p)
            except SyntaxError as ex:
                mods, paths, problem = set(), set(), "syntax error: %s" % ex
            if problem is None:
                code = SMOKE_CODE % ([os.path.dirname(p)], sorted(paths) + extra, sorted(mods - ignore), p, p)
                rc, out, err = run_cmd([py, "-c", code], timeout=90, env=child_env())
                try:
                    miss, comp = json.loads(out.strip().splitlines()[-1])
                except (ValueError, IndexError):
                    miss, comp = None, redact((err.strip().splitlines() or ["no output"])[-1], 100)
                if miss:
                    problem = "missing module%s %s" % ("s" if len(miss) > 1 else "", ", ".join(miss))
                elif comp:
                    problem = comp
        if problem:
            bad.append(name)
            short_py = "/".join(py.split("/")[-3:]) if py else "?"
            upsert(w, sig, "red", "import", "%s: pre-flight import check failed on %s — %s" % (name, short_py, redact(problem, 120)), now, job=j["id"])
        else:
            ok += 1
            resolve(w, sig, now)
    w["smoke"] = {"t": now, "ok": ok, "total": total, "bad": bad}
    w["last_smoke_at"] = now


def evaluate(st, bl, cfg, now, smoke_due=None):
    """Run every collector; each failure is itself a finding so a blind spot is visible."""
    w = st["watch"]
    jobs = load_jobs()
    jmap = dict((j.get("id"), j) for j in jobs)
    mon = monitor_ids(jobs, cfg)
    holder = {}

    def guard(name, fn):
        try:
            fn()
            resolve(w, "monitor:" + name, now)
        except Exception as ex:
            log("collector %s failed:\n%s" % (name, traceback.format_exc()))
            upsert(w, "monitor:" + name, "amber", "monitor", "Monitor check “%s” failed (%s) — that part of the watch is blind"
                   % (name, redact("%s: %s" % (ex.__class__.__name__, ex), 90)), now)

    def _execs():
        holder["execs"] = load_execs()

    guard("executions", _execs)
    execs = holder.get("execs", [])

    def _code():
        import update_check
        holder["code"] = update_check.JobCode(cfg.get("code_repo"), H)

    guard("updates", _code)
    code = holder.get("code")
    guard("rejudge", lambda: rejudge_open(w, bl, cfg, now, jmap, execs, code))
    guard("runs", lambda: collect_runs(w, bl, cfg, now, jmap, mon, execs, code))
    if w.get("update_check_failed_at") != now:
        resolve(w, "monitor:update_check", now)
    guard("schedule", lambda: collect_schedule(w, cfg, now, jobs, jmap, mon, execs))
    guard("logs", lambda: collect_logs(w, bl, cfg, now))
    guard("services", lambda: collect_services(w, cfg, now))
    guard("resources", lambda: collect_resources(w, bl, cfg, now))
    guard("tokens", lambda: collect_tokens(w, bl, cfg, now))
    guard("update", lambda: collect_update_markers(w, now))
    guard("plugins", lambda: collect_plugins(w, now))
    if smoke_due is None:
        smoke_due = now - (w.get("last_smoke_at") or 0) > 20 * 3600
    if smoke_due:
        guard("imports", lambda: collect_smoke(w, cfg, now, jobs))
    w["last_eval_at"] = now


# ---------------------------------------------------------------- watch lifecycle

def coverage_info(w, jobs, cfg):
    watched = watched_jobs(jobs, cfg)
    weekly = [j for j in watched if is_weekly(j)]
    monthly = [j for j in watched if not is_weekly(j)]
    cov, todo = [], []
    for j in weekly:
        js = w["jobs"].get(j["id"]) or {}
        lc, lb = js.get("last_clean"), js.get("last_bad")
        (cov if (lc and (not lb or lc > lb)) else todo).append(j)
    return weekly, monthly, cov, todo


def completion_state(w, cfg, now):
    weekly, _, cov, todo = coverage_info(w, load_jobs(), cfg)
    if weekly and not todo:
        return True, "all"
    if now >= w["cap_at"]:
        return True, "cap"
    return False, None


def day_n(w, now):
    return int(round((local_midnight(now) - local_midnight(w["watch_start"])) / 86400.0)) + 1


def make_watch(cfg, cur, ws, reason, from_version, from_commit, test, prev=None):
    now = time.time()
    chain = [from_version, cur["version"]] if not prev else (prev.get("chain") or [prev["from_version"], prev["to_version"]]) + [cur["version"]]
    w = {"from_version": from_version, "from_commit": from_commit, "to_version": cur["version"],
         "to_commit": cur["commit"], "chain": chain, "watch_start": ws, "armed_at": now,
         "cap_at": ws + cfg["cap_days"] * 86400, "reason": reason, "test": bool(test),
         "start_notice_sent": False, "findings": {}, "jobs": {}, "runs": [], "seen_exec": [],
         "units": {}, "log_cursor": ws, "perf": {}, "changes": [], "plugins": plugin_versions(),
         "eod_count": 0, "resumed": {}, "events": [], "watchdog": {}, "prev": None}
    if prev:
        # what Ham's updates made normal, and what was already odd, survive the restart
        w["ref"] = dict((j, dict(r, last=r["last"] and dict(r["last"], post=False)))
                        for j, r in (prev.get("ref") or {}).items())
        w["updates"] = dict(prev.get("updates") or {})
        w["prev"] = {"to_version": prev["to_version"], "day": day_n(prev, now)}
        w["resumed"] = dict(prev.get("resumed") or {})
        w["learned_err"] = dict(prev.get("learned_err") or {})
        for sig, f in prev.get("findings", {}).items():
            if not f.get("resolved_at") and f.get("sev") in ("amber", "red") and f.get("kind") not in EVENT_KINDS:
                w["findings"][sig] = dict(f, carried=True)
    return w


def do_arm(st, cfg, cur, ws, reason, test=False, coverage_start=None):
    """Start (or restart) a watch for version cur; persists the baseline and config snapshot."""
    prev = st.get("watch") if st.get("phase") == "armed" else None
    last = st.get("last_seen") or cur
    if prev:
        from_v, from_c = prev["from_version"], prev["from_commit"]
        bl = load_json(BASELINE_FILE, None, own=True) or build_baseline(cfg, prev["watch_start"], from_v, from_c)
    else:
        from_v, from_c = last.get("version"), last.get("commit")
        bl = build_baseline(cfg, ws, from_v, from_c)
    save_json(BASELINE_FILE, bl)
    w = make_watch(cfg, cur, ws, reason, from_v, from_c, test, prev)
    w["coverage_start"] = max(ws, coverage_start or ws)
    snap = load_json(CONFIG_SNAPSHOT, None, own=True)
    flat = config_flat()
    w["changes"] = config_diff(snap, flat) + plugin_diff(st.get("plugins_snapshot"), w["plugins"])
    if flat is not None:
        save_json(CONFIG_SNAPSHOT, flat)
    st["plugins_snapshot"] = w["plugins"]
    st["watch"], st["phase"], st["last_seen"], st["pending"] = w, "armed", cur, None
    log("armed (%s): %s -> %s, watch_start %s, test=%s" % (reason, from_v, cur["version"], dshort(ws), test))
    return w


def finish_watch(st, why, now):
    w = st["watch"]
    st["history"] = (st.get("history") or [])[-9:] + [{
        "from": w.get("from_version"), "to": w.get("to_version"), "start": w.get("watch_start"), "end": now,
        "why": why, "runs": len(w.get("runs") or []),
        "issues": sum(1 for f in w["findings"].values() if f.get("sev") in ("amber", "red"))}]
    lw = dict(w)
    lw["runs"], lw["seen_exec"] = (w.get("runs") or [])[-300:], []
    st["last_watch"] = lw
    st["watch"], st["phase"] = None, "idle"
    log("watch finished: %s" % why)


def reconcile(st, cfg, jobs, now, run_now=False):
    """Keep the two monitor jobs enabled exactly while a watch is armed. A job paused by hand
    after we resumed it counts as the user stopping the watch."""
    mj = monitor_jobs(jobs, cfg)
    armed = st.get("phase") == "armed" and st.get("watch")
    w = st.get("watch") or {}
    notes = []
    trigger = None
    if armed:
        for kind in ("check", "eod"):
            j = mj.get(kind)
            if j and job_enabled(j) and not (w.get("resumed") or {}).get(kind):
                w.setdefault("resumed", {})[kind] = now   # already running (e.g. a re-arm)
        for kind in ("check", "eod"):
            j = mj.get(kind)
            if j and not job_enabled(j):
                paused_at = parse_ts(j.get("paused_at"))
                resumed = (w.get("resumed") or {}).get(kind)
                if resumed and paused_at and paused_at > resumed + 5:
                    reason = (j.get("paused_reason") or "").strip()
                    log("monitor job %s paused at %s (%s) -> watch stopped" % (kind, dshort(paused_at), reason or "by hand"))
                    if reason and not reason.startswith("upgrade-monitor"):
                        notes.append("⚠️ Post-upgrade watch stopped: Hermes paused “%s” (%s). Monitoring is off until "
                                     "the next upgrade; `upgrade_monitor.py arm` restarts it." % (j.get("name"), redact(reason, 120)))
                    finish_watch(st, "stopped: %s job paused (%s)" % (kind, reason or "by hand"), now)
                    armed = False
                    break
    for kind in ("check", "eod"):
        j = mj.get(kind)
        if not j:
            continue
        en = job_enabled(j)
        if armed and not en:
            # Plain resume: `--run-now` / `--at` are one-shot-only in Hermes. With --catch-up off a
            # stale slot is booked as missed, and the EOD script ignores fires outside 23:15-23:59.
            rc, out, err = hermes(cfg, "cron", "resume", j["id"])
            log("resume %s (%s): rc=%s %s" % (kind, j["id"], rc, redact(out + err, 160)))
            if rc == 0:
                w.setdefault("resumed", {})[kind] = time.time()
                en = True
        elif not armed and en:
            rc, out, err = hermes(cfg, "cron", "pause", j["id"])
            log("pause %s (%s): rc=%s %s" % (kind, j["id"], rc, redact(out + err, 160)))
        if armed and en and run_now and kind == "check":
            trigger = j["id"]
    return trigger, notes


def trigger_run(cfg, job_id):
    """`hermes cron run` blocks until the job ends (and the job waits for our state lock), so
    start it detached; the first hourly check then runs within seconds of arming."""
    exe = os.path.expanduser(cfg["hermes_bin"])
    if not os.path.exists(exe):
        exe = os.path.join(os.path.expanduser(cfg["hermes_repo"]), "venv", "bin", "hermes")
    try:
        os.makedirs(STATE_DIR, exist_ok=True)
        with open(os.path.join(STATE_DIR, "run_now.log"), "a") as lf:
            subprocess.Popen([exe, "cron", "run", job_id], stdout=lf, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                             env=child_env(), start_new_session=True, close_fds=True)
        log("triggered first check run (%s)" % job_id)
    except OSError as ex:
        log("could not trigger the first check run: %s" % ex)


def upgrade_settled(cfg, cur):
    gw = gateway_info(cfg)
    if update_running(skip_pids=(gw.get("pid") or 0, os.getpid())):
        return False, "the update is still running"
    m = update_markers()
    if m:
        return False, "the update looks unfinished (%s)" % ", ".join(os.path.basename(p) for p in m)
    if not gw.get("active") or not gw.get("start"):
        return False, "the gateway isn't running"
    moved = cur.get("head_moved_at") or 0
    if gw["start"] < moved - 120:
        return False, "the gateway hasn't restarted onto the new code (running since %s)" % dshort(gw["start"])
    if time.time() - gw["start"] < cfg["settle_minutes"] * 60:
        return False, "the gateway only just restarted"
    return True, ""


def watchdog(st, cfg, jobs, now):
    """Sentinel-side checks the hourly job can't do for itself. Returns direct posts."""
    w = st["watch"]
    th = cfg["thresholds"]
    wd = w.setdefault("watchdog", {})
    conds = {}
    hb = read_ticker()
    if hb is not None and now - hb > th["ticker_stale_s"]:
        conds["ticker"] = ("🚨 Post-upgrade watch: the Hermes cron scheduler looks stalled — last tick %s (%s ago). "
                           "Scheduled jobs, including the hourly post-upgrade check, won't run until it recovers. "
                           "Check `systemctl --user status hermes-gateway` and `hermes cron status`." % (hhmm(hb), fmt_dur(now - hb)))
    gw = gateway_info(cfg)
    if not gw.get("active"):
        wd["gw_down_ticks"] = int(wd.get("gw_down_ticks") or 0) + 1
        if wd["gw_down_ticks"] >= 2:
            conds["gateway"] = ("🚨 Post-upgrade watch: the Hermes gateway service isn't running (%s on two checks 15 min apart). "
                                "No scheduled job will run until it's back." % (gw.get("unit_state") or "no process"))
    else:
        wd["gw_down_ticks"] = 0
    chk = monitor_jobs(jobs, cfg).get("check")
    if chk and job_enabled(chk):
        last = parse_ts(chk.get("last_run_at"))
        ref = max(last or 0, w.get("armed_at") or 0)
        if now - ref > th["monitor_overdue_min"] * 60:
            conds["monitor_late"] = ("🚨 Post-upgrade watch: the hourly check hasn't run since %s, so problems after the "
                                     "upgrade may go unreported. Look at `hermes cron list` for “%s”." % (dshort(ref), chk.get("name")))
        bad = str(chk.get("last_status") or "").lower() in ("error", "failed", "failure", "delivery_failed", "timeout", "blocked_config")
        if last and last >= (w.get("armed_at") or 0) and (bad or chk.get("last_delivery_error")):
            extra = (" (%s)" % redact(str(chk.get("last_delivery_error")), 80)) if chk.get("last_delivery_error") else ""
            conds["monitor_failed"] = ("🚨 Post-upgrade watch: the hourly check's %s run ended with status “%s”%s — "
                                       "its alerts may not be reaching you." % (hhmm(last), chk.get("last_status"), extra))
    posts = []
    ch = out_channel(w, cfg)
    for k, msg in conds.items():
        rec = wd.setdefault(k, {})
        if not rec.get("active") or now - (rec.get("alerted_at") or 0) > 6 * 3600:
            posts.append((ch, msg))
            rec["alerted_at"] = now
            w["events"].append({"t": now, "kind": k, "state": "alerted"})
        rec["active"] = True
    for k, rec in wd.items():
        if isinstance(rec, dict) and rec.get("active") and k not in conds:
            rec["active"] = False
            w["events"].append({"t": now, "kind": k, "state": "recovered"})
    w["events"] = w["events"][-100:]
    return posts


# ---------------------------------------------------------------- messages

CATEGORIES = [
    ("❌ Failed or stuck", ("fail", "delivery", "overdue", "stuck", "update")),
    ("🤫 Silent failures", ("missed", "silent", "short", "marker", "newerr")),
    ("🧪 Pre-flight", ("import",)),
    ("📜 Hermes logs", ("log", "lograte")),
    ("🐢 Performance", ("slow", "late", "rss", "rss_slope", "cpu", "tokens")),
    ("🖥️ System", ("disk", "mem", "svc_down", "svc_restart")),
    ("⚙️ Monitor", ("monitor",)),
]


def tile(name, value):
    return {"name": name[:250], "value": (str(value) or "—")[:1024], "inline": True}


def issue_line(f, with_since=False):
    """'🔴 **Gmail Hourly Triage** · the 14:00 run failed (…)' — the subject in bold."""
    title = f["title"]
    head, sep, rest = title.partition(": ")
    text = "**%s** · %s" % (head, rest) if sep and len(head) <= 60 else title
    if f.get("count", 1) > 1 and f.get("kind") in ("log", "fail", "missed"):
        text += " (×%d)" % f["count"]
    if f.get("resolved_at"):
        text += " · ✅ cleared %s" % hhmm(f["resolved_at"])
    elif with_since:
        text += " · since %s" % dshort(f["first_seen"])
    return "%s %s" % (EMOJI[f["sev"]], text)


def grouped_fields(findings, with_since=False):
    """(issue fields — one per category, serious first inside each —, the findings actually shown)."""
    fields, used, shown = [], set(), []
    for name, kinds in CATEGORIES + [("🔍 Other", None)]:
        fs = [f for f in findings if id(f) not in used and (kinds is None or f.get("kind") in kinds)]
        if not fs:
            continue
        used.update(id(f) for f in fs)
        fs.sort(key=lambda f: (-SEV_RANK[f["sev"]], f.get("first_seen") or 0))
        lines = [issue_line(f, with_since) for f in fs]
        fields.append(field(name, lines))
        shown += fs[:fit_count(lines)]
    return fields, shown


def spacer():
    return {"name": "\u200b", "value": "\u200b", "inline": False}


def start_embed(st, cfg, now, alerts):
    w = st["watch"]
    weekly, monthly, _, _ = coverage_info(w, load_jobs(), cfg)
    tag = "[TEST] " if w.get("test") else ""
    if w.get("prev"):
        title = "%s🔁 Post-upgrade watch restarted" % tag
        desc = "**Hermes %s → %s**\nThe %s watch was on day %d; this one starts over." % (
            w["prev"]["to_version"], w["to_version"], w["prev"]["to_version"], w["prev"]["day"])
    elif w.get("reason") == "manual":
        title = "%s🔎 Post-upgrade watch started manually" % tag
        desc = "**Hermes %s**\nStarted with `upgrade_monitor.py arm` at %s" % (w["to_version"], hhmm(w["armed_at"]))
    else:
        title = "%s🔎 Post-upgrade watch started automatically" % tag
        desc = "**Hermes %s → %s**\nCode switched at %s" % (w["from_version"], w["to_version"], hhmm(w["watch_start"]))
        gs = w.get("coverage_start")
        if gs and gs > w["watch_start"] + 30:
            desc += " · gateway back at %s" % hhmm(gs)
    sm = w.get("smoke") or {}
    pf = w.get("perf") or {}
    fields = [tile("👀 Watching", "**%d** weekly jobs\nuntil each runs cleanly" % len(weekly)),
              tile("⏳ Ends by", "**%s**\n%d-day cap" % (dshort(w["cap_at"]), cfg["cap_days"])),
              tile("🧪 Pre-flight", "%s imports %d/%d\n🧠 gateway %s MB" % (
                  "✅" if not sm.get("bad") else "❌", sm.get("ok", 0), sm.get("total", 0),
                  int(pf["rss"]) if pf.get("rss") else "?"))]
    if monthly:
        fields.append(field("📅 Monthly jobs · import-checked only", ["• %s" % (j.get("name") or j["id"]) for j in monthly]))
    if w.get("changes"):
        fields.append(field("🔧 Changed with the upgrade", ["• %s" % c for c in w["changes"]]))
    if alerts:
        fields.append({"name": "🚨 Needs a look right away", "value": "\u200b", "inline": False})
        fields += grouped_fields(alerts)[0]
    color = COLORS["red"] if any(f["sev"] == "red" for f in alerts) else (COLORS["amber"] if alerts else COLORS["blue"])
    return {"title": title, "description": desc, "color": color, "fields": budget_fields(fields),
            "footer": {"text": "🔕 Silent unless something needs you · 📋 summary daily at 23:30"},
            "timestamp": iso_utc(now)}


def alert_embed(st, alerts, cfg, now):
    w = st["watch"]
    reds = sum(1 for f in alerts if f["sev"] == "red")
    weekly, _, cov, _ = coverage_info(w, load_jobs(), cfg)
    title = "%s%s Post-upgrade watch · %d new issue%s" % ("[TEST] " if w.get("test") else "", "🔴" if reds else "🟡",
                                                         len(alerts), "" if len(alerts) == 1 else "s")
    fields = grouped_fields(alerts)[0]
    fields += [spacer(),
               tile("🧭 Coverage", "**%d/%d** weekly jobs" % (len(cov), len(weekly))),
               tile("📆 Day", "**%d** of ≤%d" % (day_n(w, now), cfg["cap_days"])),
               tile("📋 Next summary", "**23:30**")]
    return {"title": title, "description": "Hermes **%s** · checked %s" % (w["to_version"], hhmm(now)),
            "color": COLORS["red"] if reds else COLORS["amber"], "fields": budget_fields(fields),
            "footer": {"text": "Each issue is reported once · it re-alerts only if it gets worse or comes back"},
            "timestamp": iso_utc(now)}


def _update_lines(w):
    """One line per job whose odd result Ham's own update accounted for, not yet shown."""
    lines = []
    for n in (w.get("updates") or {}).values():
        if n.get("announced"):
            continue
        if n["kinds"] == ["slow"]:
            how = "slower since your update (%s), so not counted against the upgrade; worth a glance"
        elif n["proven"]:
            how = "new output comes from your update (%s), not the upgrade"
        else:
            how = "differs since your update (%s). It ran fine before that, so not counted; worth a glance"
        lines.append("• **%s** · %s" % (n["name"], how % n["label"]))
    return lines


def _perf_lines(w, bl, runs, cfg, jmap):
    th = cfg["thresholds"]
    lines = []
    pf = w.get("perf") or {}
    if pf.get("rss"):
        s = "Gateway %d MB at %s uptime" % (pf["rss"], fmt_dur((pf.get("up_h") or 0) * 3600))
        if pf.get("ref"):
            s += " (%s: ~%d MB at the same uptime)" % (w.get("from_version") or "before", pf["ref"])
        if pf.get("slope"):
            s += " · trend %+.1f MB/h" % pf["slope"][0]
        if pf.get("cpu") is not None:
            s += " · CPU %.1f%%" % pf["cpu"] + (" (usually %.1f%%)" % pf["cpu_base"] if pf.get("cpu_base") is not None else "")
        lines.append(s)
    jbl = (bl or {}).get("jobs", {})
    by = {}
    for r in runs:
        if r.get("dur") is not None and r.get("status") == "completed":
            by.setdefault(r["job"], []).append(r["dur"])
    ratios = []
    for jid, ds in by.items():
        b = jbl.get(jid) or {}
        if b.get("dur_med") and b["dur_med"] >= 2 and (b.get("done") or 0) >= th["min_baseline_runs"]:
            m = statistics.median(ds)
            ratios.append((m / b["dur_med"], jid, m, b["dur_med"], b.get("dur_p95") or 0))
    slow = sorted([x for x in ratios if x[0] >= 1.3 and x[2] > x[4]], reverse=True)[:3]
    if slow:
        lines.append("Slower than usual: " + "; ".join("%s %s vs %s (%.1f×)" % (jname(jmap, jid), fmt_dur(d), fmt_dur(m), x)
                                                      for x, jid, d, m, _ in slow))
    elif ratios:
        lines.append("Job run times in line with the %d days before the upgrade (median %.2f× across %d jobs)"
                     % ((bl or {}).get("window_days") or 14, statistics.median([x[0] for x in ratios]), len(ratios)))
    delays = [r["delay"] for r in runs if r.get("delay") is not None]
    bd = [b.get("delay_med") for b in jbl.values() if b.get("delay_med") is not None]
    if delays:
        lines.append("Start delay after the slot: median %s (before the upgrade %s)" % (fmt_dur(median(delays)), fmt_dur(median(bd)) if bd else "?"))
    return lines or ["No runs to compare yet"]


def _log_lines(w, bl, cfg, day0, day_items=()):
    """The EOD's Hermes-logs digest: (lines, findings the lines show).

    Only what deserves a look gets its line — a new error signature, an error-rate spike, or
    errors well above the usual day. Known signatures are counted in one summary line instead
    of being listed."""
    th = cfg["thresholds"]
    lt = w.get("log_today") or {}
    errs = sum(v["n"] for v in lt.values() if v["lvl"] != "WARNING")
    warns = sum(v["n"] for v in lt.values() if v["lvl"] == "WARNING")
    base = (bl or {}).get("logs") or {}
    span = max(float(base.get("span_days") or 1.0), 1.0)
    usual = sum(x.get("n", 0) for x in (base.get("sigs") or {}).values() if x.get("level") != "WARNING") / span
    items, seen = list(day_items), set(id(f) for f in day_items)
    for f in sorted(w["findings"].values(), key=lambda f: f.get("first_seen") or 0):
        if f.get("kind") == "log" and not f.get("resolved_at") and id(f) not in seen:
            items.append(f)
            seen.add(id(f))
    lines, shown = [], []
    for f in items[:3]:
        lines.append(issue_line(f, with_since=True))
        shown.append(f)
    if len(items) > 3:
        lines.append("… +%d more log issue%s" % (len(items) - 3, "" if len(items) == 4 else "s"))
    counts = "%d error%s, %d warning%s" % (errs, "" if errs == 1 else "s", warns, "" if warns == 1 else "s")
    heavy = errs >= th["log_rate_min"] and errs > th["log_rate_ratio"] * max(usual, 0.34)
    if heavy:
        lines.append("%s Today: %s%s" % (EMOJI["amber"], counts,
                                         (" — usually ~%.1f errors a day" % usual) if usual >= 0.05 else ""))
    elif lines:
        lines.append("Today: %s" % counts)
    else:
        lines = ["Quiet — %s today, no new error signatures since the upgrade" % counts]
    return lines, shown


def _other_lines(w, day0):
    """The EOD's Other-observations lines: one short line per kind, never a raw list.

    New warning types are grouped by logger; upgrade config/plugin changes and sentinel
    events are each a single line. Empty when nothing happened today."""
    lines = []
    lw = [f for f in w["findings"].values() if f.get("kind") == "logw" and (f.get("last_seen") or 0) >= day0]
    if lw:
        groups = {}
        for f in sorted(lw, key=lambda f: -(f.get("count") or 1)):
            sig = (f.get("title") or "").replace("New warning in Hermes logs: ", "")
            lg, _, msg = sig.partition(": ")
            g = groups.setdefault(lg, {"n": 0, "gist": msg})
            g["n"] += int(f.get("count") or 1)
        order = sorted(groups.items(), key=lambda kv: (-kv[1]["n"], kv[0]))
        parts = ["%s ×%d" % (lg, g["n"]) for lg, g in order[:2]]
        if len(order) > 2:
            parts.append("+%d more" % (len(order) - 2))
        gist = redact(order[0][1].get("gist") or "", 70)
        lines.append("New log warnings: %d type%s — %s%s" % (
            len(lw), "" if len(lw) == 1 else "s", ", ".join(parts), (" — " + gist) if gist else ""))
    pl = [f for f in w["findings"].values() if f.get("kind") == "plugin" and (f.get("last_seen") or 0) >= day0]
    if pl:
        parts = sorted((f.get("title") or "").replace("Plugin ", "", 1) for f in pl)
        lines.append("Plugins updated: " + "; ".join(parts))
    if not w.get("eod_count"):
        chg = [c[len("config "):] for c in (w.get("changes") or []) if c.startswith("config ")]
        if chg:
            lines.append("Config changed with the upgrade: " + "; ".join(chg))
    ev = [e for e in (w.get("events") or []) if e.get("t", 0) >= day0]
    if ev:
        lines.append("Sentinel: " + "; ".join("%s %s at %s" % (e.get("kind"), e.get("state"), hhmm(e.get("t")))
                                             for e in ev[:3]))
    return lines


def _issue_lines(w, day0):
    """(open issues, lines, the findings behind each line). Not yet reported first, then serious;
    "new log error" patterns from earlier days are left to the Hermes logs field."""
    open_f = [f for f in w["findings"].values() if not f.get("resolved_at") and f.get("sev") in ("amber", "red")
              and not (f.get("kind") == "log" and (f.get("first_seen") or 0) < day0 and f.get("alerted_sev"))]
    open_f.sort(key=lambda f: (f.get("alerted_sev") is not None, -SEV_RANK[f["sev"]], -(f.get("first_seen") or 0)))
    items = [("%s %s (since %s)" % (EMOJI[f["sev"]], f["title"], dshort(f["first_seen"])), f) for f in open_f]
    done = [f for f in w["findings"].values() if f.get("resolved_at") and f["resolved_at"] >= day0 and f.get("sev") in ("amber", "red")]
    done.sort(key=lambda f: f.get("alerted_sev") is not None)
    items += [("✅ %s — cleared %s" % (f["title"], hhmm(f["resolved_at"])), f) for f in done]
    return open_f, [t for t, _ in items], [f for _, f in items]


def build_eod(st, bl, cfg, now):
    w = st["watch"]
    jobs = load_jobs()
    jmap = dict((j.get("id"), j) for j in jobs)
    day0 = max(local_midnight(now), w["watch_start"])
    runs = [r for r in w["runs"] if r["end"] >= day0]
    bad = [r for r in runs if not r["clean"]]
    weekly, monthly, cov, todo = coverage_info(w, jobs, cfg)
    open_f, _, issue_refs = _issue_lines(w, day0)
    # Log findings are not listed with the other issues: the 📜 Hermes logs digest below is
    # their one place (a short summary, or nothing when they do not deserve a look).
    log_refs = [f for f in issue_refs if f.get("kind") in ("log", "lograte")]
    issue_refs = [f for f in issue_refs if f.get("kind") not in ("log", "lograte")]
    worst = "red" if any(f["sev"] == "red" for f in open_f) else ("amber" if open_f else "green")
    n = len(open_f)
    desc = {"green": "🟢 **Nothing needs your attention today.**",
            "amber": "🟡 **%d open issue%s to look at.**" % (n, "" if n == 1 else "s"),
            "red": "🔴 **%d open issue%s, including serious ones.**" % (n, "" if n == 1 else "s")}[worst]
    desc += "\nHermes %s → **%s** · upgraded %s" % (w.get("from_version"), w["to_version"], dshort(w["watch_start"]))
    tt, tb = w.get("tokens_today") or {}, (bl or {}).get("tokens") or {}
    s = w.get("sys") or {}
    restarts = [f for f in w["findings"].values() if f.get("kind") in ("svc_restart", "svc_manual", "svc_down")]
    fields = [tile("🏃 Runs today", "**%d**\n%s" % (len(runs), "all clean ✅" if not bad else "%d clean · %d ⚠️" % (len(runs) - len(bad), len(bad)))),
              tile("🧭 Coverage", "**%d/%d**\nweekly jobs done" % (len(cov), len(weekly))),
              tile("🚨 Open issues", "**%d**\n%s" % (n, "none ✅" if not n else "see below")),
              tile("🤖 LLM today", "**%s** tokens · $%.3f\nusual ~%s/day" % (fmt_num(tt.get("tok")), tt.get("usd") or 0, fmt_num(tb.get("tok_mean")))),
              tile("💾 Host", "%s GB disk free\n%s GB RAM free" % ("%.1f" % s["disk_gb"] if s.get("disk_gb") is not None else "?",
                                                                 "%.1f" % ((s.get("mem_mb") or 0) / 1024.0))),
              tile("🔄 Restarts", "%d since upgrade\n%s" % (sum(1 for f in restarts if f["kind"] != "svc_down"),
                                                         "⚠️ a service is down" if any(f["kind"] == "svc_down" and not f.get("resolved_at") for f in restarts) else "services up ✅"))]
    if bad:
        lines = []
        for r in bad[:6]:
            later = any(x["job"] == r["job"] and x["clean"] and x["end"] > r["end"] for x in w["runs"])
            lines.append("• **%s** %s · %s%s" % (jname(jmap, r["job"]), hhmm(r["t"]),
                                                ", ".join(KIND_WORDS.get(k, k) for k in r["kinds"]) or r["status"],
                                                " · ✅ ran cleanly later" if later else ""))
        fields.append(field("⚠️ Runs with problems today", lines))
    gf, shown = grouped_fields(issue_refs, with_since=True)
    if gf:
        fields.append(spacer())
        fields += gf
    if _update_lines(w):
        fields.append(field("✏️ Changed by your updates", _update_lines(w)))
    todo.sort(key=lambda j: parse_ts(j.get("next_run_at")) or 9e18)
    if todo:
        fields.append(field("⏭️ Still to run cleanly", ["• %s · %s" % (j.get("name"), dshort(parse_ts(j.get("next_run_at")))) for j in todo]))
    if monthly:
        bad_imports = set((w.get("smoke") or {}).get("bad") or [])
        fields.append(field("📅 Monthly · import-checked", ["• %s · %s · next %s" % (
            j.get("name"), "❌ imports" if j.get("name") in bad_imports else "✅ imports", dshort(parse_ts(j.get("next_run_at")))) for j in monthly]))
    fields.append(field("⚡ Performance", ["• " + x for x in _perf_lines(w, bl, runs, cfg, jmap)]))
    log_lines, log_shown = _log_lines(w, bl, cfg, day0, log_refs)
    fields.append(field("📜 Hermes logs", ["• " + x for x in log_lines]))
    other = _other_lines(w, day0)
    if other:
        fields.append(field("🔍 Other observations", ["• " + x for x in other]))
    w["_eod_shown"] = shown + log_shown
    return {"title": "%s📋 Post-upgrade watch · day %d" % ("[TEST] " if w.get("test") else "", day_n(w, now)),
            "description": desc, "color": COLORS[worst], "fields": budget_fields(fields),
            "footer": {"text": "Ends when every weekly job has run cleanly — %s at the latest · upgrade-monitor %s" % (dshort(w["cap_at"]), VERSION)},
            "timestamp": iso_utc(now)}


def build_wrapup(st, bl, cfg, now, why):
    w = st["watch"]
    jobs = load_jobs()
    jmap = dict((j.get("id"), j) for j in jobs)
    weekly, monthly, cov, todo = coverage_info(w, jobs, cfg)
    runs = w["runs"]
    raised = [f for f in w["findings"].values() if f.get("sev") in ("amber", "red")]
    still = [f for f in raised if not f.get("resolved_at") and f.get("kind") != "log"]
    tag = "[TEST] " if w.get("test") else ""
    if why == "all":
        title = "%s✅ Post-upgrade watch complete" % tag
        desc = "**Hermes %s → %s**\nAll %d weekly jobs ran cleanly. Monitoring is paused until the next upgrade." % (
            w.get("from_version"), w["to_version"], len(weekly))
    else:
        title = "%s⏹️ Post-upgrade watch ended at the %d-day cap" % (tag, cfg["cap_days"])
        desc = "**Hermes %s → %s**\n%d/%d weekly jobs ran cleanly. Monitoring is paused until the next upgrade." % (
            w.get("from_version"), w["to_version"], len(cov), len(weekly))
    color = COLORS["green"] if (why == "all" and not still) else COLORS["amber"]
    since = w.get("last_eod_at") or w["watch_start"]
    recent = [r for r in runs if r["end"] >= since]
    fields = [tile("⏱️ Took", "**%s**" % fmt_dur(now - w["watch_start"])),
              tile("🏃 Runs", "**%d**\n%d clean" % (len(runs), sum(1 for r in runs if r["clean"]))),
              tile("🚨 Issues", "**%d** raised\n%d still open" % (len(raised), len(still))),
              tile("🕚 Since last summary", "%d runs · %d clean" % (len(recent), sum(1 for r in recent if r["clean"])))]
    if todo:
        fields.append(field("⏭️ Never ran cleanly", ["• %s" % (j.get("name") or j["id"]) for j in todo]))
    if still:
        gf, _ = grouped_fields(still)
        fields += [spacer()] + gf
    if _update_lines(w):
        fields.append(field("✏️ Changed by your updates", _update_lines(w)))
    fields.append(field("⚡ Performance vs %s" % (w.get("from_version") or "before"), ["• " + x for x in _perf_lines(w, bl, runs, cfg, jmap)]))
    if monthly:
        bad_imports = set((w.get("smoke") or {}).get("bad") or [])
        fields.append(field("📅 Not exercised (monthly)", ["• %s · next %s · %s" % (
            j.get("name"), dshort(parse_ts(j.get("next_run_at"))), "❌ imports" if j.get("name") in bad_imports else "✅ imports") for j in monthly]))
    return {"title": title, "description": desc, "color": color, "fields": budget_fields(fields),
            "footer": {"text": "upgrade-monitor %s · re-arms automatically at the next Hermes upgrade" % VERSION},
            "timestamp": iso_utc(now)}


def emit(w, cfg, text=None, embeds=(), dry=False):
    """Post via the bot's REST API (to #alerts, or #playground for a test watch), so alerts don't
    depend on the Hermes delivery path being monitored. If a post fails, its text goes to stdout,
    which the cron job delivers to #alerts as a backup."""
    embeds = [e for e in (embeds or []) if e]
    if dry:
        if text:
            print(text)
        for e in embeds:
            print(embed_to_text(e, limit=6000))
            print()
        return
    ch = out_channel(w, cfg)
    fallback = []
    if text:
        ok, note = discord_post(ch, content=text)
        log("post text to %s: %s" % (ch, note))
        if not ok:
            fallback.append(text)
    for e in embeds:
        ok, note = discord_post(ch, embed=e)
        log("post embed to %s: %s" % (ch, note))
        if not ok:
            room = max(600, 1900 - sum(len(x) + 2 for x in fallback))
            fallback.append(embed_to_text(e, limit=room))
    if fallback and not w.get("test"):
        print("\n\n".join(fallback)[:1990])   # Hermes delivers stdout to #alerts as a backup path
    sys.stdout.flush()


# ---------------------------------------------------------------- commands

def cmd_sentinel(cfg):
    now = time.time()
    posts = []
    with StateLock():
        st = load_state()
        cur = read_version(cfg)
        maybe_sample(st, cfg, cur, now)
        if cur is None:
            log("sentinel: cannot read the Hermes version")
            save_state(st)
            return 0
        if st.get("last_seen") is None:
            st["last_seen"] = cur
            flat = config_flat()
            if flat is not None:
                save_json(CONFIG_SNAPSHOT, flat)
            st["plugins_snapshot"] = plugin_versions()
            log("sentinel initialised at %s (%s)" % (cur["version"], cur["commit"][:10]))
            save_state(st)
            return 0
        jobs = load_jobs()
        run_now = False
        if cur["commit"] != st["last_seen"]["commit"]:
            ok, why = upgrade_settled(cfg, cur)
            if ok:
                do_arm(st, cfg, cur, cur.get("head_moved_at") or now, "upgrade",
                       coverage_start=gateway_info(cfg).get("start"))
                run_now = True
            else:
                p = st.get("pending")
                if not p or p.get("commit") != cur["commit"]:
                    p = st["pending"] = {"commit": cur["commit"], "version": cur["version"], "since": now, "alerted": False}
                    log("version change to %s seen; waiting: %s" % (cur["version"], why))
                p["why"] = why
                if not p["alerted"] and now - p["since"] > cfg["pending_alert_minutes"] * 60:
                    posts.append((cfg["alert_channel"],
                                  "🚨 Hermes changed version (%s → %s, seen %s) but the post-upgrade watch can't start: %s "
                                  "(for %s now)." % (st["last_seen"]["version"], cur["version"], hhmm(p["since"]), why,
                                                     fmt_dur(now - p["since"]))))
                    p["alerted"] = True
        else:
            st["pending"] = None
            if st.get("phase") == "idle":
                flat = config_flat()
                if flat is not None and flat != load_json(CONFIG_SNAPSHOT, None, own=True):
                    save_json(CONFIG_SNAPSHOT, flat)
                st["plugins_snapshot"] = plugin_versions()
        if st.get("phase") == "armed" and st.get("watch"):
            posts += watchdog(st, cfg, jobs, now)
        trigger, notes = reconcile(st, cfg, jobs, now, run_now=run_now)
        posts += [(cfg["alert_channel"], n) for n in notes]
        save_state(st)
    if trigger:
        trigger_run(cfg, trigger)   # after releasing the lock: the triggered check needs it
    for ch, msg in posts:
        body = re.sub(r"^🚨 Post-upgrade watch: ", "", msg)
        ok, note = discord_post(ch, embed={"title": "🚨 Post-upgrade watch · sentinel", "description": body,
                                           "color": COLORS["red"], "timestamp": iso_utc(time.time()),
                                           "footer": {"text": "Posted directly by the crontab sentinel"}})
        log("sentinel direct post: %s — %s" % (note, msg[:80]))
    return 0


def _pause_jobs(cfg):
    mj = monitor_jobs(load_jobs(), cfg)
    for kind, j in mj.items():
        if j and job_enabled(j):
            rc, out, err = hermes(cfg, "cron", "pause", j["id"])
            log("self-pause %s: rc=%s %s" % (kind, rc, redact(out + err, 120)))


def cmd_check(cfg, dry=False):
    now = time.time()
    with StateLock():
        st = load_state()
        if st.get("phase") != "armed" or not st.get("watch"):
            return 0
        if dry:
            st = copy.deepcopy(st)
        w = st["watch"]
        bl = load_json(BASELINE_FILE, {}, own=True)
        first = not w.get("start_notice_sent")
        evaluate(st, bl, cfg, now, smoke_due=True if first else None)
        alerts = pending_alerts(w)[:cfg["thresholds"]["max_alert_lines"]]
        embeds = [start_embed(st, cfg, now, alerts)] if first else ([alert_embed(st, alerts, cfg, now)] if alerts else [])
        done, why = completion_state(w, cfg, now)
        wrap = build_wrapup(st, bl, cfg, now, why) if done else None
        mark_alerted(grouped_fields(alerts)[1], now, w)
        w["start_notice_sent"] = True
        w["last_check_at"] = now
        wsnap = dict(w)
        if done and not dry:
            finish_watch(st, why, now)
        if not dry:
            save_state(st)
    emit(wsnap, cfg, embeds=embeds + ([wrap] if wrap else []), dry=dry)
    if done and not dry:
        _pause_jobs(cfg)
    return 0


def in_window(now, window):
    t = time.strftime("%H:%M", time.localtime(now))
    return window[0] <= t <= window[1]


def cmd_eod(cfg, force=False, dry=False):
    now = time.time()
    if not force and not in_window(now, cfg["eod_window"]):
        return 0
    with StateLock():
        st = load_state()
        if st.get("phase") != "armed" or not st.get("watch"):
            return 0
        if dry:
            st = copy.deepcopy(st)
        w = st["watch"]
        bl = load_json(BASELINE_FILE, {}, own=True)
        evaluate(st, bl, cfg, now)
        embed = build_eod(st, bl, cfg, now)
        shown = set(id(f) for f in w.pop("_eod_shown", []))
        mark_alerted([f for f in pending_alerts(w) if id(f) in shown], now, w)
        for n in (w.get("updates") or {}).values():
            n["announced"] = True
        w["last_eod_at"] = now
        w["eod_count"] = (w.get("eod_count") or 0) + 1
        wsnap = dict(w)
        if not dry:
            save_state(st)
    emit(wsnap, cfg, embeds=[embed], dry=dry)
    return 0


def cmd_arm(cfg, test=False):
    now = time.time()
    with StateLock():
        st = load_state()
        cur = read_version(cfg)
        if cur is None:
            print("cannot read the Hermes version")
            return 1
        if st.get("last_seen") is None:
            st["last_seen"] = cur
        if st.get("phase") != "armed":
            st["last_seen"] = dict(cur)
        do_arm(st, cfg, cur, now, "manual", test=test)
        trigger, _ = reconcile(st, cfg, load_jobs(), now, run_now=True)
        save_state(st)
    if trigger:
        trigger_run(cfg, trigger)
    w = st["watch"]
    print("armed: %s · watch_start %s · cap %s · test=%s" % (w["to_version"], dshort(w["watch_start"]), dshort(w["cap_at"]), w["test"]))
    return 0


def cmd_disarm(cfg, reason):
    now = time.time()
    with StateLock():
        st = load_state()
        if st.get("watch"):
            finish_watch(st, "disarmed: %s" % reason, now)
        st["phase"] = "idle"
        reconcile(st, cfg, load_jobs(), now)
        save_state(st)
    print("disarmed")
    return 0


def cmd_resend_start(cfg, dry=False):
    """Post the current watch's start notice again (e.g. after a layout change). State untouched."""
    st = load_state()
    if st.get("phase") != "armed" or not st.get("watch"):
        print("no watch is armed")
        return 1
    w = st["watch"]
    embed = start_embed(st, cfg, time.time(), [])
    if dry:
        print(embed_to_text(embed, limit=6000))
        return 0
    ok, note = discord_post(out_channel(w, cfg), embed=embed)
    print("resend start notice to %s: %s" % (out_channel(w, cfg), note))
    return 0 if ok else 1


def cmd_status(cfg):
    st = load_state()
    jobs = load_jobs()
    mj = monitor_jobs(jobs, cfg)
    print("phase: %s · last seen %s (%s)" % (st.get("phase"), (st.get("last_seen") or {}).get("version"),
                                            ((st.get("last_seen") or {}).get("commit") or "")[:10]))
    if st.get("pending"):
        p = st["pending"]
        print("pending version change: %s since %s — %s" % (p.get("version"), dshort(p.get("since")), p.get("why")))
    for kind, j in mj.items():
        print("job %-5s %s" % (kind, "%s %s next=%s last=%s %s" % (j["id"], "enabled" if job_enabled(j) else "paused",
                                                                   j.get("next_run_at"), j.get("last_run_at"), j.get("last_status"))
                                if j else "MISSING (run install)"))
    rc, out, _ = run_cmd(["crontab", "-l"], timeout=10)
    print("crontab sentinel: %s" % ("present" if "upgrade_monitor.py sentinel" in out else "MISSING"))
    print("samples: %d · last %s" % (len(load_samples()), dshort(st.get("sample_last"))))
    w = st.get("watch")
    if w:
        weekly, monthly, cov, todo = coverage_info(w, jobs, cfg)
        print("watch: %s → %s · day %d · started %s · cap %s · test=%s" % (w["from_version"], w["to_version"], day_n(w, time.time()),
                                                                         dshort(w["watch_start"]), dshort(w["cap_at"]), w.get("test")))
        print("coverage %d/%d · still to run: %s" % (len(cov), len(weekly), ", ".join(j.get("name") for j in todo)))
        for f in sorted(w["findings"].values(), key=lambda f: -SEV_RANK[f["sev"]]):
            print("  %s %s%s" % (EMOJI[f["sev"]], f["title"], " (cleared %s)" % dshort(f["resolved_at"]) if f.get("resolved_at") else ""))
        for n in (w.get("updates") or {}).values():
            print("  ✏️ %s: set aside (%s), %s update %s" % (n["name"], ", ".join(n["kinds"]),
                                                             "proven by the" if n["proven"] else "timed with the", n["label"]))
    for h in (st.get("history") or [])[-3:]:
        print("history: %s → %s %s – %s (%s, %d runs, %d issues)" % (h["from"], h["to"], dshort(h["start"]), dshort(h["end"]),
                                                                     h["why"], h["runs"], h["issues"]))
    return 0


def cmd_simulate(cfg, since, post_test=False, verbose=False):
    ws = time.mktime(time.strptime(since, "%Y-%m-%d %H:%M"))
    now = time.time()
    cur = read_version(cfg) or {"commit": "0" * 40, "version": "unknown", "head_moved_at": ws}
    bl = build_baseline(cfg, ws, cur["version"], cur["commit"])
    st = new_state()
    st["last_seen"] = cur
    st["watch"] = make_watch(cfg, cur, ws, "manual", cur["version"], cur["commit"], test=True)
    st["phase"] = "armed"
    w = st["watch"]
    w["units"] = {}
    evaluate(st, bl, cfg, now, smoke_due=True)
    if verbose:
        jmap = dict((j.get("id"), j) for j in load_jobs())
        print("== baseline (%d days before %s)" % (cfg["baseline_days"], dshort(ws)))
        for jid, b in sorted(bl["jobs"].items(), key=lambda kv: jname(jmap, kv[0])):
            print("  %-40s runs=%3d dur_med=%-7s p95=%-7s outs=%3d silent=%s size_p10=%s markers=%s" % (
                jname(jmap, jid)[:40], b["runs"], fmt_dur(b["dur_med"]) if b["dur_med"] else "-",
                fmt_dur(b["dur_p95"]) if b["dur_p95"] else "-", b["outs"],
                "%.2f" % b["silent_rate"] if b["silent_rate"] is not None else "-",
                int(b["size_p10"]) if b["size_p10"] else "-", b["markers"]))
        print("  logs: %d signatures over %.1f days · tokens/day %s · rss_ref %s · cpu_med %s" % (
            len(bl["logs"]["sigs"]), bl["logs"]["span_days"], fmt_num(bl["tokens"]["tok_mean"]), bl["rss_ref"], bl["cpu_med"]))
        print("== runs since %s: %d" % (dshort(ws), len(w["runs"])))
    alerts = pending_alerts(w)[:cfg["thresholds"]["max_alert_lines"]]
    first = start_embed(st, cfg, now, alerts)
    print("== start notice (with the alerts that would fire)\n" + embed_to_text(first, limit=6000))
    embed = build_eod(st, bl, cfg, now)
    print("\n== EOD summary\n" + embed_to_text(embed, limit=6000))
    done, why = completion_state(w, cfg, now)
    print("\n== complete: %s %s" % (done, why or ""))
    if post_test:
        print("post start:", discord_post(cfg["test_channel"], embed=first))
        if alerts:
            print("post alert:", discord_post(cfg["test_channel"], embed=alert_embed(st, alerts, cfg, now)))
        print("post embed:", discord_post(cfg["test_channel"], embed=embed))
        if done:
            print("post wrap-up:", discord_post(cfg["test_channel"], embed=build_wrapup(st, bl, cfg, now, why)))
    return 0


def cmd_install(cfg, dry=False):
    jobs = load_jobs()
    mj = monitor_jobs(jobs, cfg)
    deliver = "discord:%s" % cfg["alert_channel"]
    specs = [("check", cfg["check_schedule"], cfg["check_name"], cfg["check_script"]),
             ("eod", cfg["eod_schedule"], cfg["eod_name"], cfg["eod_script"])]
    for kind, sched, name, script in specs:
        if mj.get(kind):
            print("job %s exists: %s" % (kind, mj[kind]["id"]))
            continue
        if not os.path.exists(os.path.join(H, "scripts", script)):
            print("ERROR: %s not deployed yet" % script)
            return 1
        argv = ["cron", "create", sched, "--name", name, "--script", script, "--no-agent", "--deliver", deliver,
                "--interpreter", cfg["job_interpreter"], "--catch-up", "off", "--no-wrap-response", "--paused",
                "--paused-reason", "upgrade-monitor: idle until the next Hermes upgrade"]
        if dry:
            print("would run: hermes " + " ".join(argv))
            continue
        rc, out, err = hermes(cfg, *argv)
        print("create %s: rc=%s %s" % (kind, rc, (out + err).strip()[-300:]))
        if rc != 0:
            return 1
    line = "%s /usr/bin/python3 %s sentinel >> %s 2>&1" % (cfg["sentinel_cron"], os.path.abspath(__file__),
                                                         os.path.join(STATE_DIR, "sentinel.log"))
    rc, cur, _ = run_cmd(["crontab", "-l"], timeout=10)
    cur = cur if rc == 0 else ""
    if "upgrade_monitor.py sentinel" in cur:
        print("crontab line present")
    elif dry:
        print("would add crontab line: " + line)
    else:
        os.makedirs(STATE_DIR, exist_ok=True)
        with open(os.path.join(STATE_DIR, "crontab.before-install"), "w") as f:
            f.write(cur)
        new = cur.rstrip("\n") + "\n# hermes-upgrade-monitor sentinel (post-upgrade watch; see the skill's SKILL.md)\n" + line + "\n"
        rc, out, err = run_cmd(["crontab", "-"], timeout=10, inp=new)
        print("crontab updated: rc=%s %s" % (rc, err.strip()))
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(prog="upgrade_monitor.py", description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd")
    sub.add_parser("sentinel")
    p = sub.add_parser("check")
    p.add_argument("--dry-run", action="store_true")
    p = sub.add_parser("eod")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--force", action="store_true", help="run outside the 23:15-23:59 window")
    sub.add_parser("status")
    p = sub.add_parser("resend-start", help="post the armed watch's start notice again")
    p.add_argument("--dry-run", action="store_true")
    p = sub.add_parser("arm")
    p.add_argument("--test", action="store_true", help="send every post to the playground channel")
    p = sub.add_parser("disarm")
    p.add_argument("--reason", default="by hand")
    p = sub.add_parser("simulate")
    p.add_argument("--since", required=True, help="'YYYY-MM-DD HH:MM' local time the pretend upgrade happened")
    p.add_argument("--post-test", action="store_true")
    p.add_argument("-v", "--verbose", action="store_true")
    p = sub.add_parser("install")
    p.add_argument("--dry-run", action="store_true")
    a = ap.parse_args(argv)
    cfg = load_config()
    if a.cmd == "sentinel":
        return cmd_sentinel(cfg)
    if a.cmd == "check":
        return cmd_check(cfg, dry=a.dry_run)
    if a.cmd == "eod":
        return cmd_eod(cfg, force=a.force, dry=a.dry_run)
    if a.cmd == "status":
        return cmd_status(cfg)
    if a.cmd == "resend-start":
        return cmd_resend_start(cfg, dry=a.dry_run)
    if a.cmd == "arm":
        return cmd_arm(cfg, test=a.test)
    if a.cmd == "disarm":
        return cmd_disarm(cfg, a.reason)
    if a.cmd == "simulate":
        return cmd_simulate(cfg, a.since, post_test=a.post_test, verbose=a.verbose)
    if a.cmd == "install":
        return cmd_install(cfg, dry=a.dry_run)
    ap.print_help()
    return 2


if __name__ == "__main__":
    sys.exit(main())
