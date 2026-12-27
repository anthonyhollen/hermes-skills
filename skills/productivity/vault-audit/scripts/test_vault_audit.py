#!/usr/bin/env python3
"""test_vault_audit.py — offline regression suite for vault_audit.py.

Every case builds a throwaway HERMES_HOME under a temp dir (never ~/.hermes), loads a
FRESH copy of the engine against it, and stubs the network — nothing touches the real
vault, cron output or Discord. One case per bug fixed in a tune-up.

    python3 test_vault_audit.py            # engine = the vault_audit.py next to this file
    VAULT_AUDIT_ENGINE=/path/to/vault_audit.py python3 test_vault_audit.py
"""
import atexit, importlib.util, io, json, os, shutil, subprocess, sys, tempfile, time, urllib.error
from contextlib import redirect_stdout, redirect_stderr

HERE = os.path.dirname(os.path.abspath(__file__))
ENGINE = os.environ.get("VAULT_AUDIT_ENGINE") or os.path.join(HERE, "vault_audit.py")
WRAPPER = os.environ.get("VAULT_AUDIT_WRAPPER") or os.path.join(HERE, "vault_audit_cron.py")
REAL = os.path.realpath(os.path.expanduser("~/.hermes"))
RESULTS = []
ROOT = os.path.realpath(tempfile.mkdtemp(prefix="va-suite-"))   # every throwaway home lives here; removed at exit


def _cleanup():
    for d, _subs, _files in os.walk(ROOT):          # a test may have left a dir unreadable
        try:
            os.chmod(d, 0o755)
        except OSError:
            pass
    shutil.rmtree(ROOT, ignore_errors=True)


atexit.register(_cleanup)

JOBS = [
    {"id": "aaaaaaaaaa01", "name": "Morning Thing", "schedule": {"kind": "cron", "expr": "25 7 * * 2,3,4"},
     "script": "morning.py", "enabled": True, "paused_at": None},
    {"id": "bbbbbbbbbb02", "name": "Paused Thing", "schedule": {"kind": "cron", "expr": "0 18 * * *"},
     "script": "paused.py", "enabled": False, "paused_at": "2026-06-07T23:51:25+08:00"},
    {"id": "cccccccccc03", "name": "Hourly", "schedule": {"kind": "cron", "expr": "0 * * * *"},
     "script": "hourly.py", "enabled": True, "paused_at": None},
]
ROUTINES = """# Routines

Scheduled jobs - **2 active + 1 paused**.

| ID | Name | Schedule (SGT) | Script | Skill / deliver |
|----|------|----------------|--------|-----------------|
| `aaaaaaaaaa01` | Morning Thing | Tue/Wed/Thu 07:25 (`25 7 * * 2,3,4`) | morning.py | [[Ops]] |
| `bbbbbbbbbb02` | Paused Thing **[PAUSED]** | 18:00 (`0 18 * * *`) | paused.py | [[Ops]] |
| `cccccccccc03` | Hourly | every hour, 24/7 (`0 * * * *`) | hourly.py | [[Ops]] |
"""
OPS = """# Ops
## Models / profiles
- `default` (active): **`model-a`**
- `fallback`: **`model-b`**
- `pro` (alias "pro"): `model-p`
- `curator.enabled: false`
Home channel 1000000000000000001.
"""


def make_home(jobs=JOBS, routines=ROUTINES, extra_notes=None, out_dirs=None):
    root = os.path.realpath(tempfile.mkdtemp(prefix="va-test-", dir=ROOT))
    assert not root.startswith(REAL)
    h = os.path.join(root, "hh")
    v = os.path.join(h, "memories", "ObsidianHam")
    for d in ["scripts", "cron/output", "profiles/pro", "skills/.archive/old-skill",
              "skills/email-gmail-triage", "skills/cat/tool", "memories/ObsidianHam/Hermes Agent/Skills",
              "memories/ObsidianHam/People"]:
        os.makedirs(os.path.join(h, d), exist_ok=True)
    w = lambda p, t: open(os.path.join(h, p), "w", encoding="utf-8").write(t)
    w("config.yaml", "model:\n  default: model-a\n  fallback: model-b\ncurator:\n  enabled: false\n")
    w("profiles/pro/config.yaml", "model:\n  default: model-p\n")
    w(".env", "DISCORD_BOT_TOKEN=FAKE.TOKEN.X\nDISCORD_HOME_CHANNEL=1000000000000000001\nSOME_API_KEY=x\n")
    if jobs is not None:
        w("cron/jobs.json", json.dumps({"jobs": jobs}, indent=1))
    for d in (out_dirs if out_dirs is not None else [j["id"] for j in jobs or []]):
        os.makedirs(os.path.join(h, "cron/output", d), exist_ok=True)
    w("skills/cat/tool/SKILL.md", "---\nname: tool\nversion: 1.2.0\n---\n")
    w("skills/email-gmail-triage/SKILL.md", "---\nname: email-gmail-triage\nversion: 2.1.0\n---\n"
      "**VIP senders:** `mom@example.com` (Mom)\n")
    notes = {
        "Hermes Agent/Operations.md": OPS,
        "Hermes Agent/Decisions.md": "# Decisions\n- `curator.enabled: false`\n",
        "Hermes Agent/Routines.md": routines,
        "Hermes Agent/API Reference.md": "# API\n- `SOME_API_KEY`\n",
        "Hermes Agent/Skills/Skills MOC.md": "# MOC\n## Built by Ham\n- [[Tool]]\n\n## Bundled / Hermes Agent\n\n"
                                            "## Archived (in skills/.archive/)\n- `old-skill`\n",
        "Hermes Agent/Skills/Tool.md": "**Built by Ham.** Skill: `~/.hermes/skills/cat/tool` (v1.2.0).\n",
        "People/Anthony (Ham).md": "# Ham\nVIP `mom@example.com`. Channel 1000000000000000001.\n## Family\n- Mom mom@example.com\n",
        "Home.md": "[[Ops]] [[Routines]] [[Tool]] [[Ham]]\n",
        "Ops.md": "x\n", "Ham.md": "x\n",
    }
    notes.update(extra_notes or {})
    for rel, t in notes.items():
        if t is not None:
            os.makedirs(os.path.dirname(os.path.join(v, rel)), exist_ok=True)
            w(os.path.join("memories/ObsidianHam", rel), t)
    w("scripts/learned_rules.json", '{"rules": []}')
    return h


def load(home, engine=ENGINE):
    os.environ["HERMES_HOME"] = home
    spec = importlib.util.spec_from_file_location("va_%d" % time.monotonic_ns(), engine)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def run(home, argv, post=None):
    """main(argv) on a fresh engine; returns (rc, stdout, stderr, module). `post` stubs _post_chunk."""
    m = load(home)
    calls = []
    if post is not None:
        def fake(url, token, chunk, *a, **k):
            calls.append(chunk)
            return post(len(calls))
        m._post_chunk = fake
    m.post_calls = calls
    o, e = io.StringIO(), io.StringIO()
    saved = m.urllib.request.urlopen
    m.urllib.request.urlopen = _no_network
    try:
        with redirect_stdout(o), redirect_stderr(e):
            rc = m.main(argv)
    finally:
        m.urllib.request.urlopen = saved
    return rc, o.getvalue(), e.getvalue(), m


def _no_network(*a, **k):
    raise AssertionError("test tried to reach the network")


def case(fn):
    try:
        fn()
        RESULTS.append((fn.__name__, True, ""))
    except Exception as ex:
        RESULTS.append((fn.__name__, False, "%s: %s" % (type(ex).__name__, ex)))
    return fn


def vpath(h, rel):
    return os.path.join(h, "memories", "ObsidianHam", rel)


# ---------- H1: orphan cleanup must never act on unknown ground truth ----------
MOC = "Hermes Agent/Skills/Skills MOC.md"


def review_home():
    """A home whose one finding can't be fixed automatically (curator flipped against the decision)."""
    h = make_home()
    open(os.path.join(h, "config.yaml"), "w").write("model:\n  default: model-a\n  fallback: model-b\ncurator:\n  enabled: true\n")
    return h


def routines_of(h):
    return open(vpath(h, "Hermes Agent/Routines.md")).read()


def moc_of(h):
    return open(vpath(h, MOC)).read()


def fix_twice(h):
    """--fix, then --fix again: the second run must find nothing left to change."""
    rc, out, err, m = run(h, ["--fix"])
    assert "did not hold" not in out and "raised" not in out, out
    rc2, out2, err2, m2 = run(h, ["--fix"])
    assert "Vault in sync" in out2, "not stable: " + out2
    return out, out2


def snapshot(h):
    v = os.path.join(h, "memories", "ObsidianHam")
    return {os.path.relpath(os.path.join(d, f), v): open(os.path.join(d, f), encoding="utf-8").read()
            for d, _, fs in os.walk(v) for f in fs if ".bak-" not in f}


def job(i, name, expr, script, **kw):
    return dict({"id": i, "name": name, "schedule": {"kind": "cron", "expr": expr}, "script": script, "enabled": True}, **kw)


def skill(h, rel, author="ham", version="1.0.0", desc="Does a thing. More detail here."):
    os.makedirs(os.path.join(h, "skills", rel, "scripts"), exist_ok=True)
    open(os.path.join(h, "skills", rel, "SKILL.md"), "w").write(
        "---\nname: %s\nversion: %s\nauthor: %s\ndescription: %s\n---\n" % (os.path.basename(rel), version, author, desc))


def seen(h, **exprs):
    """What earlier audit runs saw, as the state file records it."""
    open(os.path.join(h, "scripts", ".vault_audit_state.json"), "w").write(json.dumps({"runs": [], "schedules": exprs}))


TOOL = "Hermes Agent/Skills/Tool.md"
HEAD = "**Built by Ham.** Skill: `~/.hermes/skills/cat/tool` (v1.2.0).\n"


def note_of(h, rel=TOOL):
    return open(vpath(h, rel), encoding="utf-8").read()


def moved(expr, i=0):
    jobs = [dict(j) for j in JOBS]
    jobs[i] = dict(jobs[i], schedule={"kind": "cron", "expr": expr})
    return jobs


@case
def unreadable_jobs_json_deletes_nothing():
    for variant in ("bare_list", "control_char", "missing", "empty_obj", "truncated"):
        h = make_home(out_dirs=["aaaaaaaaaa01", "bbbbbbbbbb02", "cccccccccc03", "dddddddddd04"])
        p = os.path.join(h, "cron/jobs.json")
        orig = open(p).read()
        if variant == "bare_list":
            json.dump(JOBS, open(p, "w"))
        elif variant == "control_char":
            open(p, "w").write(orig.replace('"Hourly"', '"Hour\tly"'))
        elif variant == "missing":
            os.remove(p)
        elif variant == "empty_obj":
            open(p, "w").write("{}")
        else:
            open(p, "w").write(orig[:40])
        rc, out, err, m = run(h, ["--fix"])
        left = sorted(os.listdir(os.path.join(h, "cron/output")))
        if variant in ("bare_list", "control_char"):   # Hermes reads these fine, so must we
            assert left == ["aaaaaaaaaa01", "bbbbbbbbbb02", "cccccccccc03"], (variant, left)
        else:
            assert len(left) == 4, (variant, left)
            assert "missing, unreadable" in out or "lists no jobs" in out, (variant, out)


@case
def orphan_quarantined_not_deleted_and_non_job_dirs_ignored():
    h = make_home(out_dirs=["aaaaaaaaaa01", "bbbbbbbbbb02", "cccccccccc03", "dddddddddd04", ".git", "archive-2026"])
    os.symlink(os.path.join(h, "cron/output/aaaaaaaaaa01"), os.path.join(h, "cron/output/eeeeeeeeee05"))
    rc, out, err, m = run(h, ["--fix"])
    left = sorted(os.listdir(os.path.join(h, "cron/output")))
    assert "dddddddddd04" not in left and ".git" in left and "archive-2026" in left and "eeeeeeeeee05" in left, left
    trash = os.path.join(h, "scripts/.vault_audit_orphans", m.TS, "dddddddddd04")
    assert os.path.isdir(trash), "orphan not quarantined"


@case
def bulk_orphaning_refused():
    many = ["%012x" % (0xd00000000000 + i) for i in range(5)]
    h = make_home(out_dirs=["aaaaaaaaaa01", "bbbbbbbbbb02", "cccccccccc03"] + many)
    rc, out, err, m = run(h, ["--fix"])
    assert len(os.listdir(os.path.join(h, "cron/output"))) == 8 and "too many" in out, out


# ---------- H2: the backup of a stale note must survive its own run ----------
@case
def backup_of_old_note_survives_prune():
    h = make_home(extra_notes={"Hermes Agent/Skills/Tool.md": "**Built by Ham.** Skill: `~/.hermes/skills/cat/tool` (v1.0.0).\n"})
    p = vpath(h, "Hermes Agent/Skills/Tool.md")
    old = time.time() - 90 * 86400
    os.utime(p, (old, old))
    rc, out, err, m = run(h, ["--fix"])
    assert os.path.exists(p + ".bak-audit-" + m.TS), "fresh backup was pruned"
    assert "(v1.2.0)" in open(p).read()


@case
def prune_by_name_timestamp():
    h = make_home()
    d = vpath(h, "Hermes Agent")
    old_named = os.path.join(d, "Ops.md.bak-audit-20200101_000000")
    new_named = os.path.join(d, "Ops.md.bak-audit-%s" % time.strftime("%Y%m%d_%H%M%S", time.localtime(time.time() - 86400)))
    for p in (old_named, new_named):
        open(p, "w").write("x")
        os.utime(p, (0, 0))                  # ancient mtime on BOTH — only the name decides
    run(h, ["--fix"])
    assert not os.path.exists(old_named) and os.path.exists(new_named)


# ---------- M1: no silent false-clean ----------
@case
def symlinked_home_still_audits():
    h = make_home(jobs=JOBS + [{"id": "ffffffffff06", "name": "New", "schedule": {"expr": "0 9 * * *"},
                                "script": "n.py", "enabled": True}])
    link = h + "-link"
    os.symlink(h, link)
    rc, out, err, m = run(link, [])
    assert "ffffffffff06" in out and "escape" not in out, out


@case
def missing_core_note_is_reported():
    h = make_home(extra_notes={"Hermes Agent/Routines.md": None})
    os.remove(vpath(h, "Hermes Agent/Routines.md")) if os.path.exists(vpath(h, "Hermes Agent/Routines.md")) else None
    rc, out, err, m = run(h, [])
    assert "Routines.md" in out and "not verified" in out and "in sync" not in out, out


@case
def missing_model_anchor_is_reported():
    h = make_home(extra_notes={"Hermes Agent/Operations.md": OPS.replace("**`model-a`**", "`model-a`")})
    rc, out, err, m = run(h, [])
    assert "could not find the `default` model line" in out, out


# ---------- M2/M3/M4: Routines table ----------
@case
def stale_gloss_time_fixed_with_expr():
    r = ROUTINES.replace("07:25 (`25 7 * * 2,3,4`)", "07:28 (`28 7 * * 2,3,4`)")
    h = make_home(routines=r)
    rc, out, err, m = run(h, ["--fix"])
    t = open(vpath(h, "Hermes Agent/Routines.md")).read()
    assert "07:25 (`25 7 * * 2,3,4`)" in t, t


@case
def stale_gloss_time_alone_fixed():
    h = make_home(routines=ROUTINES.replace("07:25 (`25", "07:28 (`25"))
    rc, out, err, m = run(h, ["--fix"])
    assert "07:25 (`25 7" in open(vpath(h, "Hermes Agent/Routines.md")).read()


@case
def am_pm_gloss_left_alone():
    h = make_home(routines=ROUTINES.replace("07:25 (`25", "7:28am (`25"))          # wrong am/pm time
    fix_twice(h)
    assert "Tue/Wed/Thu 07:25 (`25 7 * * 2,3,4`)" in routines_of(h) and "7:28am" not in routines_of(h)


@case
def two_drifts_one_row_both_applied():
    jobs = [dict(JOBS[0], enabled=False, paused_at="2026-09-01T00:00:00+08:00", schedule={"expr": "35 7 * * 2,3,4"})] + JOBS[1:]
    h = make_home(jobs=jobs)
    run(h, ["--fix"])
    row = [l for l in open(vpath(h, "Hermes Agent/Routines.md")).read().splitlines() if "aaaaaaaaaa01" in l][0]
    assert "**[PAUSED]**" in row and "07:35 (`35 7 * * 2,3,4`)" in row, row


@case
def script_column_and_header_count():
    h = make_home(routines=ROUTINES.replace("| morning.py |", "| old_morning.py |").replace("2 active + 1", "3 active + 1"))
    rc, out, err, m = run(h, [])
    assert "script old_morning.py -> morning.py" in out and "job count 3 + 1 paused -> 2 active + 1 paused" in out, out
    fix_twice(h)
    assert "| morning.py |" in routines_of(h) and "**2 active + 1 paused**" in routines_of(h)


@case
def escaped_pipe_in_name_cell():
    jobs = [dict(JOBS[0], schedule={"expr": "0 8 * * 2,3,4"})] + JOBS[1:]
    h = make_home(jobs=jobs, routines=ROUTINES.replace("| Morning Thing |", "| Morning \\| Thing |"))
    rc, out, err, m = run(h, [])
    assert "'25 7 * * 2,3,4' -> '0 8 * * 2,3,4'" in out, out


@case
def paused_prose_is_not_the_marker():
    h = make_home(routines=ROUTINES.replace("Paused Thing **[PAUSED]** | 18:00", "Paused Thing | 18:00 (auto-paused off-season)"))
    run(h, ["--fix"])
    row = [l for l in open(vpath(h, "Hermes Agent/Routines.md")).read().splitlines() if "bbbbbbbbbb02" in l][0]
    assert "**[PAUSED]**" in row.split("|")[2], row


@case
def job_refs_in_other_notes():
    tool = "Hermes Agent/Skills/Tool.md"
    extra = {tool: "**Built by Ham.** Skill: `~/.hermes/skills/cat/tool` (v1.2.0).\n"
             "- old cron `abcdef123456` hourly\n- Morning `aaaaaaaaaa01` - `28 7 * * 2,3,4` (Tue/Wed/Thu 07:28)\n"
             "- Hourly `cccccccccc03` - `0 * * * *`\n- Paused `bbbbbbbbbb02` - `0 19 * * *` (19:00)\n- commit `0e427d7aaaaa` fixed it\n"}
    h = make_home(extra_notes=extra)
    seen(h, aaaaaaaaaa01=["28 7 * * 2,3,4"], bbbbbbbbbb02=["0 19 * * *"])
    out, _ = fix_twice(h)
    t = open(vpath(h, tool)).read()
    assert "`abcdef123456` (retired job) hourly" in t, t
    assert "`25 7 * * 2,3,4` (Tue/Wed/Thu 07:25)" in t and "`bbbbbbbbbb02` - `0 18 * * *` (18:00)" in t, t
    assert "- commit `0e427d7aaaaa` fixed it" in t and "- Hourly `cccccccccc03` - `0 * * * *`" in t, t


# ---------- M5/M6: exit codes & the cron contract ----------
def _wrapper_rc(h, post_ok=True, env_extra=None):
    """Run the real wrapper in a subprocess with _post_chunk stubbed (no network)."""
    code = ("import sys,runpy,urllib.request; urllib.request.urlopen=None; sys.path.insert(0,%r); import vault_audit as v; "
            "v._post_chunk=lambda *a,**k: %r; sys.argv=[%r]; runpy.run_path(%r, run_name='__main__')"
            % (os.path.dirname(ENGINE), post_ok, WRAPPER, WRAPPER))
    env = dict(os.environ, HERMES_HOME=h, **(env_extra or {}))
    p = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, timeout=60)
    return p.returncode, p.stdout, p.stderr


@case
def wrapper_exit_and_saved_report():
    h = review_home()                                                            # a review item
    rc, out, err = _wrapper_rc(h, True)
    assert rc == 0 and "curator.enabled" in out, (rc, out, err)                  # routine week: ok + report saved
    rc, out, err = _wrapper_rc(h, False)
    assert rc == 3 and "curator.enabled" in out, (rc, out, err)                  # failed post: error


@case
def missing_home_channel_is_a_failure():
    h = review_home()
    open(os.path.join(h, ".env"), "w").write("DISCORD_BOT_TOKEN=FAKE\nSOME_API_KEY=x\n")
    rc, out, err, m = run(h, ["--post-home", "--quiet"], post=lambda n: True)
    assert rc == 3 and "curator.enabled" in out and not m.post_calls, (rc, out, err)


@case
def post_arg_validated():
    h = make_home()
    rc, out, err, m = run(h, ["--post", "1501742338639401071/../../users/@me"], post=lambda n: True)
    assert rc == 2 and not m.post_calls
    m = load(h)
    assert m._channel_arg("<#1501742338639401071>") == "1501742338639401071"
    assert m._channel_arg("discord:1501742338639401071") == "1501742338639401071"


# ---------- M7/M8 + delivery ----------
class _Clock:
    def __init__(self):
        self.t = 0.0
    def mono(self):
        return self.t
    def sleep(self, s):
        assert s >= 0
        self.t += s


def _delivery(m, script, content="line\n" * 5):
    """Drive the REAL post path with a scripted urlopen + virtual clock; returns (ok, bodies, clock)."""
    bodies, clock = [], _Clock()
    seq = list(script)
    saved = (m.urllib.request.urlopen, m.time.monotonic, m.time.sleep)
    def urlopen(req, timeout=None):
        bodies.append(json.loads(req.data))
        step = seq.pop(0)
        clock.t += 1
        if step == "ok":
            return io.BytesIO(b"{}")
        if step == "timeout":
            raise TimeoutError("read timed out")
        if step == "valueerror":
            raise ValueError("Invalid header value b'Bot SECRETPART'")
        code, body = step
        raise urllib.error.HTTPError(req.full_url, code, "x", {}, io.BytesIO(json.dumps(body).encode()))
    m.urllib.request.urlopen = urlopen
    m.time.monotonic, m.time.sleep = clock.mono, clock.sleep
    err = io.StringIO()
    try:
        with redirect_stderr(err):
            ok = m.post_discord("1501742338639401071", content)
    finally:   # these are the shared stdlib modules — always restore
        m.urllib.request.urlopen, m.time.monotonic, m.time.sleep = saved
    clock.err = err.getvalue()
    return ok, bodies, clock


@case
def retries_reuse_nonce_and_survive_bad_retry_after():
    m = load(make_home())
    ok, bodies, _ = _delivery(m, ["timeout", "ok"])
    assert ok and len(bodies) == 2 and bodies[0]["nonce"] == bodies[1]["nonce"] and bodies[0]["enforce_nonce"]
    for ra in (-1, float("nan"), "junk"):
        m = load(make_home())
        ok, bodies, _ = _delivery(m, [(429, {"retry_after": ra}), "ok"])
        assert ok, ra


@case
def delivery_respects_budget():
    m = load(make_home())
    content = "\n".join("- finding %d %s" % (i, "x" * 80) for i in range(300))   # ~15 messages
    ok, bodies, clock = _delivery(m, ([(429, {"retry_after": 9.0})] * 3 + ["ok"]) * 40, content)
    assert not ok and clock.t <= m.DELIVERY_BUDGET + 31, (ok, clock.t)


@case
def split_counts_utf16():
    m = load(make_home())
    text = "\n".join(["- 📌🇸🇬 " + "🇸🇬" * 40] * 60) + "\n" + "😀" * 3000
    chunks = m._split(text, 1880)
    u16 = lambda c: len(c.encode("utf-16-le")) // 2          # independent of the engine's own counter
    assert chunks and all(u16(c) <= 1880 for c in chunks), max(u16(c) for c in chunks)
    assert "".join(c.replace("\n", "") for c in chunks) == text.replace("\n", "")


# ---------- recurrence / state ----------
@case
def same_day_runs_do_not_fake_recurrence():
    h = review_home()
    for _ in range(4):
        rc, out, err, m = run(h, [])
    assert "seen on" not in out, out
    st = json.load(open(os.path.join(h, "scripts/.vault_audit_state.json")))
    for i, d in enumerate(["2026-01-05", "2026-01-12"]):
        st["runs"][i]["date"] = d + " 10:30"
    json.dump(st, open(os.path.join(h, "scripts/.vault_audit_state.json"), "w"))
    rc, out, err, m = run(h, [])
    assert "seen on 3 of the last" in out, out


@case
def bad_state_shape_does_not_crash():
    h = make_home()
    open(os.path.join(h, "scripts/.vault_audit_state.json"), "w").write('{"runs": null}')
    rc, out, err, m = run(h, [])
    assert rc in (0, 1) and "recurrence state was unreadable" in out, (rc, out, err)
    rc, out, err, m = run(h, [])
    assert "recurrence state was unreadable" not in out


# ---------- parsers ----------
@case
def float_looking_version_kept_verbatim():
    h = make_home(extra_notes={"Hermes Agent/Skills/Tool.md": "**Built by Ham.** Skill: `~/.hermes/skills/cat/tool` (v1.10).\n"})
    open(os.path.join(h, "skills/cat/tool/SKILL.md"), "w").write("---\nname: tool\nversion: 1.10\n---\n")
    rc, out, err, m = run(h, ["--fix"])
    assert "(v1.10)" in open(vpath(h, "Hermes Agent/Skills/Tool.md")).read() and "v1.1 " not in out, out


@case
def vip_roster_line_not_the_first_mention():
    h = make_home()
    open(os.path.join(h, "skills/email-gmail-triage/SKILL.md"), "w").write(
        "---\nname: email-gmail-triage\n---\nThe VIP senders list is below.\n**VIP senders:** `mom@example.com` (Mom), `new@example.com` (New)\n")
    rc, out, err, m = run(h, [])
    assert "new@example.com" in out, out


@case
def curator_string_not_trusted():
    h = make_home()
    open(os.path.join(h, "config.yaml"), "w").write('model:\n  default: model-a\n  fallback: model-b\ncurator:\n  enabled: "false"\n')
    rc, out, err, m = run(h, ["--fix"])
    assert "not a boolean" in out and "`curator.enabled: false`" in open(vpath(h, "Hermes Agent/Operations.md")).read(), out


@case
def wikilink_forms_not_false_dangling():
    h = make_home(extra_notes={"Links.md": "[[Hermes Agent/Routines]] [[Routines.md]] | [[Routines\\|cron]] | `[[Nope]]`\n"
                                            "```\n[[AlsoNope]]\n```\n[[Really Missing]]\n"})
    rc, out, err, m = run(h, [])
    assert out.count("dangling wikilink") == 1 and "Really Missing" in out, out


@case
def archive_exact_names_in_section():
    h = make_home()
    os.makedirs(os.path.join(h, "skills/.archive/old"), exist_ok=True)       # "old" is a substring of "old-skill"
    out, _ = fix_twice(h)
    assert "listed archived skill 'old'" in out and "- `old` - archived (noticed" in moc_of(h), out


@case
def learned_rule_guards():
    h = make_home()
    m = load(h)
    with redirect_stderr(io.StringIO()):
        assert m.add_rule(json.dumps({"id": "k", "kind": "value_equals", "note": "Hermes Agent/Operations.md",
                                      "anchor": "x `([^`]+)`", "truth_source": "config", "truth_path": "model.api_key"})) == 2
        assert m.add_rule(json.dumps({"id": "r", "kind": "require_in_note", "note": "Home.md", "must": "zz", "sev": "auto"})) == 2
    open(os.path.join(h, "scripts/learned_rules.json"), "w").write(json.dumps({"rules": [
        {"id": "dup", "kind": "value_equals", "note": "Hermes Agent/Operations.md", "anchor": r"\*\*`([^`]+)`\*\*",
         "truth_source": "config", "truth_path": "model.fallback", "sev": "auto"}]}))
    rc, out, err, m = run(h, ["--fix"])
    assert "matched 2 times" in out and "**`model-a`**" in open(vpath(h, "Hermes Agent/Operations.md")).read(), out


# ---------- write safety ----------
@case
def failed_write_downgrades_and_continues():
    h = make_home(extra_notes={"Hermes Agent/Skills/Tool.md": "**Built by Ham.** Skill: `~/.hermes/skills/cat/tool` (v1.0.0).\n"})
    d = vpath(h, "Hermes Agent/Skills")
    os.chmod(d, 0o555)
    try:
        rc, out, err, m = run(h, ["--fix"])
    finally:
        os.chmod(d, 0o755)
    assert rc == 1 and "auto-fix skipped: write failed" in out and "Vault Audit" in out, (rc, out, err)


@case
def note_mode_preserved():
    h = make_home(extra_notes={"Hermes Agent/Skills/Tool.md": "**Built by Ham.** Skill: `~/.hermes/skills/cat/tool` (v1.0.0).\n"})
    p = vpath(h, "Hermes Agent/Skills/Tool.md")
    os.chmod(p, 0o600)
    run(h, ["--fix"])
    assert oct(os.stat(p).st_mode & 0o777) == "0o600"


@case
def footer_counts_fixable():
    h = make_home(extra_notes={"Hermes Agent/Skills/Tool.md": "**Built by Ham.** Skill: `~/.hermes/skills/cat/tool` (v1.0.0).\n"})
    rc, out, err, m = run(h, [])
    assert "1 fixable" in out, out


@case
def clean_vault_is_clean():
    h = make_home()
    rc, out, err, m = run(h, ["--fix"])
    assert rc == 0 and "Vault in sync" in out, out


# ---------- gate lap 1: targeted cases for intended changes the first suite didn't pin ----------
@case
def empty_job_list_refuses_cleanup():
    h = make_home(jobs=[], out_dirs=["aaaaaaaaaa01", "bbbbbbbbbb02"])
    rc, out, err, m = run(h, ["--fix"])
    assert len(os.listdir(os.path.join(h, "cron/output"))) == 2 and "lists no jobs" in out, out


@case
def missing_jobs_json_is_unknown_not_empty():
    h = make_home(out_dirs=["aaaaaaaaaa01"])
    os.remove(os.path.join(h, "cron/jobs.json"))
    rc, out, err, m = run(h, [])
    assert "missing, unreadable" in out and "has no job in jobs.json" not in out, out


@case
def backup_mtime_is_this_run():
    h = make_home(extra_notes={"Hermes Agent/Skills/Tool.md": "**Built by Ham.** Skill: `~/.hermes/skills/cat/tool` (v1.0.0).\n"})
    p = vpath(h, "Hermes Agent/Skills/Tool.md")
    os.utime(p, (1, 1))
    rc, out, err, m = run(h, ["--fix"])
    assert os.path.getmtime(p + ".bak-audit-" + m.TS) > time.time() - 300


@case
def row_width_mismatch_is_reported():
    h = make_home(routines=ROUTINES.replace("| morning.py | [[Ops]] |", "| morning.py | [[Ops]] | extra |"))
    rc, out, err, m = run(h, ["--fix"])
    assert "has 8 cells but the header has 7" in out and "| extra |" in routines_of(h), out      # never rebuilt


@case
def row_without_trailing_pipe_still_fixed():
    r = ROUTINES.replace("| morning.py | [[Ops]] |", "| morning.py | [[Ops]]")
    jobs = [dict(JOBS[0], schedule={"expr": "35 7 * * 2,3,4"})] + JOBS[1:]
    h = make_home(jobs=jobs, routines=r)
    run(h, ["--fix"])
    row = [l for l in open(vpath(h, "Hermes Agent/Routines.md")).read().splitlines() if "aaaaaaaaaa01" in l][0]
    assert row.endswith("| morning.py | [[Ops]]") and "07:35 (`35 7 * * 2,3,4`)" in row, row


@case
def payload_flags_and_safe_error_lines():
    m = load(make_home())
    ok, bodies, clock = _delivery(m, ["valueerror", "ok"])
    assert ok and bodies[0]["flags"] == 4 and "SECRETPART" not in clock.err, clock.err


@case
def fid_keeps_digits_inside_ids():
    m = load(make_home())
    f = lambda d: m._fid(dict(check="c", target="t", detail=d))
    assert f("dir `177415f08261` x") != f("dir `288415f08261` x") and f("count 3") == f("count 4")


@case
def bom_frontmatter_version_read():
    h = make_home()
    open(os.path.join(h, "skills/cat/tool/SKILL.md"), "w", encoding="utf-8").write("﻿---\nname: tool\nversion: 1.4.0\n---\n")
    rc, out, err, m = run(h, [])
    assert "version note=v1.2.0 actual=v1.4.0" in out, out


@case
def family_section_at_end_of_note():
    h = make_home(extra_notes={"People/Anthony (Ham).md": "# Ham\nVIP `mom@example.com`. Channel 1000000000000000001.\n"
                                                         "## Family\n- Mom mom@example.com\n- Bro bro@example.com\n"})
    rc, out, err, m = run(h, [])
    assert "family email bro@example.com" in out, out


@case
def archive_listed_but_not_archived():
    h = make_home(extra_notes={MOC: "# MOC\n## Built by Ham\n- [[Tool]]\n\n## Bundled / Hermes Agent\n\n"
                                    "## Archived (in skills/.archive/)\n- `ghost-skill` - superseded by `tool`.\n- `old-skill`, see `SKILL.md` and `other`\n"})
    fix_twice(h)
    assert "- ghost-skill (no longer in .archive) - superseded by `tool`." in moc_of(h) and "`other`" in moc_of(h), moc_of(h)


@case
def secret_filter_checks_every_component():
    h = make_home()
    m = load(h)
    with redirect_stderr(io.StringIO()):
        assert m.add_rule(json.dumps({"id": "t", "kind": "value_equals", "note": "Home.md", "anchor": "x `([^`]+)`",
                                      "truth_source": "config", "truth_path": "auth.token.value"})) == 2
    assert m._resolve_truth("config", "auth.token.value") is None


@case
def legacy_auto_require_rule_is_review():
    h = make_home()
    open(os.path.join(h, "scripts/learned_rules.json"), "w").write(json.dumps({"rules": [
        {"id": "req", "kind": "require_in_note", "note": "Home.md", "must": "never-there", "sev": "auto"}]}))
    rc, out, err, m = run(h, ["--fix"])
    assert "Fixable drift" not in out and "[req] missing required text" in out.split("Review")[1], out


@case
def unreadable_rules_file_is_reported():
    h = make_home()
    open(os.path.join(h, "scripts/learned_rules.json"), "w").write('{"rules": [')
    rc, out, err, m = run(h, [])
    assert "learned_rules.json is unreadable" in out, out


@case
def one_failing_fix_does_not_stop_the_rest():
    h = make_home(extra_notes={"Hermes Agent/Skills/Tool.md": "**Built by Ham.** Skill: `~/.hermes/skills/cat/tool` (v1.0.0).\n",
                               "Hermes Agent/Operations.md": OPS.replace("**`model-b`**", "**`model-x`**")})
    m = load(h)
    real, n = m.apply_fix, []
    def flaky(*a):
        n.append(1)
        if len(n) == 1:
            raise RuntimeError("boom")
        return real(*a)
    m.apply_fix = flaky
    m.urllib.request.urlopen, saved = _no_network, m.urllib.request.urlopen
    try:
        with redirect_stdout(io.StringIO()) as o:
            rc = m.main(["--fix"])
    finally:
        m.urllib.request.urlopen = saved
    out = o.getvalue()
    assert rc == 1 and "auto-fix skipped: RuntimeError" in out and "Auto-fixed (1)" in out, out


@case
def atomic_write_leaves_no_tmp_on_failure():
    h = make_home(extra_notes={"Hermes Agent/Skills/Tool.md": "**Built by Ham.** Skill: `~/.hermes/skills/cat/tool` (v1.0.0).\n"})
    m = load(h)
    real = m.os.replace
    m.os.replace = lambda a, b: (_ for _ in ()).throw(OSError("disk full"))
    try:
        ok, err = m.apply_fix("Hermes Agent/Skills/Tool.md", "(v1.0.0)", "(v1.2.0)")
    finally:
        m.os.replace = real
    left = [f for f in os.listdir(vpath(h, "Hermes Agent/Skills")) if ".tmp-audit-" in f]
    assert not ok and not left, (ok, err, left)


@case
def internal_error_exits_4_with_trace():
    h = make_home()
    m = load(h)
    m.run_checks = lambda: (_ for _ in ()).throw(RuntimeError("kaboom"))
    with redirect_stdout(io.StringIO()) as o:
        rc = m.main([])
    assert rc == 4 and "internal error" in o.getvalue() and "kaboom" in o.getvalue()


@case
def nonstandard_paused_markers():
    r = ROUTINES.replace("| Morning Thing |", "| Morning Thing [PAUSED] |")       # active job, loose marker
    r = r.replace("Paused Thing **[PAUSED]**", "Paused Thing [PAUSED]")            # paused job, loose marker
    h = make_home(routines=r)
    fix_twice(h)
    rows = routines_of(h).splitlines()
    assert "PAUSED" not in [l for l in rows if "aaaaaaaaaa01" in l][0], rows
    row = [l for l in rows if "bbbbbbbbbb02" in l][0]
    assert row.count("PAUSED") == 1 and "**[PAUSED]**" in row, row


# ---------- gate lap 1 (adversarial): one case per reproduced break ----------
@case
def lookahead_rule_cannot_splice():
    h = make_home(extra_notes={"Hermes Agent/Operations.md": OPS + "- timeout `script_timeout_seconds: 300`\n"})
    open(os.path.join(h, "config.yaml"), "a").write("cron:\n  script_timeout_seconds: 600\n")
    open(os.path.join(h, "scripts/learned_rules.json"), "w").write(json.dumps({"rules": [
        {"id": "la", "kind": "value_equals", "note": "Hermes Agent/Operations.md", "anchor": "script_timeout_seconds: (?=(\\d+))",
         "truth_source": "config", "truth_path": "cron.script_timeout_seconds", "sev": "auto"}]}))
    for _ in range(2):
        run(h, ["--fix"])
    t = open(vpath(h, "Hermes Agent/Operations.md")).read()
    assert "script_timeout_seconds: 300`" in t, t


@case
def partially_malformed_jobs_are_unknown():
    for bad in ({"id": ""}, {"id": "aaaaaaaaaa01 "}, 7, {"name": "no id"}):
        base = {k: v for k, v in JOBS[0].items() if k != "id"}
        jobs = [dict(base, **bad) if isinstance(bad, dict) else bad] + JOBS[1:]
        h = make_home(jobs=jobs, out_dirs=["aaaaaaaaaa01", "bbbbbbbbbb02", "cccccccccc03"])
        rc, out, err, m = run(h, ["--fix"])
        assert len(os.listdir(os.path.join(h, "cron/output"))) == 3 and "missing, unreadable" in out, (bad, out)
        assert "has no job in jobs.json" not in out, out


@case
def secret_filter_word_anywhere():
    m = load(make_home())
    for path in ("GITHUB_TOKEN_RO", "SLACK_WEBHOOK_URL", "mcp.headers.Authorization", "DISCORD_BOT_TOKEN ", "a..b"):
        assert m._is_secret_key(path), path
    assert not m._is_secret_key("model.default") and not m._is_secret_key("DISCORD_HOME_CHANNEL")


@case
def only_the_jobs_table_is_edited():
    extra = ("\n## Notes\n| ID | Reason | Resume when |\n|---|---|---|\n| `bbbbbbbbbb02` | evenings busy since 23:51 | later |\n"
             "\n| Job ID | Schedule | Name |\n|---|---|---|\n| `aaaaaaaaaa01` | daily 07:28 (`28 7 * * *`) | x |\n| `cccccccccc03` |\n")
    jobs = [JOBS[0], dict(JOBS[1], enabled=True, paused_at=None), JOBS[2]]
    h = make_home(jobs=jobs, routines=(ROUTINES + extra).replace("**2 active + 1 paused**", "**3 active + 0 paused**"))
    rc, out, err, m = run(h, ["--fix"])
    t = open(vpath(h, "Hermes Agent/Routines.md")).read()
    assert extra.replace("\n", "") in t.replace("\n", "") and "raised" not in out, (out, t)
    assert "remove [PAUSED] marker" in out, out                       # the real table is still checked


@case
def hm_fix_never_hits_the_wrong_token():
    for gloss in ("48:00 cadence, cron daily 07:28", "since 2026-09-01T17:30:00, daily 07:28"):
        h = make_home(routines=ROUTINES.replace("Tue/Wed/Thu 07:25", gloss))
        run(h, ["--fix"])
        row = [l for l in open(vpath(h, "Hermes Agent/Routines.md")).read().splitlines() if "aaaaaaaaaa01" in l][0]
        assert gloss.replace("07:28", "07:25") in row, row


@case
def unreconcilable_time_after_expr_fix_is_reported():
    jobs = [dict(JOBS[0], schedule={"expr": "0 8 * * 2,3,4"})] + JOBS[1:]
    h = make_home(jobs=jobs, routines=ROUTINES.replace("Tue/Wed/Thu 07:25", "07:25 / 07:35"))
    fix_twice(h)                                                   # never half-fixed: the whole cell is rewritten
    assert "| Tue/Wed/Thu 08:00 (`0 8 * * 2,3,4`) |" in routines_of(h), routines_of(h)
    jobs = [dict(JOBS[0], schedule={"expr": "35 7 * * 2,3,4"})] + JOBS[1:]          # the text already shows the new time
    h = make_home(jobs=jobs, routines=ROUTINES.replace("07:25 (`25 7", "07:35 (`25 7"))
    rc, out, err, m = run(h, ["--fix"])
    assert "Review" not in out and "07:35 (`35 7 * * 2,3,4`)" in routines_of(h), out


@case
def risky_rule_regex_refused_and_skipped():
    h = make_home()
    m = load(h)
    with redirect_stderr(io.StringIO()):
        assert m.add_rule(json.dumps({"id": "r", "kind": "forbid_in_note", "note": "Home.md", "pattern": "(\\w+\\s?)+!!!"})) == 2
    open(os.path.join(h, "scripts/learned_rules.json"), "w").write(json.dumps({"rules": [
        {"id": "r", "kind": "forbid_in_note", "note": "Home.md", "pattern": "(\\w+\\s?)+!!!"}]}))
    rc, out, err, m = run(h, [])
    assert "nested quantifier" in out, out
    for pat in ("(?:(\\w+)\\s?)+!!!", "((\\w+\\s?))+!!!", "(a|aa)+$", "(x+)+y"):
        assert m._risky_regex(pat), pat
    for pat in ("provider `([\\w-]+)`", "\\*\\*`([^`]+)`\\*\\*", "(\\w+) *", "(\\d{2}){2}"):
        assert not m._risky_regex(pat), pat


@case
def corrupt_rules_file_is_never_overwritten():
    h = make_home()
    rf = os.path.join(h, "scripts/learned_rules.json")
    open(rf, "w").write('{"rules": [{"id": "keep"')
    rc, out, err, m = run(h, ["--list-rules"])
    assert rc == 2
    rc, out, err, m = run(h, ["--learn-rule", json.dumps({"id": "n", "kind": "require_in_note", "note": "Home.md", "must": "x"})])
    assert rc == 2 and open(rf).read() == '{"rules": [{"id": "keep"', open(rf).read()
    open(rf, "w").write('{"rules": "oops"}')
    rc, out, err, m = run(h, [])
    assert "learned_rules.json is unreadable" in out, out


@case
def unlistable_quarantine_does_not_abort():
    h = make_home(extra_notes={"Hermes Agent/Skills/Tool.md": "**Built by Ham.** Skill: `~/.hermes/skills/cat/tool` (v1.0.0).\n"})
    q = os.path.join(h, "scripts/.vault_audit_orphans")
    os.makedirs(q)
    os.chmod(q, 0)
    try:
        rc, out, err, m = run(h, ["--fix"])
    finally:
        os.chmod(q, 0o755)
    assert rc in (0, 1) and "old quarantine not pruned" in out and "Auto-fixed (1)" in out, (rc, out)


@case
def unreadable_note_is_still_a_link_target():
    h = make_home()
    p = vpath(h, "Hermes Agent/Routines.md")
    os.chmod(p, 0)
    try:
        rc, out, err, m = run(h, [])
    finally:
        os.chmod(p, 0o644)
    assert "dangling wikilink [[Routines]]" not in out and "could not read" in out, out


@case
def unreadable_env_is_reported_not_guessed():
    h = make_home()
    e = os.path.join(h, ".env")
    os.chmod(e, 0)
    try:
        rc, out, err, m = run(h, [])
    finally:
        os.chmod(e, 0o644)
    assert "could not read ~/.hermes/.env" in out and "not a key in .env" not in out, out


@case
def odd_state_dates_do_not_count():
    h = review_home()
    rc, out, err, m = run(h, [])
    st = json.load(open(os.path.join(h, "scripts/.vault_audit_state.json")))
    fid = st["runs"][-1]["ids"][0]
    st["runs"] = [{"date": d, "ids": [fid]} for d in (None, 5, "2099-01-01 10:00", "garbage", "")]
    json.dump(st, open(os.path.join(h, "scripts/.vault_audit_state.json"), "w"))
    rc, out, err, m = run(h, [])
    assert "seen on" not in out, out


@case
def empty_post_arg_is_an_error():
    rc, out, err, m = run(make_home(), ["--post", ""], post=lambda n: True)
    assert rc == 2 and not m.post_calls


@case
def per_attempt_timeout_fits_budget():
    m = load(make_home())
    seen = []
    clock = _Clock()
    clock.t = 0.0
    def urlopen(req, timeout=None):
        seen.append(timeout)
        clock.t += timeout
        raise TimeoutError()
    saved = (m.urllib.request.urlopen, m.time.monotonic, m.time.sleep)
    m.urllib.request.urlopen, m.time.monotonic, m.time.sleep = urlopen, clock.mono, clock.sleep
    try:
        with redirect_stderr(io.StringIO()):
            ok = m._post_chunk("https://discord.com/api/v10/channels/1/messages", "t", "c", "n", deadline=40.0)
    finally:
        m.urllib.request.urlopen, m.time.monotonic, m.time.sleep = saved
    assert not ok and clock.t <= 40.0 + 1e-6 and all(t <= 30 for t in seen), (clock.t, seen)


# ---------- gate lap 2: one case per reproduced break / surviving mutant ----------
@case
def short_row_does_not_crash():
    h = make_home(routines=ROUTINES + "| `cccccccccc03` |\n")
    rc, out, err, m = run(h, [])
    assert "raised" not in out, out


@case
def missing_jobs_table_header_is_reported():
    h = make_home(routines=ROUTINES.replace("| ID | Name | Schedule (SGT) |", "| Job | Title | When |"))
    rc, out, err, m = run(h, [])
    assert "could not find the jobs table" in out, out


@case
def decisions_record_never_rewritten():
    h = make_home()
    open(os.path.join(h, "config.yaml"), "w").write("model:\n  default: model-a\n  fallback: model-b\ncurator:\n  enabled: true\n")
    rc, out, err, m = run(h, ["--fix"])
    for note in ("Decisions.md", "Operations.md"):                  # report-only in both: never rewritten
        assert "`curator.enabled: false`" in open(vpath(h, "Hermes Agent/" + note)).read(), note
    assert out.count("curator.enabled is true in config.yaml") == 2, out


@case
def secret_path_rule_is_reported_not_silent():
    h = make_home()
    open(os.path.join(h, "scripts/learned_rules.json"), "w").write(json.dumps({"rules": [
        {"id": "s", "kind": "value_equals", "note": "Home.md", "anchor": "x `([^`]+)`", "truth_source": "env", "truth_path": "BROWSER_SESSION_TIMEOUT"}]}))
    rc, out, err, m = run(h, [])
    assert "rule [s] skipped" in out, out


@case
def paused_word_in_active_name_is_not_a_marker():
    for r in (ROUTINES.replace("| Morning Thing |", "| Paused-job sweeper |"),
              ROUTINES.replace("| Morning Thing |", "| Report (paused) accounts |"),
              ROUTINES.replace("| [[Ops]] |\n| `bbbb", "| [[Ops]] skips feeds marked (paused) |\n| `bbbb")):
        h = make_home(routines=r)
        rc, out, err, m = run(h, ["--fix"])
        assert "Vault in sync" in out and routines_of(h) == r, out


@case
def vip_line_that_parses_to_nothing_is_reported():
    h = make_home()
    open(os.path.join(h, "skills/email-gmail-triage/SKILL.md"), "w").write("---\nname: email-gmail-triage\n---\n**VIP senders:** mom@example.com\n")
    rc, out, err, m = run(h, [])
    assert "no `email` (Name) entries" in out, out


@case
def vip_skill_found_in_a_category_folder():
    h = make_home()
    os.makedirs(os.path.join(h, "skills/productivity"), exist_ok=True)
    shutil.move(os.path.join(h, "skills/email-gmail-triage"), os.path.join(h, "skills/productivity/email-gmail-triage"))
    open(os.path.join(h, "skills/productivity/email-gmail-triage/SKILL.md"), "a").write("")
    with open(os.path.join(h, "skills/productivity/email-gmail-triage/SKILL.md"), "w") as f:
        f.write("---\nname: email-gmail-triage\n---\n**VIP senders:** `mom@example.com` (Mom), `new@example.com` (New)\n")
    rc, out, err, m = run(h, [])
    assert "new@example.com" in out, out


@case
def unknown_rule_kind_is_reported():
    h = make_home()
    open(os.path.join(h, "scripts/learned_rules.json"), "w").write(json.dumps({"rules": [{"id": "k", "kind": "forbid_in_notes", "note": "Home.md"}]}))
    rc, out, err, m = run(h, [])
    assert "rule [k] skipped: unknown kind" in out, out


@case
def crash_line_names_the_check():
    h = make_home()
    m = load(h)
    m.CHECKS[2] = m.check_crons = (lambda: 1 / 0)
    m.CHECKS[2].__name__ = "check_crons"
    with redirect_stdout(io.StringIO()) as o:
        m.main([])
    assert "check_crons raised ZeroDivisionError" in o.getvalue(), o.getvalue()


@case
def dangling_symlink_note_is_not_a_target():
    h = make_home(extra_notes={"Notes.md": "[[Gone]]\n"})
    os.symlink(vpath(h, "nowhere.md"), vpath(h, "Gone.md"))
    rc, out, err, m = run(h, [])
    assert "dangling wikilink [[Gone]]" in out, out


@case
def rules_file_without_rules_key_is_empty():
    h = make_home()
    open(os.path.join(h, "scripts/learned_rules.json"), "w").write("{}")
    rc, out, err, m = run(h, ["--list-rules"])
    assert rc == 0
    rc, out, err, m = run(h, [])
    assert "unreadable" not in out, out


@case
def header_without_trailing_pipe():
    r = ROUTINES.replace("| ID | Name | Schedule (SGT) | Script | Skill / deliver |", "| ID | Name | Schedule (SGT) | Script | Skill / deliver")
    jobs = [dict(JOBS[0], schedule={"expr": "35 7 * * 2,3,4"})] + JOBS[1:]
    h = make_home(jobs=jobs, routines=r)
    rc, out, err, m = run(h, ["--fix"])
    assert "07:35 (`35 7 * * 2,3,4`)" in open(vpath(h, "Hermes Agent/Routines.md")).read() and "cells" not in out, out


@case
def reread_guard_alone_blocks_bad_splice():
    h = make_home(extra_notes={"Hermes Agent/Operations.md": OPS + "- engine v1\n"})
    open(os.path.join(h, "config.yaml"), "a").write("engine: 12\n")
    open(os.path.join(h, "scripts/learned_rules.json"), "w").write(json.dumps({"rules": [
        {"id": "v", "kind": "value_equals", "note": "Hermes Agent/Operations.md", "anchor": "engine v(\\d)",
         "truth_source": "config", "truth_path": "engine", "sev": "auto"}]}))
    for _ in range(2):
        rc, out, err, m = run(h, ["--fix"])
    assert "- engine v1\n" in open(vpath(h, "Hermes Agent/Operations.md")).read(), out


@case
def unreadable_vip_file_is_reported():
    h = make_home()
    p = os.path.join(h, "skills/email-gmail-triage/SKILL.md")
    os.chmod(p, 0)
    try:
        rc, out, err, m = run(h, [])
    finally:
        os.chmod(p, 0o644)
    assert "could not read the VIP roster" in out, out


@case
def non_hex_job_ids_skip_orphan_cleanup():
    jobs = JOBS + [{"id": "my-custom-job", "name": "x", "schedule": {"expr": "0 1 * * *"}, "script": "x.py", "enabled": True}]
    h = make_home(jobs=jobs, out_dirs=["aaaaaaaaaa01", "bbbbbbbbbb02", "cccccccccc03", "dddddddddd04"])
    rc, out, err, m = run(h, ["--fix"])
    assert "dddddddddd04" in os.listdir(os.path.join(h, "cron/output")) and "orphan cleanup skipped" in out, out


@case
def surrogate_names_cannot_crash():
    m = load(make_home())
    f = dict(check="links", sev="review", target="bad\udcff.md", detail="dangling wikilink [[x\udcfe]]", fix=None, action=None, applied=False)
    assert m._fid(f) and "\\udcff" in m._line(f)


# ---------- gate lap 3: one case per reproduced break / surviving mutant ----------
def _drifted(expr="0 8 * * 2,3,4"):
    return [dict(JOBS[0], schedule={"expr": expr})] + JOBS[1:]


@case
def finder_ignores_code_fence_and_retired_tables():
    tpl = "```\n| ID | Name | Schedule | Script |\n|---|---|---|---|\n| `0123456789ab` | Example | daily 07:00 (`0 7 * * *`) | x.py |\n```\n"
    retired = "## Retired\n| ID | Name | Schedule | Script |\n|---|---|---|---|\n| `abcabcabc123` | Old | daily 06:00 (`0 6 * * *`) | old.py |\n\n## Live\n"
    new = {"id": "dddddddddd04", "name": "New", "schedule": {"kind": "cron", "expr": "5 4 * * *"}, "script": "n.py", "enabled": True}
    base = ROUTINES.replace("# Routines\n", "# Routines\n" + tpl + retired) + "\n## Old history\n" + retired[11:-9]
    h = make_home(jobs=_drifted("35 7 * * 2,3,4") + [new], routines=base)
    out, _ = fix_twice(h)
    t = routines_of(h)
    assert "07:35 (`35 7 * * 2,3,4`)" in t and tpl in t and "abcabcabc123" not in out, out
    assert t.count("abcabcabc123") == 2 and "Retired jobs" not in t, t                  # history left alone
    assert t.index("`cccccccccc03`") < t.index("`dddddddddd04`") < t.index("## Old history"), t


@case
def blank_line_inside_table_rows_still_checked():
    r = ROUTINES.replace("| `bbbbbbbbbb02`", "\n| `bbbbbbbbbb02`")
    jobs = [JOBS[0], dict(JOBS[1], enabled=True, paused_at=None), JOBS[2]]
    h = make_home(jobs=jobs, routines=r.replace("**2 active + 1 paused**", "**3 active + 0 paused**"))
    rc, out, err, m = run(h, [])
    assert "`bbbbbbbbbb02` remove [PAUSED] marker" in out, out


@case
def job_only_in_a_foreign_table_is_missing():
    r = ROUTINES.replace("| `cccccccccc03` | Hourly | every hour, 24/7 (`0 * * * *`) | hourly.py | [[Ops]] |\n", "") + \
        "\n| ID | Owner |\n|---|---|\n| `cccccccccc03` | Ham |\n"
    h = make_home(routines=r)
    out, _ = fix_twice(h)
    assert "added missing job `cccccccccc03` (Hourly)" in out and "| `cccccccccc03` | Ham |" in routines_of(h), out


@case
def decoy_backtick_span_never_rewritten():
    for cell in ("Tue/Wed/Thu 07:25 `25 7 * * 2,3,4` (`after aaaaaaaaaa01`)", "after (`morning.py`) at 07:25 (`25 7 * * 2,3,4`)"):
        h = make_home(routines=ROUTINES.replace("Tue/Wed/Thu 07:25 (`25 7 * * 2,3,4`)", cell))
        rc, out, err, m = run(h, ["--fix"])
        assert cell in open(vpath(h, "Hermes Agent/Routines.md")).read() and "Auto-fixed" not in out, (cell, out)


@case
def spaces_inside_backticks_still_fixed():
    h = make_home(jobs=_drifted("35 7 * * 2,3,4"), routines=ROUTINES.replace("07:25 (`25 7 * * 2,3,4`)", "07:25 ` 25 7 * * 2,3,4 `"))
    rc, out, err, m = run(h, ["--fix"])
    assert "07:35 `35 7 * * 2,3,4`" in open(vpath(h, "Hermes Agent/Routines.md")).read(), out


@case
def correct_ampm_time_is_quiet():
    h = make_home(routines=ROUTINES.replace("Tue/Wed/Thu 07:25 (`25 7", "Tue/Wed/Thu 7:25am (`25 7"))
    for _ in range(2):
        rc, out, err, m = run(h, ["--fix"])
        assert "Review" not in out and "Auto-fixed" not in out, out
    h = make_home(jobs=_drifted("35 7 * * 2,3,4"), routines=ROUTINES.replace("Tue/Wed/Thu 07:25 (`25 7", "Tue/Wed/Thu 7:25am (`25 7"))
    fix_twice(h)
    assert "Tue/Wed/Thu 07:35 (`35 7 * * 2,3,4`)" in routines_of(h)


@case
def time_drift_without_expr_drift_reported():
    h = make_home(jobs=_drifted('25 7 * * 2,3,4'), routines=ROUTINES.replace("Tue/Wed/Thu 07:25 (`25 7 * * 2,3,4`)", '07:28 or 07:40 (`25 7 * * 2,3,4`)'))
    out, _ = fix_twice(h)
    assert "schedule rewritten" in out and '| Tue/Wed/Thu 07:25 (`25 7 * * 2,3,4`) |' in routines_of(h), out


@case
def unverifiable_value_rule_is_reported():
    h = make_home()
    open(os.path.join(h, "scripts/learned_rules.json"), "w").write(json.dumps({"rules": [
        {"id": "gone", "kind": "value_equals", "note": "Hermes Agent/Operations.md", "anchor": "x `([^`]+)`", "truth_source": "config", "truth_path": "nope.missing"},
        {"id": "noanchor", "kind": "value_equals", "note": "Hermes Agent/Operations.md", "anchor": "zzz `([^`]+)`", "truth_source": "config", "truth_path": "model.default"}]}))
    rc, out, err, m = run(h, [])
    assert "rule [gone] not verified" in out and "rule [noanchor] not verified: anchor not found" in out, out


@case
def slow_learned_rule_is_time_boxed():
    words = " ".join("word%d" % i for i in range(1500))
    h = make_home(extra_notes={"Big.md": words + "\n"})
    open(os.path.join(h, "scripts/learned_rules.json"), "w").write(json.dumps({"rules": [
        {"id": "slow", "kind": "forbid_in_note", "note": "Big.md", "pattern": "\\w+.*\\w+.*\\w+.*=Q"}]}))
    open(os.path.join(h, "scripts/learned_rules.json"), "w").write(json.dumps({"rules": [
        {"id": "quick", "kind": "require_in_note", "note": "Big.md", "must": "never-there"},
        {"id": "slow", "kind": "forbid_in_note", "note": "Big.md", "pattern": "\\w+.*\\w+.*\\w+.*=Q"}]}))
    assert not load(h)._risky_regex("\\w+.*\\w+.*\\w+.*=Q")        # premise: the static check can't see it
    code = ("import sys; sys.path.insert(0, %r); import vault_audit as v; v.RULES_TIMEOUT = 3; "
            "import urllib.request; urllib.request.urlopen = None; sys.exit(v.main([]))" % os.path.dirname(ENGINE))
    p = subprocess.run([sys.executable, "-c", code], env=dict(os.environ, HERMES_HOME=h), capture_output=True, text=True, timeout=40)
    assert "learned rule [slow] took > 3s" in p.stdout and "[quick] missing required text" in p.stdout, p.stdout


@case
def bounded_around_unbounded_regex_refused():
    m = load(make_home())
    for pat in ("(?:\\s*\\w+\\s*){1,20}:x", "(\\w+\\s?){1,10}!", "(?:a+){2,40}b"):
        assert m._risky_regex(pat), pat


@case
def wrong_ampm_time_is_reported():
    h = make_home(jobs=_drifted('25 7 * * 2,3,4'), routines=ROUTINES.replace("Tue/Wed/Thu 07:25 (`25 7 * * 2,3,4`)", 'Tue/Wed/Thu 9:10am (`25 7 * * 2,3,4`)'))
    out, _ = fix_twice(h)
    assert "schedule rewritten" in out and '| Tue/Wed/Thu 07:25 (`25 7 * * 2,3,4`) |' in routines_of(h), out


@case
def multi_expr_cell_reported_and_time_left_alone():
    h = make_home(jobs=_drifted('25 7 * * 2,3,4'), routines=ROUTINES.replace("Tue/Wed/Thu 07:25 (`25 7 * * 2,3,4`)", 'Tue/Wed/Thu 09:00 (`0 0 * * *`) was `30 23 * * *`'))
    out, _ = fix_twice(h)
    assert "schedule rewritten" in out and '| Tue/Wed/Thu 07:25 (`25 7 * * 2,3,4`) |' in routines_of(h), out


@case
def invalid_time_text_is_not_a_time():
    h = make_home(routines=ROUTINES.replace("Tue/Wed/Thu 07:25 (`25", "Tue/Wed/Thu 31:25 (`25"))
    rc, out, err, m = run(h, ["--fix"])
    assert "Review" not in out, out


# ---------- gate lap 4: one case per reproduced break / surviving mutant ----------
@case
def gfm_separators_and_headings_end_the_jobs_table():
    jobs = [dict(JOBS[0], schedule={"expr": "35 7 * * 2,3,4"})] + JOBS[1:]
    for sep in ("|-|-|-|-|-|", "| -- | -- | -- | -- | -- |", "|:-:|:-:|:-:|:-:|:-:|", "|:--|:--|:--|:--|:--|"):
        hist = ("\n## Schedule history\n| ID | Name | Old schedule | Changed | Why |\n" + sep + "\n"
                "| `aaaaaaaaaa01` | Morning (v1) | `30 7 * * *` | 2026-05-01 | moved earlier |\n")
        h = make_home(jobs=jobs, routines=ROUTINES + hist)
        rc, out, err, m = run(h, ["--fix"])
        t = open(vpath(h, "Hermes Agent/Routines.md")).read()
        assert hist in t and "07:35 (`35 7 * * 2,3,4`)" in t and "Script column says `2026" not in out, (sep, out)
    hist = "\nNotes below.\nID | Name | Schedule | Script\n---|---|---|---\n`aaaaaaaaaa01` | x | daily 06:00 (`0 6 * * *`) | y\n"
    h = make_home(routines=ROUTINES + hist)
    rc, out, err, m = run(h, ["--fix"])
    assert hist in open(vpath(h, "Hermes Agent/Routines.md")).read(), out


@case
def horizontal_rule_after_last_row_is_not_a_header():
    jobs = JOBS[:2] + [dict(JOBS[2], schedule={"expr": "30 * * * *"})]
    h = make_home(jobs=jobs, routines=ROUTINES + "---\n")
    rc, out, err, m = run(h, [])
    assert "'0 * * * *' -> '30 * * * *'" in out and "missing from Routines" not in out, out


@case
def named_cron_tokens_compared_not_edited():
    h = make_home(jobs=_drifted("25 7 * * 2-4"), routines=ROUTINES.replace("(`25 7 * * 2,3,4`)", "(`25 7 * * TUE-THU`)"))
    rc, out, err, m = run(h, ["--fix"])
    assert "Review" not in out and "Auto-fixed" not in out, out                  # equivalent: quiet
    h = make_home(jobs=_drifted("25 7 * * 2-4"), routines=ROUTINES.replace("07:25 (`25 7 * * 2,3,4`)", "07:28 (`25 7 * * TUE-THU`)"))
    fix_twice(h)
    assert "07:25 (`25 7 * * TUE-THU`)" in routines_of(h)                        # time still kept right
    h = make_home(jobs=_drifted("0 3 * * *"), routines=ROUTINES.replace("Tue/Wed/Thu 07:25 (`25 7 * * 2,3,4`)", "daily (`@daily`)"))
    fix_twice(h)
    assert "| daily 03:00 (`0 3 * * *`) |" in routines_of(h)


@case
def fences_follow_commonmark():
    tpl = "~~~\n```\n| ID | Name | Schedule | Script |\n|---|---|---|---|\n| `aaaaaaaaaa01` | Example | daily 06:00 (`0 6 * * *`) | x.py |\n```\n~~~\n"
    h = make_home(routines=ROUTINES.replace("# Routines\n", "# Routines\n" + tpl))
    rc, out, err, m = run(h, ["--fix"])
    assert tpl in open(vpath(h, "Hermes Agent/Routines.md")).read() and "Auto-fixed" not in out, out
    h = make_home(routines=ROUTINES.replace("# Routines\n", "# Routines\n```inline``` code mention\n"))
    rc, out, err, m = run(h, [])
    assert "could not find the jobs table" not in out, out


@case
def every_anchor_match_must_agree():
    h = make_home(extra_notes={"Hermes Agent/Operations.md": OPS + "- timeout `t: 600`\n- old copy `t: 120`\n"})
    open(os.path.join(h, "config.yaml"), "a").write("t: 600\n")
    open(os.path.join(h, "scripts/learned_rules.json"), "w").write(json.dumps({"rules": [
        {"id": "dup", "kind": "value_equals", "note": "Hermes Agent/Operations.md", "anchor": "`t: (\\d+)`",
         "truth_source": "config", "truth_path": "t", "sev": "auto"}]}))
    rc, out, err, m = run(h, ["--fix"])
    assert "note='120' actual='600'" in out and "`t: 120`" in open(vpath(h, "Hermes Agent/Operations.md")).read(), out


@case
def crashed_rules_child_is_reported():
    h = make_home()
    open(os.path.join(h, "scripts/learned_rules.json"), "w").write(json.dumps({"rules": [
        {"id": "r", "kind": "require_in_note", "note": "Home.md", "must": "zz"}]}))
    m = load(h)
    bad = os.path.join(h, "scripts", "boom.py")
    open(bad, "w").write("import sys; sys.exit(3)\n")
    m.__file__ = bad
    with redirect_stdout(io.StringIO()) as o:
        m.main([])
    assert "learned rules could not be evaluated" in o.getvalue(), o.getvalue()


@case
def no_expr_cell_time_not_rewritten():
    h = make_home(jobs=_drifted('25 7 * * 2,3,4'), routines=ROUTINES.replace("Tue/Wed/Thu 07:25 (`25 7 * * 2,3,4`)", 'Tue/Wed/Thu 07:28'))
    out, _ = fix_twice(h)
    assert "schedule rewritten" in out and '| Tue/Wed/Thu 07:25 (`25 7 * * 2,3,4`) |' in routines_of(h), out


@case
def pm_times_are_converted():
    h = make_home(jobs=_drifted("25 19 * * 2,3,4"), routines=ROUTINES.replace("07:25 (`25 7 * * 2,3,4`)", "7:25pm (`25 19 * * 2,3,4`)"))
    rc, out, err, m = run(h, ["--fix"])
    assert "Review" not in out and "Auto-fixed" not in out, out
    h = make_home(routines=ROUTINES.replace("07:25 (`25 7 * * 2,3,4`)", "7:25pm (`25 7 * * 2,3,4`)"))
    fix_twice(h)
    assert "7:25pm" not in routines_of(h)


@case
def right_plus_stale_exprs_reported():
    h = make_home(jobs=_drifted('25 7 * * 2,3,4'), routines=ROUTINES.replace("Tue/Wed/Thu 07:25 (`25 7 * * 2,3,4`)", '07:25 (`25 7 * * 2,3,4`) was `30 6 * * *`'))
    out, _ = fix_twice(h)
    assert "schedule rewritten" in out and '| Tue/Wed/Thu 07:25 (`25 7 * * 2,3,4`) |' in routines_of(h), out


@case
def five_word_decoy_is_not_an_expr():
    jobs = [dict(JOBS[0], schedule={"expr": "35 7 * * 2,3,4"})] + JOBS[1:]
    cell = "07:25 (`25 7 * * 2,3,4`) (`after the backup job runs`)"
    h = make_home(jobs=jobs, routines=ROUTINES.replace("Tue/Wed/Thu 07:25 (`25 7 * * 2,3,4`)", cell))
    run(h, ["--fix"])
    t = open(vpath(h, "Hermes Agent/Routines.md")).read()
    assert "07:35 (`35 7 * * 2,3,4`) (`after the backup job runs`)" in t, t



@case
def day_field_change_goes_to_review_and_stays():
    h = make_home(jobs=_drifted('25 7 * * *'), routines=ROUTINES.replace("Tue/Wed/Thu 07:25 (`25 7 * * 2,3,4`)", 'Tue/Wed/Thu 07:25 (`25 7 * * 2,3,4`)'))
    out, _ = fix_twice(h)
    assert "schedule rewritten" in out and '| daily 07:25 (`25 7 * * *`) |' in routines_of(h), out


# ---------- gate lap 5 ----------
@case
def hour_change_next_to_schedule_words_goes_to_review():
    for gloss, old, new, want in (("every hour, 24/7", "0 * * * *", "0 8-21 * * *", "hourly 08:00–21:00"),
                                  ("hourly, 08-21", "0 8-21 * * *", "0 7-22 * * *", "hourly 07:00–22:00"),
                                  ("every 2h", "0 */2 * * *", "0 */3 * * *", "every 3h")):
        jobs = JOBS[:2] + [dict(JOBS[2], schedule={"expr": new})]
        h = make_home(jobs=jobs, routines=ROUTINES.replace("every hour, 24/7 (`0 * * * *`)", "%s (`%s`)" % (gloss, old)))
        fix_twice(h)
        assert "| %s (`%s`) |" % (want, new) in routines_of(h), (gloss, routines_of(h))


@case
def minute_only_change_on_hourly_job_still_fixed():
    jobs = JOBS[:2] + [dict(JOBS[2], schedule={"expr": "30 * * * *"})]
    h = make_home(jobs=jobs)
    rc, out, err, m = run(h, ["--fix"])
    assert "every hour, 24/7 (`30 * * * *`)" in open(vpath(h, "Hermes Agent/Routines.md")).read(), out


@case
def equivalent_cron_fields_are_equal():
    m = load(make_home())
    assert m._cron_equal("25 7 * * 2-4", "25 7 * * 2,3,4") and m._cron_equal("0 9 * * 7", "0 9 * * 0")
    assert m._cron_equal("0 9 * * MON-FRI", "0 9 * * 1-5") and not m._cron_equal("0 9 * * 1-5", "0 9 * * 1-6")
    h = make_home(routines=ROUTINES.replace("(`25 7 * * 2,3,4`)", "(`25 7 * * 2-4`)"))
    rc, out, err, m = run(h, ["--fix"])
    assert "Review" not in out and "Auto-fixed" not in out, out
    jobs = [dict(JOBS[0], schedule={"expr": "25 7 * * TUE-THU"})] + JOBS[1:]          # named on the job side
    h = make_home(jobs=jobs)
    rc, out, err, m = run(h, ["--fix"])
    assert "Review" not in out and "Auto-fixed" not in out, out


@case
def header_without_leading_pipe_keeps_columns():
    r = ROUTINES.replace("| ID | Name | Schedule (SGT) | Script | Skill / deliver |", "ID | Name | Schedule (SGT) | Script | Skill / deliver")
    r = r.replace("|----|------|----------------|--------|-----------------|", "---|---|---|---|---")
    jobs = [JOBS[0], dict(JOBS[1]), JOBS[2]]
    h = make_home(jobs=jobs, routines=r)
    rc, out, err, m = run(h, ["--fix"])
    assert "Review" not in out and "Script column" not in out, out



# ---------- gate lap 6 LOWs ----------
@case
def other_time_spellings_block_the_expr_fix():
    for gloss in ("daily 8am", "daily 7.30", "every evening", "every hour on the hour", "hourly at :00"):
        cell = "%s (`25 7 * * 2,3,4`)" % gloss
        h = make_home(jobs=_drifted("0 20 * * 2,3,4"), routines=ROUTINES.replace("Tue/Wed/Thu 07:25 (`25 7 * * 2,3,4`)", cell))
        fix_twice(h)
        assert "| Tue/Wed/Thu 20:00 (`0 20 * * 2,3,4`) |" in routines_of(h), (gloss, routines_of(h))


@case
def job_refs_compare_semantically():
    extra = {"Hermes Agent/Skills/Tool.md": "**Built by Ham.** Skill: `~/.hermes/skills/cat/tool` (v1.2.0).\n- Morning `aaaaaaaaaa01` - `25 7 * * 2-4`\n"}
    rc, out, err, m = run(make_home(extra_notes=extra), [])
    assert "aaaaaaaaaa01" not in out, out


@case
def huge_digit_field_does_not_crash():
    m = load(make_home())
    big = "9" * 5000
    assert m._field_set(big) is None and m._expr_hm("%s 7 * * *" % big) is None and not m._cron_equal(big + " 7 * * *", "0 7 * * *")


# ---------- 1.4.0: self-updating ----------
@case
def missing_jobs_get_complete_rows():
    extra = [job("dddddddddd04", "Night | Job", "30 23 * * *", "night.py", deliver="discord:1000000000000000001"),
             job("eeeeeeeeee05", "Sleepy", "0 9 1-5 * *", "sleepy.py", enabled=False, deliver="local"),
             {"id": "ffffffffff06", "name": "Remind me once", "schedule": {"kind": "once", "run_at": "2027-01-01T00:00:00"},
              "script": "once.py", "enabled": True}]
    h = make_home(jobs=JOBS + extra)
    skill(h, "cat/night")
    open(os.path.join(h, "skills/cat/night/scripts/night.py"), "w").write("x")
    fix_twice(h)
    t = routines_of(h)
    assert "| `dddddddddd04` | Night \\| Job | daily 23:30 (`30 23 * * *`) | night.py | night → Discord 1000000000000000001 |" in t, t
    assert "| `eeeeeeeeee05` | Sleepy **[PAUSED]** | 1st–5th 09:00 (`0 9 1-5 * *`) | sleepy.py | — |" in t, t
    assert "ffffffffff06" not in t and "**3 active + 2 paused**" in t, t


@case
def removed_job_row_is_retired_not_lost_and_returns():
    full = ROUTINES.replace("| hourly.py | [[Ops]] |", "| hourly.py | [[Ops]] needs VPN; see runbook |")
    row = [l for l in full.splitlines() if "cccccccccc03" in l][0]
    h = make_home(jobs=JOBS[:2], routines=full)
    out, _ = fix_twice(h)
    t = routines_of(h)
    assert "row moved to \"Retired jobs\"" in out and "## Retired jobs\n| ID | Name |" in t and "**1 active + 1 paused**" in t, t
    assert t.index("## Retired jobs") < t.index(row), t                          # the whole row, as written
    json.dump({"jobs": JOBS}, open(os.path.join(h, "cron/jobs.json"), "w"))
    fix_twice(h)
    t = routines_of(h)
    assert t.count(row) == 1 and t.index(row) < t.index("## Retired jobs") and "**2 active + 1 paused**" in t, t


@case
def mass_row_removal_is_refused():
    other = [job("%012x" % (0xabc000000001 + i), "J%d" % i, "0 1 * * *", "j.py") for i in range(3)]
    rows = "".join("| `dddddddddd%02d` | X%d | `0 1 * * *` | x.py | |\n" % (i, i) for i in range(5))
    h = make_home(jobs=other, routines=ROUTINES + rows, out_dirs=[])
    rc, out, err, m = run(h, ["--fix"])
    t = routines_of(h)
    assert "too many to be real removals" in out and "Retired jobs" not in t and "**2 active + 1 paused**" in t, out
    assert t.count("| `dddddddddd") == 5, t


@case
def interval_job_row_is_stable():
    iv = {"id": "dddddddddd04", "name": "Ticker", "schedule": {"kind": "interval", "minutes": 30, "display": "every 30m"},
          "script": "t.py", "enabled": True}
    h = make_home(jobs=JOBS + [iv])
    fix_twice(h)
    assert "| every 30m |" in routines_of(h), routines_of(h)


@case
def remark_in_schedule_cell_survives_rewrite():
    h = make_home(jobs=_drifted("0 21 * * *"), routines=ROUTINES.replace(
        "Tue/Wed/Thu 07:25 (`25 7 * * 2,3,4`)", "cron daily 7pm (`0 19 * * *`); **script fires every other time**"))
    fix_twice(h)
    assert "| daily 21:00 (`0 21 * * *`); **script fires every other time** |" in routines_of(h), routines_of(h)


@case
def schedule_cells_converge_for_any_expr_and_wording():
    exprs = ["0 * * * *", "*/15 * * * *", "5 * * * *", "0 */2 * * *", "30 8-21 * * *", "20 1,2 * * *", "25 7 * * 2,3,4",
             "0 22 * * 1-5", "0 9 1-5 * *", "30 9 27 * *", "0 0 1 1 *", "25 7 * * MON-FRI", "0 4,7,10 * * *", "0 3 * * 7",
             "*/5 8-17 * * 1-5", "0 9 L * *", "15 14 1,15 * *", "@daily"]
    cells = ["every hour, 24/7 (`0 * * * *`)", "daily 07:30 (`30 7 * * *`)", "07:28", "`25 7 * * 2,3,4`", "whenever",
             "daily (`@daily`)", "7:25pm (`25 19 * * *`)", "x (`25 7 * * 2,3,4`) was `30 6 * * *`",
             "09:00 (`0 9 * * *`); **fires every other day**", "`backup_hermes.py`", "Sun 08-21 (`0 8-21 * * 0`)", ""]
    for n, expr in enumerate(exprs):
        for cell in cells[n % 3::3] + [cells[(n * 5) % len(cells)]]:
            h = make_home(jobs=_drifted(expr), routines=ROUTINES.replace("Tue/Wed/Thu 07:25 (`25 7 * * 2,3,4`)", cell))
            run(h, ["--fix"])
            after = snapshot(h)
            rc, out, err, m = run(h, ["--fix"])
            assert snapshot(h) == after and ("Vault in sync" in out or "can't be rewritten safely" in out), (expr, cell, out)


@case
def before_after_wording_is_not_rewritten():
    tool = "Hermes Agent/Skills/Tool.md"
    head = "**Built by Ham.** Skill: `~/.hermes/skills/cat/tool` (v1.2.0).\n"
    body = head + ("- `aaaaaaaaaa01` must run after 03:00\n- at 09:15 the backup finishes, and much later comes job `aaaaaaaaaa01`\n"
                   "- cron job `aaaaaaaaaa01` failed at 03:14\n- job `bbbbbbbbbb02` digests orders up to 23:30\n"
                   "- job `aaaaaaaaaa01` originally ran `0 6 * * *`\n- 2026-05-02: job `aaaaaaaaaa01` - `0 6 * * *`\n"
                   "- Fixed the cron job parser in commit `3fa9c1d2e4b7`\n")
    h = make_home(extra_notes={tool: body})
    rc, out, err, m = run(h, ["--fix"])
    assert open(vpath(h, tool)).read() == body and "Vault in sync" in out, out


@case
def skill_path_moved_gone_and_back():
    tool = "Hermes Agent/Skills/Tool.md"
    a = "Hermes Agent/Skills/Arch.md"
    h = make_home(extra_notes={tool: "**Built by Ham.** Skill: `~/.hermes/skills/old/tool` (v1.0.0).\n",
                               a: "**Built by Ham.** At `~/.hermes/skills/cat/vanished` (v2.0.0).\n",
                               "Home.md": "[[Ops]] [[Routines]] [[Tool]] [[Ham]] [[Arch]]\n",
                               MOC: "# MOC\n## Built by Ham\n- [[Arch]]\n- [[Tool]]\n\n## Bundled / Hermes Agent\n\n## Archived (in skills/.archive/)\n- `old-skill`\n"})
    out, _ = fix_twice(h)
    assert "`~/.hermes/skills/cat/tool` (v1.2.0)" in open(vpath(h, tool)).read(), out
    assert "`~/.hermes/skills/cat/vanished` (v2.0.0) (no longer installed)." in open(vpath(h, a)).read(), open(vpath(h, a)).read()
    skill(h, "cat/vanished", author="someone", version="2.0.0")
    fix_twice(h)
    assert "no longer installed" not in open(vpath(h, a)).read()


@case
def new_own_skill_gets_note_and_moc_line_in_one_run():
    h = make_home()
    skill(h, "software-development/hermes-upgrade-monitor", desc="Watches upgrades at 23:30 for job `abcdef123456` [[Nowhere]]. Second.")
    skill(h, "cat/theirs", author="someone else")
    out, _ = fix_twice(h)
    t = open(vpath(h, "Hermes Agent/Skills/Hermes Upgrade Monitor.md")).read()
    assert "`~/.hermes/skills/software-development/hermes-upgrade-monitor` (v1.0.0)" in t and "[[Nowhere" not in t, t
    assert "- [[Hermes Upgrade Monitor]] - Watches upgrades" in moc_of(h) and "Theirs" not in moc_of(h), moc_of(h)
    assert moc_of(h).index("[[Hermes Upgrade Monitor]]") < moc_of(h).index("[[Tool]]"), moc_of(h)


@case
def dangling_links_become_text_or_retarget():
    note = ("[[Gone Note]] and [[gone|the alias]] and [[skills-moc]] and `[[in code]]`\n"
            "| [[Skills-MOC]] | [[Nope\\|cell]] |\n```\n[[fenced]]\n```\n![[img.png]] [[pic.png]]\n")
    h = make_home(extra_notes={"Ops.md": note})
    open(vpath(h, "pic.png"), "w").write("x")
    fix_twice(h)
    t = open(vpath(h, "Ops.md")).read()
    assert t == ("Gone Note and the alias and [[Skills MOC|skills-moc]] and `[[in code]]`\n"
                 "| [[Skills MOC\\|Skills-MOC]] | cell |\n```\n[[fenced]]\n```\n![[img.png]] [[pic.png]]\n"), repr(t)


@case
def mass_unlinking_is_refused():
    body = "".join("[[Missing %d]]\n" % i for i in range(11))
    h = make_home(extra_notes={"Ops.md": body})
    rc, out, err, m = run(h, ["--fix"])
    assert open(vpath(h, "Ops.md")).read() == body and out.count("dangling wikilink") == 11, out


@case
def env_key_gone_and_back():
    api = "Hermes Agent/API Reference.md"
    h = make_home()
    open(os.path.join(h, ".env"), "w").write("DISCORD_HOME_CHANNEL=1000000000000000001\nOTHER=1\n")
    fix_twice(h)
    assert open(vpath(h, api)).read() == "# API\n- `SOME_API_KEY` (not in .env)\n"
    open(os.path.join(h, ".env"), "a").write("SOME_API_KEY=x\n")
    fix_twice(h)
    assert open(vpath(h, api)).read() == "# API\n- `SOME_API_KEY`\n"
    open(os.path.join(h, ".env"), "w").write("")
    rc, out, err, m = run(h, ["--fix"])
    assert open(vpath(h, api)).read() == "# API\n- `SOME_API_KEY`\n" and "is not a key in .env" in out, out


@case
def channel_change_updates_only_anchor_lines():
    keep = ("- Playground (not the home channel): 1000000000000000005\n- Smart home alerts channel: 1000000000000000006\n"
            "- Main alerts channel (#alerts): 1000000000000000007\n- Old home channel (retired 05-01): 1000000000000000008\n")
    ops = OPS.replace("Home channel 1000000000000000001.", "- Home / real channel: **1000000000000000001**\n" + keep)
    me = "# Ham\nVIP `mom@example.com`.\n- Work / main channel: 1000000000000000001 (default)\n## Family\n- Mom mom@example.com\n"
    h = make_home(extra_notes={"Hermes Agent/Operations.md": ops, "People/Anthony (Ham).md": me})
    open(os.path.join(h, ".env"), "w").write("DISCORD_HOME_CHANNEL=2000000000000000002\nSOME_API_KEY=x\n")
    fix_twice(h)
    t = open(vpath(h, "Hermes Agent/Operations.md")).read()
    assert "**2000000000000000002**" in t and keep in t, t
    assert "channel: 2000000000000000002 (default)" in open(vpath(h, "People/Anthony (Ham).md")).read()


@case
def vip_sender_is_mirrored_and_family_prose_untouched():
    h = make_home()
    open(os.path.join(h, "skills/email-gmail-triage/SKILL.md"), "w").write(
        "---\nname: email-gmail-triage\nversion: 2.1.0\n---\n**VIP senders:** `mom@example.com` (Mom), `new@example.com` (New)\n")
    before = open(vpath(h, "People/Anthony (Ham).md")).read()
    fix_twice(h)
    t = open(vpath(h, "People/Anthony (Ham).md")).read()
    assert t.startswith(before) and "## VIP senders (mirrored from email-gmail-triage)\n- New `new@example.com`" in t, t


@case
def moc_regroup_keeps_other_lines():
    moc = "# MOC\n## Built by Ham\nIntro line.\n- [[Lib]]\n- [[Tool]]\n\n## Bundled / Hermes Agent\nAnother line.\n\n## Archived (in skills/.archive/)\n- `old-skill`\n"
    h = make_home(extra_notes={MOC: moc, "Hermes Agent/Skills/Lib.md": "Origin: bundled.\n"})
    fix_twice(h)
    t = moc_of(h)
    assert "Intro line.\n- [[Tool]]" in t and "Another line." in t and t.index("[[Lib]]") > t.index("## Bundled"), t


@case
def a_fix_that_does_not_hold_is_reported_not_repeated():
    h = make_home()
    m = load(h)
    calls = []
    def check_forever():
        calls.append(1)
        m.add("x", "auto", "Ops.md", "never satisfied", ("Ops.md", lambda t: t + "+"))
    m.CHECKS = [check_forever]
    o = io.StringIO()
    with redirect_stdout(o), redirect_stderr(io.StringIO()):
        rc = m.main(["--fix"])
    assert open(vpath(h, "Ops.md")).read() == "x\n+" and "auto-fix did not hold" in o.getvalue() and rc == 1, o.getvalue()


@case
def detect_only_never_edits_anything():
    h = make_home(jobs=JOBS[:2] + [job("dddddddddd04", "N", "0 1 * * *", "n.py")], extra_notes={"Ops.md": "[[Gone]]\n"})
    skill(h, "cat/brand-new")
    before = snapshot(h)
    rc, out, err, m = run(h, [])
    assert snapshot(h) == before and "Fixable drift" in out, out


# ---------- 1.4.0 review: damage an auto-fixer must never do ----------
@case
def remarks_and_history_tables_are_left_alone():
    cell = "18:00 (`0 18 * * *`); covers orders since 09:00"
    hist = "## Before 10-29\n| ID | Name | Schedule before 10-29 | Script notes |\n|---|---|---|---|\n| `aaaaaaaaaa01` | Morning Thing | daily 06:00 (`0 6 * * *`) | was old.py |\n"
    r = ROUTINES.replace("18:00 (`0 18 * * *`)", cell).replace("| hourly.py |", "| hourly.py (+ helper.sh, do not remove) |") + hist
    h = make_home(routines=r)
    rc, out, err, m = run(h, ["--fix"])
    assert routines_of(h) == r and "Vault in sync" in out, out


@case
def code_in_notes_is_never_edited():
    body = ('- step\n  ```bash\n  [[ -n "$TOKEN" ]] || exit 1\n  ```\n\n          [[Deep]] code inside the list\n\nText.\n\n    [[Gone]] in an indented block\n'
            'run [[ -f x ]] now and ``[[Also Gone]]``\n~~~\n[[Unclosed]]\n')
    h = make_home(extra_notes={"Ops.md": body})
    rc, out, err, m = run(h, ["--fix"])
    assert open(vpath(h, "Ops.md")).read() == body and "Vault in sync" in out, out


@case
def unreadable_folder_never_costs_a_link():
    h = make_home(extra_notes={"People/Kids/Francesca.md": "x\n", "Ops.md": "[[Francesca#Allergies]]\n"})
    d = vpath(h, "People/Kids")
    os.chmod(d, 0)
    try:
        rc, out, err, m = run(h, ["--fix"])
    finally:
        os.chmod(d, 0o755)
    assert open(vpath(h, "Ops.md")).read() == "[[Francesca#Allergies]]\n" and "can't be listed" in out, out


@case
def heading_anchor_survives():
    h = make_home(extra_notes={"Ops.md": "[[Old Box#Wifi]] and [[skills-moc#Archived|x]]\n"})
    fix_twice(h)
    assert open(vpath(h, "Ops.md")).read() == "Old Box#Wifi and [[Skills MOC#Archived|x]]\n"


@case
def moc_move_takes_sub_bullets():
    moc = "# MOC\n## Built by Ham\n- [[Tool]]\n- [[Lib]]\n  - DO NOT run by hand\n\n## Bundled / Hermes Agent\n\n## Archived (in skills/.archive/)\n- `old-skill`\n"
    h = make_home(extra_notes={MOC: moc, "Hermes Agent/Skills/Lib.md": "Origin: bundled.\n"})
    fix_twice(h)
    assert "## Bundled / Hermes Agent\n- [[Lib]]\n  - DO NOT run by hand\n" in moc_of(h), moc_of(h)


@case
def skill_placeholders_files_code_and_history_left_alone():
    tool = "Hermes Agent/Skills/Tool.md"
    body = ("**Built by Ham.** Skill: `~/.hermes/skills/cat/tool` (v1.2.0).\n")
    other = "Hermes Agent/Skills/Other.md"
    text = ("**Built by Ham.**\n- state in `~/.hermes/skills/cat/tool/state/<date>.json`\n- logs `~/.hermes/skills/cat/tool/*.log`\n"
            "```\ncp -r draft ~/.hermes/skills/my-new-skill\n```\n- 05-02 first release at `~/.hermes/skills/cat/tool` (v1.0.0)\n"
            "- see `~/.hermes/skills/cat/tool/notes.md`\n")
    h = make_home(extra_notes={other: text, "Home.md": "[[Ops]] [[Routines]] [[Tool]] [[Ham]] [[Other]]\n",
                               MOC: "# MOC\n## Built by Ham\n- [[Other]]\n- [[Tool]]\n\n## Bundled / Hermes Agent\n\n## Archived (in skills/.archive/)\n- `old-skill`\n"})
    rc, out, err, m = run(h, ["--fix"])
    assert open(vpath(h, other)).read() == text and "Vault in sync" in out, out


@case
def model_line_with_alias_or_history():
    ops = OPS.replace('- `pro` (alias "pro"): `model-p`', "- `pro` (alias: `p`): `model-old`").replace(
        "- `default` (active): **`model-a`**", "- `default`: moved off **`model-old`**, now **`model-a`**")
    h = make_home(extra_notes={"Hermes Agent/Operations.md": ops})
    fix_twice(h)
    t = open(vpath(h, "Hermes Agent/Operations.md")).read()
    assert "(alias: `p`): `model-p`" in t and "moved off **`model-old`**, now **`model-a`**" in t, t


@case
def past_tense_earlier_in_a_line_does_not_freeze_it():
    tool = "Hermes Agent/Skills/Tool.md"
    body = ("**Built by Ham.** Says when a skill was last used (2026-09-29). Skill: `~/.hermes/skills/cat/tool` (v1.0.0).\n"
            "- Polls: `aaaaaaaaaa01` (daytime `0 4 * * *`) + `cccccccccc03` (overnight `0 2 * * *`)\n")
    h = make_home(extra_notes={tool: body})
    seen(h, aaaaaaaaaa01=["0 4 * * *"], cccccccccc03=["0 2 * * *"])
    fix_twice(h)
    t = open(vpath(h, tool)).read()
    assert "(v1.2.0)" in t and "(daytime `25 7 * * 2,3,4`)" in t and "(overnight `0 * * * *`)" in t, t


@case
def odd_but_ordinary_input_never_causes_an_edit():
    tool = "Hermes Agent/Skills/Tool.md"
    body = ("**Built by Ham.** Skill: `~/.hermes/skills/cat/tool` (v1.2.0).\n- NFC link [[Cafe\u0301]] and [[Caf\u00e9]]\n"
            "- Job `aaaaaaaaaa01` usually lands ~07:40\n- cron fix in commit `3f9a1c2b7d4e`\n")
    me = "# Ham\nVIP `mom@example.com`. Channel 1000000000000000001.\n## Family\n- Mom mom@example.com.\n"
    h = make_home(extra_notes={tool: body, "People/Anthony (Ham).md": me, "Cafe\u0301.md": "x\n"})
    skill(h, "cat/tool", version="v1.2.0")
    skill(h, "cat/cc bill", author="someone")
    open(vpath(h, "Hermes Agent/Skills/Tool.md"), "a").write("- also `~/.hermes/skills/cat/cc bill` and `~/.hermes/skills/email-*`\n")
    open(os.path.join(h, ".env"), "w", encoding="utf-8-sig").write("SOME_API_KEY=x\nDISCORD_HOME_CHANNEL=1000000000000000001\n")
    before = snapshot(h)
    rc, out, err, m = run(h, ["--fix"])
    assert snapshot(h) == before and "Vault in sync" in out, out


@case
def moved_skill_prefers_the_live_copy():
    tool = "Hermes Agent/Skills/Tool.md"
    h = make_home(extra_notes={tool: "**Built by Ham.** Skill: `~/.hermes/skills/old/tool` (v1.0.0).\n"})
    os.makedirs(os.path.join(h, "skills/.archive/tool"))
    open(os.path.join(h, "skills/.archive/tool/SKILL.md"), "w").write("---\nname: tool\n---\n")
    run(h, ["--fix"])
    assert "`~/.hermes/skills/cat/tool` (v1.2.0)" in open(vpath(h, tool)).read()


@case
def unknown_schedule_and_bare_ids_are_not_guessed():
    jobs = [{"id": "aaaaaaaaaa01", "name": "Morning Thing", "script": "morning.py", "enabled": True}] + JOBS[1:] + \
           [job("dddddddddd04", "Bare", "0 1 * * *", "bare.py")]
    r = ROUTINES.replace("**2 active", "**3 active") + "| dddddddddd04 | Bare | 01:00 | bare.py | |\n"
    h = make_home(jobs=jobs, routines=r)
    rc, out, err, m = run(h, ["--fix"])
    assert routines_of(h) == r and "can't use" in out, out


@case
def orphaned_second_table_is_not_silent():
    r = ROUTINES + "\n## Extra jobs\n| ID | Name | Schedule | Script |\n|---|---|---|---|\n| `abcabcabc123` | Gone | `0 6 * * *` | g.py |\n"
    h = make_home(routines=r)
    rc, out, err, m = run(h, ["--fix"])
    assert "lists no current job" in out and routines_of(h) == r, out


@case
def learned_rules_run_when_yaml_is_only_on_the_wrappers_path():
    h = make_home()
    open(os.path.join(h, "scripts/learned_rules.json"), "w").write(
        '{"rules": [{"id": "r1", "kind": "require_in_note", "note": "Ops.md", "must": "zzz"}]}')
    rc, out, err, m = run(h, [])
    assert "missing required text 'zzz'" in out, out


@case
def times_that_are_not_the_schedule_stay():
    cell = "`0 18 * * *` (window starts 06:00)"
    tool = "Hermes Agent/Skills/Tool.md"
    body = "**Built by Ham.** Skill: `~/.hermes/skills/cat/tool` (v1.2.0).\n- Last good run of `aaaaaaaaaa01`: Tue 07:31\n"
    r = ROUTINES.replace("18:00 (`0 18 * * *`)", cell)
    h = make_home(routines=r, extra_notes={tool: body})
    rc, out, err, m = run(h, ["--fix"])
    assert routines_of(h) == r and open(vpath(h, tool)).read() == body and "Vault in sync" in out, out


@case
def doubled_markers_and_one_id_on_two_lines_converge():
    jobs = JOBS[:2] + [job("abcdef123456", "Gone", "0 1 * * *", "g.py")]
    r = ROUTINES.replace("| Morning Thing |", "| Morning Thing [PAUSED] (paused) |").replace("**2 active + 1", "**3 active + 1") + \
        "| `cccccccccc03` | Hourly | every hour (`0 * * * *`) | hourly.py | |\n| `abcdef123456` | Gone | daily 01:00 (`0 1 * * *`) | g.py | |\n"
    r = r.replace("| `cccccccccc03` | Hourly | every hour, 24/7 (`0 * * * *`) | hourly.py | [[Ops]] |\n", "")
    note = "- job `abcdef123456` cleans up\n- `abcdef123456` cron note\n"
    h = make_home(jobs=JOBS, routines=r, extra_notes={"Ops.md": note})
    fix_twice(h)
    assert open(vpath(h, "Ops.md")).read().count("(retired job)") == 2, open(vpath(h, "Ops.md")).read()


@case
def a_time_merely_near_a_job_id_stays():
    body = HEAD + ("- If nothing has posted by 09:00, `aaaaaaaaaa01` is stuck.\n- Backup finishes after 03:00, `aaaaaaaaaa01` reads it.\n"
                   "- The window closes at 23:00 - `aaaaaaaaaa01` must be done by then.\n")
    h = make_home(extra_notes={TOOL: body})
    seen(h, aaaaaaaaaa01=["0 9 * * *", "0 3 * * *", "0 23 * * *"])
    rc, out, err, m = run(h, ["--fix"])
    assert note_of(h) == body and "Vault in sync" in out, out


@case
def history_change_records_and_code_stay():
    body = HEAD + ("## 2026-10-01\n- Scheduled `aaaaaaaaaa01` at 06:00 (`0 6 * * *`)\n## Now\n"
                   "- `aaaaaaaaaa01`: 06:00 → 07:25 (moved 1 Dec)\n- `aaaaaaaaaa01` fires at 23:25 UTC (07:25 SGT)\n"
                   "- `aaaaaaaaaa01` at 06:00 until 2026-11-01\n- `aaaaaaaaaa01` (06:00) was the old slot\n"
                   "- Old time for `aaaaaaaaaa01`: 06:00\n- Proposed: `aaaaaaaaaa01` at 06:00 (not applied)\n"
                   "- Do not run `aaaaaaaaaa01` at 06:00\n- `aaaaaaaaaa01` (daytime `25 7 * * 2,3,4`) + `cccccccccc03` (was `0 6 * * *`)\n"
                   "```\n`aaaaaaaaaa01` at 06:00 (`0 6 * * *`) and cron `deadbeef0001`\n```\n")
    day = "`aaaaaaaaaa01` at 06:00 and cron `deadbeef0002`\n"
    h = make_home(extra_notes={TOOL: body, "Journal/2026-10-01.md": day})
    seen(h, aaaaaaaaaa01=["0 6 * * *"], cccccccccc03=["0 6 * * *"])
    rc, out, err, m = run(h, ["--fix"])
    assert note_of(h) == body and note_of(h, "Journal/2026-10-01.md") == day and "Vault in sync" in out, out


@case
def every_known_shape_is_updated_once_the_old_time_is_proven():
    body = HEAD + ("- Morning `aaaaaaaaaa01` - `28 7 * * 2,3,4` (Tue/Wed/Thu 07:28) -> discord:1\n"
                   "- Attends My First Skool; added later. Drives it (Tue/Wed/Thu 07:28, cron `aaaaaaaaaa01`).\n"
                   "- Check (Tue/Wed/Thu 07:28, cron `aaaaaaaaaa01`).\n- Reminder at 07:28 (cron `aaaaaaaaaa01`).\n"
                   "- Not the same job (cron `aaaaaaaaaa01`, `morning.py`, Tue/Wed/Thu 07:28) - see it.\n"
                   "- Monthly cron `aaaaaaaaaa01`, `no_agent`, **Tue/Wed/Thu 07:28 SGT** (`28 7 * * 2,3,4`), runs.\n"
                   "- cron `aaaaaaaaaa01` (`28 7 * * 2,3,4`, both cards, x.py) - never run manually. See it.\n"
                   "- parent\n\t- `aaaaaaaaaa01` - `28 7 * * 2,3,4` (was 07:00)\n")
    h = make_home(extra_notes={TOOL: body})
    seen(h, aaaaaaaaaa01=["28 7 * * 2,3,4"])
    fix_twice(h)
    want = body.replace("07:28", "07:25").replace("`28 7", "`25 7")
    assert note_of(h) == want, note_of(h)


@case
def a_time_claim_without_proof_is_reported_not_edited():
    body = HEAD + "- Paused `bbbbbbbbbb02` at 19:00\n"
    h = make_home(extra_notes={TOOL: body})
    rc, out, err, m = run(h, ["--fix"])
    assert note_of(h) == body and "19:00" in out, out


@case
def old_schedules_are_remembered_between_runs():
    body = HEAD + "- Weekly check, Tue 07:25 (cron `aaaaaaaaaa01`).\n"
    h = make_home(extra_notes={TOOL: body})
    run(h, [])
    open(os.path.join(h, "cron", "jobs.json"), "w").write(json.dumps({"jobs": moved("40 8 * * 2,3,4")}))
    run(h, [])                                   # a detect-only run in between must not forget 07:25
    fix_twice(h)
    assert "Tue 08:40 (cron `aaaaaaaaaa01`)" in note_of(h), note_of(h)


@case
def removed_job_with_no_trace_is_reported_until_seen():
    body = HEAD + "**Job ID:** `deadbeef0001`\nThe weather alert `deadbeef0002` sends a map.\n"
    h = make_home(extra_notes={TOOL: body})
    rc, out, err, m = run(h, ["--fix"])
    assert note_of(h) == body and "deadbeef0001" in out and "deadbeef0002" in out, out
    seen(h, deadbeef0001=["0 1 * * *"])
    run(h, ["--fix"])
    assert "`deadbeef0001` (retired job)" in note_of(h), note_of(h)


@case
def pro_model_is_the_token_after_its_label():
    for line in ("- `pro`: `model-x` (fallback: `model-b`)", "- `pro` (alias: `p`): `model-x` · reasoning: `high`"):
        h = make_home(extra_notes={"Hermes Agent/Operations.md": OPS.replace('- `pro` (alias "pro"): `model-p`', line)})
        fix_twice(h)
        assert line.replace("model-x", "model-p") in note_of(h, "Hermes Agent/Operations.md"), note_of(h, "Hermes Agent/Operations.md")


@case
def a_remark_time_does_not_hide_or_replace_the_schedule_time():
    cases = [("07:25 (`25 7 * * 2,3,4`) (was 07:00 until 12-01)", "0 8 * * 2,3,4", "08:00 (`0 8 * * 2,3,4`) (was 07:00 until 12-01)"),
             ("07:00 (`25 7 * * 2,3,4`), retries at 07:45", "25 7 * * 2,3,4", "07:25 (`25 7 * * 2,3,4`), retries at 07:45"),
             ("`30 7 * * *` — daily 07:30", "0 8 * * *", "`0 8 * * *` — daily 08:00"),
             ("Weekdays — 07:00 (`25 7 * * 1-5`)", "25 7 * * 1-5", "Weekdays — 07:25 (`25 7 * * 1-5`)"),
             ("07:25 (`25 7 * * 2,3,4`) (skips public holidays)", "25 7 * * 1-5", "Mon-Fri 07:25 (`25 7 * * 1-5`) (skips public holidays)")]
    for before, expr, after in cases:
        r = ROUTINES.replace("Tue/Wed/Thu 07:25 (`25 7 * * 2,3,4`)", before)
        h = make_home(jobs=moved(expr), routines=r)
        fix_twice(h)
        assert "| %s |" % after in routines_of(h), (before, routines_of(h))


@case
def nested_bullets_and_latest_lines_are_still_checked():
    body = HEAD + "- parent\n\t- [[Gone Note]] here\n\n        - deeper [[Gone Too]]\n"
    other = "**Latest version:** `~/.hermes/skills/cat/tool` (v1.0.0)\n"
    h = make_home(extra_notes={TOOL: body, "Hermes Agent/Skills/Other.md": other})
    run(h, ["--fix"])
    assert "[[" not in note_of(h).split("parent")[1], note_of(h)
    assert "(v1.2.0)" in note_of(h, "Hermes Agent/Skills/Other.md")


@case
def channel_id_changes_only_where_the_note_declares_it():
    body = ("# Ops\nAlerts channel: 2000000000000000002 (kept separate from DISCORD_HOME_CHANNEL)\n"
            "2026-10-01: DISCORD_HOME_CHANNEL was 3000000000000000003 before the server move\n")
    h = make_home(extra_notes={"Hermes Agent/Operations.md": OPS.replace("Home channel 1000000000000000001.\n", body)})
    before = note_of(h, "Hermes Agent/Operations.md")
    rc, out, err, m = run(h, ["--fix"])
    assert note_of(h, "Hermes Agent/Operations.md") == before and "not found in note" in out, out


@case
def hand_kept_tables_and_dated_lines_keep_their_shape():
    hand = "## Retired jobs\n| ID | Why | When |\n|----|-----|------|\n| `eeeeeeeeee05` | old | May |\n"
    past = "## Schedule history\n| ID | Name | Schedule |\n|----|------|----------|\n| `aaaaaaaaaa01` | Morning | 06:00 (`0 6 * * *`) |\n"
    r = ROUTINES.replace("Scheduled jobs - **2", "- 2026-10-01: was **7 active + 2 paused**\n\nScheduled jobs - **9") + \
        "| `ffffffffff06` | Gone | daily 01:00 (`0 1 * * *`) | g.py | |\n\n" + hand + "\n" + past
    h = make_home(routines=r)
    fix_twice(h)
    t = routines_of(h)
    assert hand in t and past in t and "was **7 active + 2 paused**" in t and "**2 active + 1 paused**" in t, t
    assert "| `ffffffffff06` | Gone |" in t and t.index("`ffffffffff06`") > t.index("| `eeeeeeeeee05`"), t
    ls = t.splitlines()
    assert ls[next(n for n, l in enumerate(ls) if "ffffffffff06" in l) - 1].startswith("|---"), t


@case
def a_moved_skill_keeps_its_one_note():
    note = "**Built by Ham.** Skill: `~/.hermes/skills/old/my-skill` (v1.0.0).\n"
    h = make_home(extra_notes={"Hermes Agent/Skills/Cool Thing.md": note})
    skill(h, "cat/my-skill")
    run(h, ["--fix"])
    assert not os.path.exists(vpath(h, "Hermes Agent/Skills/My Skill.md"))
    assert "skills/cat/my-skill" in note_of(h, "Hermes Agent/Skills/Cool Thing.md")


@case
def marks_and_paused_words_are_only_touched_where_they_belong():
    body = HEAD + "- See `~/.hermes/skills/cat/tool`; replaced `~/.hermes/skills/cat/gone` (no longer installed)\n"
    r = ROUTINES.replace("| Morning Thing |", "| Morning Thing **[PAUSED]** since 12-01 |") + \
        "\n## Household\n| ID | Name | Schedule |\n|----|------|----------|\n| `eeeeeeeeee05` | Bins | Mon |\n"
    h = make_home(routines=r, extra_notes={TOOL: body})
    rc, out, err, m = run(h, ["--fix"])
    assert note_of(h) == body and routines_of(h) == r, out
    assert "still says paused" in out and "eeeeeeeeee05" in out, out


@case
def new_rows_leave_unrelated_columns_empty_and_c_is_not_cpp():
    r = ROUTINES.replace("Skill / deliver |", "Last verified |").replace("| [[Ops]] |", "| May |")
    r = r.replace("| `cccccccccc03` | Hourly | every hour, 24/7 (`0 * * * *`) | hourly.py | May |\n", "")
    h = make_home(routines=r, extra_notes={"C++.md": "x\n", "Hub.md": "[[C++]] and [[C]]\n"})
    fix_twice(h)
    row = [l for l in routines_of(h).splitlines() if "cccccccccc03" in l][0]
    assert row.endswith("| hourly.py ||") and note_of(h, "Hub.md") == "[[C++]] and C\n", (row, note_of(h, "Hub.md"))


@case
def skill_history_stays_and_archive_categories_are_not_skills():
    body = (HEAD + "- `~/.hermes/skills/cat/tool` (v1.0.0) was the first release.\n## Changelog\n"
            "- Shipped `~/.hermes/skills/cat/tool` (v1.0.0)\n")
    moc = "# MOC\n## Built by Ham\n- [[Tool]]\n\n## Bundled / Hermes Agent\n\n## Archived\n- `old-skill`\n- `nested` - x\n"
    h = make_home(extra_notes={TOOL: body, MOC: moc})
    os.makedirs(os.path.join(h, "skills/.archive/devops/nested"))
    open(os.path.join(h, "skills/.archive/devops/nested/SKILL.md"), "w").write("---\nname: nested\n---\n")
    rc, out, err, m = run(h, ["--fix"])
    assert note_of(h) == body and moc_of(h) == moc and "Vault in sync" in out, out


@case
def ordinary_sentences_are_never_rewritten_even_with_a_proven_old_value():
    body = HEAD + ("- We no longer run `aaaaaaaaaa01` at 06:00.\n- Stopped running `aaaaaaaaaa01` at 06:00.\n"
                   "- Rescheduled `aaaaaaaaaa01` at 06:00 to 07:25.\n- Rollback: set `aaaaaaaaaa01` schedule `0 6 * * *`.\n"
                   "- In November `aaaaaaaaaa01` at 06:00 sent three duplicates.\n- Incident on 3 Dec — 06:00 (cron `aaaaaaaaaa01`) double-posted.\n"
                   "- The 06:00 (cron `aaaaaaaaaa01`) run double-posted.\n- We used `aaaaaaaaaa01` (`0 6 * * *`) before switching.\n"
                   "- Rollback: `aaaaaaaaaa01` - `0 6 * * *`.\n## 1 Dec 2026\n- `aaaaaaaaaa01` - `0 6 * * *`\n"
                   "- Shipped `~/.hermes/skills/cat/tool` (v1.0.0)\n")
    h = make_home(extra_notes={TOOL: body})
    seen(h, aaaaaaaaaa01=["0 6 * * *"])
    run(h, ["--fix"])
    assert note_of(h) == body, note_of(h)


@case
def a_title_or_code_comment_with_log_or_daily_does_not_switch_checks_off():
    body = ("# Food Log\n## Log format\nSkill: `~/.hermes/skills/cat/tool` (v1.0.0)\n```sh\n# tail the log\n```\n"
            "- cron `deadbeef0001` sends it\n")
    daily = "**Built by Ham.** Skill: `~/.hermes/skills/cat/tool` (v1.0.0).\n"
    h = make_home(extra_notes={TOOL: body, "Hermes Agent/Skills/Daily Brief.md": daily})
    rc, out, err, m = run(h, ["--fix"])
    assert "(v1.2.0)" in note_of(h) and "(v1.2.0)" in note_of(h, "Hermes Agent/Skills/Daily Brief.md"), out
    assert "deadbeef0001" in out, out


@case
def a_time_in_a_schedule_cell_is_the_schedule_unless_it_is_a_remark():
    for words in ("~07:25", "Each weekday at 07:25", "Posts 07:25", "07:25 sharp", "07:25 Singapore time", "Mon–Fri, posts at 07:25"):
        r = ROUTINES.replace("Tue/Wed/Thu 07:25 (`25 7 * * 2,3,4`)", "%s (`25 7 * * 2,3,4`)" % words)
        h = make_home(jobs=moved("0 8 * * 2,3,4"), routines=r)
        fix_twice(h)
        row = [l for l in routines_of(h).splitlines() if "aaaaaaaaaa01" in l][0]
        assert "07:25" not in row and "08:00" in row, (words, row)


@case
def channel_id_and_code_are_left_where_they_are_not_declarations():
    body = ("# Ops\n```\nDISCORD_HOME_CHANNEL=3000000000000000003\n```\n"
            "pro profile: DISCORD_HOME_CHANNEL=3333333333333333333\n## Example\n    link = \"[[Not A Note]]\"\n")
    ops = OPS.replace("Home channel 1000000000000000001.\n", body).replace('`model-p`', '`model-x → model-p`')
    h = make_home(extra_notes={"Hermes Agent/Operations.md": ops})
    run(h, ["--fix"])
    assert note_of(h, "Hermes Agent/Operations.md") == ops, note_of(h, "Hermes Agent/Operations.md")


@case
def a_tag_keeps_its_days_and_remarks_right():
    body = HEAD + ("- Morning `aaaaaaaaaa01` - `28 7 * * 2,3,4` (Tue/Wed/Thu 07:28) -> discord:1\n"
                   "- (cron `aaaaaaaaaa01`, Tue/Wed/Thu 07:28, was 07:00)\n")
    h = make_home(jobs=moved("30 8 * * 1-5"), extra_notes={TOOL: body})
    seen(h, aaaaaaaaaa01=["28 7 * * 2,3,4"])
    run(h, ["--fix"])
    lines = note_of(h).splitlines()
    assert lines[1] == "- Morning `aaaaaaaaaa01` - `30 8 * * 1-5` (Mon-Fri 08:30) -> discord:1", lines
    assert lines[2] == "- (cron `aaaaaaaaaa01`, Mon-Fri 08:30, was 07:00)", lines


@case
def a_pro_line_that_already_names_the_model_is_reported_not_rewritten():
    ops = OPS.replace('`model-p`', '`model-x` → `model-p`')
    h = make_home(extra_notes={"Hermes Agent/Operations.md": ops})
    rc, out, err, m = run(h, ["--fix"])
    assert note_of(h, "Hermes Agent/Operations.md") == ops and "not changed" in out, out


@case
def a_tag_is_left_when_its_words_are_not_plainly_the_old_schedule():
    lines = ["- (Sun 09:00, cron `aaaaaaaaaa01`)", "- Sundays at 09:00 (cron `aaaaaaaaaa01`)",
             "- `aaaaaaaaaa01` - `0 9 * * 0` (Sat and Sun 09:00)", "- `aaaaaaaaaa01` - `0 9 * * 0` (every Sunday 09:00)",
             "- `aaaaaaaaaa01` - `0 9 * * 0` (9am)", "- `aaaaaaaaaa01` (`10 7 * * *`, was `0 9 * * 0`)",
             "- Before: `aaaaaaaaaa01` - `0 9 * * 0`", "- 2026-10-01 set up:\n\t- `aaaaaaaaaa01` - `0 9 * * 0`",
             "## Schedule set up (2026-10-01)\n- `aaaaaaaaaa01` - `0 9 * * 0`"]
    body = HEAD + "\n".join(lines) + "\n"
    h = make_home(jobs=moved("0 10 * * 1"), extra_notes={TOOL: body, "Changelog.md": "- `aaaaaaaaaa01` - `0 9 * * 0`\n"})
    seen(h, aaaaaaaaaa01=["0 9 * * 0"])
    run(h, ["--fix"])
    got = note_of(h)
    assert got == body.replace("(Sun 09:00, cron", "(Mon 10:00, cron"), got
    assert note_of(h, "Changelog.md") == "- `aaaaaaaaaa01` - `0 9 * * 0`\n"


@case
def schedule_cells_keep_unrelated_times_and_hand_text():
    for extra in ("feeds the 08:00 digest", "(timeout 5:00)", "ready for the 09:00 standup"):
        r = ROUTINES.replace("07:25 (`25 7 * * 2,3,4`)", "07:25 (`25 7 * * 2,3,4`), %s" % extra)
        h = make_home(routines=r)
        rc, out, err, m = run(h, ["--fix"])
        assert routines_of(h) == r and "Vault in sync" in out, out
    r = ROUTINES.replace("Tue/Wed/Thu 07:25 (`25 7 * * 2,3,4`)", "07:25 (`25 7 * * 2,3,4`), skips SG public holidays")
    h = make_home(jobs=moved("0 6 * * 1-5"), routines=r)
    fix_twice(h)
    assert "| Mon-Fri 06:00 (`0 6 * * 1-5`), skips SG public holidays |" in routines_of(h), routines_of(h)


# ---------- the Discord card (1.5.0) ----------
def posted(h, argv=("--fix", "--post-home")):
    """(the text that went to Discord, stdout) for a run whose posts all succeed."""
    rc, out, err, m = run(h, list(argv), post=lambda n: True)
    assert "card failed" not in err, err
    return "\n".join(c.rstrip("\n") for c in m.post_calls), out


MONITORS = [job("dddddddddd04", "Monitor (hourly)", "0 * * * *", "um.py"),
            job("eeeeeeeeee05", "Monitor (23:30)", "30 23 * * *", "um.py")]


@case
def card_has_one_row_per_note_and_stdout_keeps_the_full_report():
    h = make_home(jobs=JOBS + MONITORS)
    skill(h, "cat/tool", version="1.3.0")
    card, out = posted(h)
    assert card == ("## 🟢 Vault up to date · nothing for you\n"
                    "**Tool** · v1.2.0 → v1.3.0\n"
                    "**Routines** · added 2 jobs: Monitor (hourly), Monitor (23:30) · active 2 → 4"), card
    assert "Auto-fixed (4)" in out and "`dddddddddd04`" in out and "version note=v1.2.0 actual=v1.3.0" in out, out


@case
def card_puts_what_needs_a_person_first():
    body = HEAD + "- `aaaaaaaaaa01` posts at 07:25 and `0 9 * * 0` was never its expr.\n"
    h = make_home(jobs=moved("40 7 * * 2,3,4"), extra_notes={TOOL: HEAD + "Job `aaaaaaaaaa01` runs at 07:25 each time.\n"})
    skill(h, "cat/tool", version="1.3.0")
    card, out = posted(h)
    lines = card.split("\n")
    assert lines[:3] == ["## 🟠 Vault · 1 thing for you",
                         "👉 **Tool** · says 07:25 for Morning Thing, job runs **07:40**",
                         "↳ I didn't change it. If that line is about today's schedule, edit it."], card
    assert "**Routines** · Morning Thing 07:25 → 07:40" in lines and "**Tool** · v1.2.0 → v1.3.0" in lines, card


@case
def card_says_when_a_decision_changed_and_how_long_it_has_been_open():
    h = review_home()
    days = ["2026-01-01", "2026-01-02"]
    card, out = posted(h)
    assert card.startswith("## 🟠 Vault · 2 things for you\n"), card
    assert "👉 **Decisions** · says curator is off, the config has it on\n↳ Was that change on purpose?" in card, card
    state = os.path.join(h, "scripts", ".vault_audit_state.json")
    data = json.load(open(state))
    data["runs"] = [dict(data["runs"][-1], date=d + " 10:30") for d in days]
    open(state, "w").write(json.dumps(data))
    card, out = posted(h)
    assert "📌 Flagged on 3 of the last 3 audit days." in card, card


@case
def card_shortens_long_rows_but_never_drops_an_item():
    extra = [job("%012x" % (0xabc000000000 + i), "Job %d" % i, "0 %d * * *" % i, "j.py") for i in range(1, 8)]
    links = "".join("[[Nowhere %d]]\n" % i for i in range(40))
    h = make_home(jobs=JOBS + extra, extra_notes={"Ops.md": links})
    card, out = posted(h)
    assert "added 7 jobs: Job 1, Job 2, Job 3, Job 4 +3 more" in card, card
    m = run(make_home(extra_notes={"Ops.md": links}), [])[3]
    m.FINDINGS[:] = [dict(check="links", sev="review", target="Ops.md", detail="dangling wikilink [[N%d]]" % i,
                          fix=None, action=None, at=None, applied=False) for i in range(40)]
    big = m.build_digest()
    assert big.startswith("## 🟠 Vault · 40 things for you") and big.count("👉") == 40, big


@case
def card_marks_a_fix_that_did_not_apply():
    m = run(make_home(), [])[3]
    m.FINDINGS[:] = [dict(check="skill-version", sev="review", target="Hermes Agent/Skills/Tool.md",
                          detail="cat/tool version note=v1.0.0 actual=v1.2.0 [auto-fix skipped: anchor gone]",
                          fix=None, action=None, at=None, applied=False)]
    assert m.build_digest() == ("## 🟠 Vault · 1 thing for you\n👉 **Tool** · couldn't apply: v1.0.0 → v1.2.0\n"
                                "↳ The automatic fix didn't work."), m.build_digest()


@case
def card_shows_an_unknown_finding_and_a_crashed_check_in_words():
    m = run(make_home(), [])[3]
    f = dict(fix=None, action=None, at=None, applied=False, sev="review")
    m.FINDINGS[:] = [dict(f, check="brand-new", target="Ops.md", detail="something nobody has worded yet"),
                     dict(f, check="check_crons", target="(audit)", detail="check_crons raised KeyError: 'x' — that check did not run")]
    card = m.build_digest()
    assert "👉 **Ops** · something nobody has worded yet" in card, card
    assert "👉 **Audit** · the crons check crashed and didn't run" in card, card


@case
def card_that_cannot_be_drawn_falls_back_to_the_full_report():
    m = run(make_home(), [])[3]
    m.build_digest = lambda: {}["boom"]
    with redirect_stderr(io.StringIO()):
        assert m._card("THE FULL REPORT") == "THE FULL REPORT"


def card_of(h):
    """The card for a --fix run, built from the same findings the run posted."""
    return run(h, ["--fix"])[3].build_digest()


def rules_home(*rules, **notes):
    h = make_home(extra_notes={"Ops.md": notes.get("body", "x\n")})
    open(os.path.join(h, "scripts", "learned_rules.json"), "w").write(json.dumps({"rules": list(rules)}))
    return h


@case
def card_shows_rule_values_whole_and_exactly():
    value = {"id": "v", "kind": "value_equals", "note": "Ops.md", "anchor": "name: (\\w+)", "truth_source": "config",
             "truth_path": "bot.name"}
    h = rules_home(value, body="name: Hermes\n")
    open(os.path.join(h, "config.yaml"), "a").write("bot:\n  name: \"Ham's bot — v2\"\n")
    assert "bot.name says `Hermes`, it is `Ham's bot — v2`" in card_of(h), card_of(h)
    for must in ("## Backups — encrypted only", "**Owner:** Ham", "[PAUSED]"):
        h = rules_home({"id": "r", "kind": "require_in_note", "note": "Ops.md", "must": must, "why": "recorded decision"})
        card = card_of(h)
        assert "👉 **Ops** · is missing `%s`\n↳ recorded decision" % must in card, card


@case
def card_names_the_rule_that_could_not_run():
    rules = [{"id": i, "kind": "value_equals", "note": "Ops.md", "anchor": "n: (\\w+)", "truth_source": "config",
              "truth_path": "no.such"} for i in ("first", "second")]
    card = card_of(rules_home(*rules, body="n: 1\n"))
    assert "rule first couldn't be checked: the live value wasn't found" in card, card
    assert "rule second couldn't be checked" in card, card


@case
def card_advice_for_a_removed_job_actually_clears_it():
    line = "Watcher `a1b2c3d4e5f6` posts the summary.\n"
    h = make_home(extra_notes={"Ops.md": line})
    card = card_of(h)
    assert "add `(retired job)` right after the id" in card, card
    open(vpath(h, "Ops.md"), "w").write(line.replace("f6`", "f6` (retired job)"))
    assert "a1b2c3d4e5f6" not in card_of(h), card_of(h)


@case
def count_fix_changes_the_current_line_not_a_dated_one():
    old = "## History\n- 2026-06-01 note\nScheduled jobs - **2 active + 1 paused**.\n\n## Now\n"
    r = ROUTINES.replace("# Routines\n\n", "# Routines\n\n" + old)
    h = make_home(jobs=JOBS + MONITORS[:1], routines=r)
    out, _ = fix_twice(h)
    got = routines_of(h)
    assert got.count("**2 active + 1 paused**") == 1 and got.count("**3 active + 1 paused**") == 1, got
    assert got.index("**2 active") < got.index("## Now") < got.index("**3 active"), got


@case
def card_counts_jobs_that_share_a_name():
    twins = [job("%012x" % (0xfee000000000 + i), "Reminder", "0 %d * * *" % i, "r.py") for i in (1, 2, 3)]
    card = card_of(make_home(jobs=JOBS + twins))
    assert "added 3 jobs: Reminder ×3 · active 2 → 5" in card, card


@case
def card_uses_the_id_for_a_job_with_no_name():
    nameless = dict(job("abcdefabc123", "x", "0 9 * * *", "n.py"), name=None)
    card = card_of(make_home(jobs=JOBS + [nameless]))
    assert "added job: `abcdefabc123`" in card and "None" not in card, card


@case
def card_shows_a_change_of_day():
    h = make_home(jobs=moved("0 8 * * 3"), extra_notes={"Ops.md": "- `aaaaaaaaaa01` - `25 7 * * 2,3,4` (Tue/Wed/Thu 07:25)\n"})
    seen(h, aaaaaaaaaa01=["25 7 * * 2,3,4"])
    card = card_of(h)
    assert "**Ops** · Morning Thing Tue/Wed/Thu 07:25 → Wed 08:00" in card, card
    h = make_home(jobs=moved("40 7 * * 2,3,4"), extra_notes={"Ops.md": "- `aaaaaaaaaa01` - `25 7 * * 2,3,4` (Tue/Wed/Thu 07:25)\n"})
    seen(h, aaaaaaaaaa01=["25 7 * * 2,3,4"])
    card = card_of(h)
    assert "**Ops** · Morning Thing 07:25 → 07:40" in card, card


@case
def card_keeps_the_value_needed_to_act():
    h = make_home(extra_notes={"Hermes Agent/Operations.md": OPS.replace("Home channel 1000000000000000001.\n", ""),
                               "Hermes Agent/Decisions.md": "# Decisions\nnothing here\n"})
    card = card_of(h)
    assert "home channel `1000000000000000001`" in card, card
    assert "Add `` `curator.enabled: false` `` to it" in card, card


@case
def card_with_an_undecodable_name_still_posts():
    m = run(make_home(), [])[3]
    m.FINDINGS[:] = [dict(check="archive", sev="review", target=MOC, detail="archived skill 'bad\udcff' not listed in the MOC Archived section",
                          fix=None, action=None, at=None, applied=False)]
    m._card("x").encode("utf-8")


@case
def count_fix_never_edits_a_count_shown_as_code_and_copes_with_odd_separators():
    example = "```\n**2 active + 1 paused**\n```\nWrite it as `**2 active + 1 paused**`.\n\n"
    for head in (example, "2026-12-01 sync.\u2028"):
        r = ROUTINES.replace("# Routines\n\n", "# Routines\n\n" + head)
        h = make_home(jobs=JOBS + MONITORS[:1], routines=r)
        fix_twice(h)
        got = open(vpath(h, "Hermes Agent/Routines.md"), encoding="utf-8").read()
        assert got.count("**3 active + 1 paused**") == 1 and got.startswith("# Routines\n\n" + head), got


@case
def card_value_with_backticks_can_be_copied_back():
    must = "Skill: `cat/tool`"
    h = rules_home({"id": "r", "kind": "require_in_note", "note": "Ops.md", "must": must})
    assert "is missing `` Skill: `cat/tool` ``" in card_of(h), card_of(h)
    h = make_home(extra_notes={"Hermes Agent/Decisions.md": "# Decisions\nnothing here\n"})
    assert "Add `` `curator.enabled: false` `` to it, backticks included." in card_of(h), card_of(h)
    open(vpath(h, "Hermes Agent/Decisions.md"), "a").write("- `curator.enabled: false`\n")
    assert "curator" not in card_of(h), card_of(h)


@case
def card_shows_a_change_of_monthly_day():
    h = make_home(jobs=moved("0 10 28 * *"), extra_notes={"Ops.md": "- `aaaaaaaaaa01`, **27th 09:30 SGT** (`30 9 27 * *`)\n"})
    seen(h, aaaaaaaaaa01=["30 9 27 * *"])
    card = card_of(h)
    assert "27th 09:30 SGT → 28th 10:00 SGT" in card, card


@case
def card_counts_two_jobs_of_one_name_paused_together():
    pair = [job("%012x" % (0xfab000000000 + i), "Monitor", "0 %d * * *" % i, "m.py") for i in (1, 2)]
    h = make_home(jobs=JOBS + pair)
    run(h, ["--fix"])
    stopped = [dict(j, enabled=False, paused_at="2026-12-27T10:00:00+08:00") for j in pair]
    open(os.path.join(h, "cron", "jobs.json"), "w").write(json.dumps({"jobs": JOBS + stopped}))
    card = card_of(h)
    assert "Monitor paused ×2" in card, card


if __name__ == "__main__":
    failed = [r for r in RESULTS if not r[1]]
    for name, ok, msg in RESULTS:
        print("%s  %s%s" % ("PASS" if ok else "FAIL", name, ("  — " + msg[:300]) if msg else ""))
    print("\n%d/%d passed" % (len(RESULTS) - len(failed), len(RESULTS)))
    sys.exit(1 if failed else 0)
