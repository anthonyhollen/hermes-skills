#!/usr/bin/env python3
"""vault_audit.py — deterministic accuracy audit for Hermes's Obsidian vault.

Compares what the vault NOTES claim against the live GROUND TRUTH on the Pi
(config.yaml, cron/jobs.json, installed SKILL.md frontmatter, .env key names,
the email-gmail-triage VIP roster). Pure Python — zero LLM tokens.

Two severities:
  - auto   : everything with a ground truth: model names, the Routines table (rows,
             schedules, scripts, counts, [PAUSED]), job ids/times quoted in other notes,
             skill versions and paths, notes for new skills you built, the Skills MOC,
             dangling wikilinks, env-key and channel-id mentions, VIP senders, orphaned
             cron output. Applied only with --fix, always after a per-file .bak-audit-<ts>
             backup. Nothing is deleted outright: removed rows move to "Retired jobs",
             broken links become plain text, orphaned output goes to a 30-day quarantine.
  - review : only what the audit cannot safely decide: curator.enabled flipped against a
             recorded decision, a family email the triage skill does not protect, a check
             that could NOT run (never silently passed), and any change so large that it
             looks like broken input rather than drift.

Usage:
  vault_audit.py                 # detect, print report to stdout (no edits, no post)
  vault_audit.py --fix           # also apply the `auto` fixes
  vault_audit.py --post CHANNEL  # self-post a short card to a Discord channel (only if findings)
  vault_audit.py --post-home     # post to DISCORD_HOME_CHANNEL
  vault_audit.py --quiet         # suppress stdout unless delivery fails
Exit code: 0 = clean or all drift auto-fixed; 1 = anything unresolved (unfixed drift or review items);
2 = bad CLI input; 3 = a requested Discord post was not (fully) delivered; 4 = internal error.
"""
import argparse, collections, datetime, glob, hashlib, json, math, os, re, shutil, subprocess, sys, time, traceback, unicodedata
import urllib.request, urllib.error

import yaml  # PyYAML 6.x, present in the hermes venv
try:
    from re import _parser as _sre_parse   # 3.11+ (sre_parse is deprecated there)
except ImportError:                        # pragma: no cover — older interpreters
    import sre_parse as _sre_parse

# realpath: _vault_path() compares realpath()s against VAULT, so VAULT itself must be
# canonical — a symlink anywhere in the path used to make every read() "escape the vault"
# and silently skip most checks.
HOME = os.path.realpath(os.environ.get("HERMES_HOME") or os.path.expanduser("~/.hermes"))
VAULT = os.path.realpath(os.path.join(HOME, "memories", "ObsidianHam"))
HA = os.path.join(VAULT, "Hermes Agent")
SKILLS_NOTES = os.path.join(HA, "Skills")
CONFIG = os.path.join(HOME, "config.yaml")
ENVF = os.path.join(HOME, ".env")
JOBS = os.path.join(HOME, "cron", "jobs.json")
CRON_OUT = os.path.join(HOME, "cron", "output")
INSTALL = os.path.join(HOME, "skills")
ARCHIVE = os.path.join(INSTALL, ".archive")
TS = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")

# Feedback-loop state (kept beside the engine so both the live and skill-dir copies share it)
RULES_FILE = os.path.join(HOME, "scripts", "learned_rules.json")   # data-driven, learned drift rules
STATE_FILE = os.path.join(HOME, "scripts", ".vault_audit_state.json")  # recurrence log
ORPHAN_TRASH = os.path.join(HOME, "scripts", ".vault_audit_orphans")   # quarantined cron output dirs
RECUR_WINDOW = 6      # look back over this many distinct audit DAYS
RECUR_THRESHOLD = 3   # flag a review finding seen on >= this many of them
KEEP_DAYS = 30        # backups / quarantined dirs older than this are pruned on --fix
JOB_ID_RE = re.compile(r"[0-9a-f]{12}")   # Hermes cron job ids (and their output dir names)

FINDINGS = []          # dicts: check, sev ('auto'|'review'), target, detail, fix (rel,old,new)|None, action, applied bool
_BACKED_UP = set()
_WARNED = set()        # (kind, key) pairs already reported this run, so a missing input is flagged once
_JOBS = []             # one jobs.json snapshot per run, shared by every cron check: [loaded?, jobs|None]


def add(check, sev, target, detail, fix=None, action=None, at=None, card=None):
    FINDINGS.append(dict(check=check, sev=sev, target=target, detail=detail, fix=fix, action=action, at=at, card=card, applied=False))


def _warn_once(kind, key, check, target, detail):
    if (kind, key) not in _WARNED:
        _WARNED.add((kind, key))
        add(check, "review", target, detail)


# ---------- ground truth ----------
def _yaml(path):
    try:
        with open(path, encoding="utf-8") as f:
            return yaml.safe_load(f) or {}
    except Exception:
        return {}


def gt_models():
    model = lambda path: (lambda m: m if isinstance(m, dict) else {})(_yaml(path).get("model"))
    m = model(CONFIG)
    profiles = {}
    for pc in sorted(glob.glob(os.path.join(HOME, "profiles", "*", "config.yaml"))):
        prof = os.path.basename(os.path.dirname(pc))
        profiles[prof] = model(pc).get("default")
    return {"default": m.get("default"), "fallback": m.get("fallback"), "profiles": profiles}


def gt_curator():
    return (_yaml(CONFIG).get("curator") or {}).get("enabled")


def _load_jobs():
    """The job dicts from jobs.json, or None when it is missing / unreadable / an unexpected
    shape. None means UNKNOWN — never 'no jobs': treating it as an empty list made --fix
    delete every cron output dir. Parsed as leniently as Hermes's own loader (raw control
    characters, a bare list, an id-keyed map), so a file the scheduler runs fine is read too."""
    try:
        with open(JOBS, encoding="utf-8") as f:
            data = json.loads(f.read(), strict=False)
    except (OSError, ValueError):
        return None
    jobs = data.get("jobs") if isinstance(data, dict) else data
    if isinstance(jobs, dict):
        jobs = [dict(v, id=v.get("id") or k) for k, v in jobs.items() if isinstance(v, dict)]
    if not isinstance(jobs, list):
        return None
    # All-or-nothing: one entry without a clean string id means the file is not what we think it
    # is, and acting on "the rest" would mark live jobs' output dirs as orphans.
    if not all(isinstance(j, dict) and isinstance(j.get("id"), str) and j["id"] and j["id"] == j["id"].strip()
               for j in jobs):
        return None
    return jobs


def gt_crons():
    """[{id,name,expr,script,paused}] or None if jobs.json can't be read (reported once)."""
    if not _JOBS:
        _JOBS.extend([True, _load_jobs()])
    jobs = _JOBS[1]
    if jobs is None:
        _warn_once("jobs", JOBS, "cron", "cron/jobs.json",
                   "cron/jobs.json is missing, unreadable, or has an entry without a clean job id — cron and orphan checks skipped, so this run is NOT a clean bill for them")
        return None
    out = []
    for j in jobs:
        paused = (not j.get("enabled", True)) or bool(j.get("paused_at"))
        sched = j.get("schedule") if isinstance(j.get("schedule"), dict) else {}
        out.append({"id": str(j.get("id")), "name": j.get("name"), "expr": sched.get("expr"),
                    "script": j.get("script"), "paused": paused, "kind": sched.get("kind"),
                    "display": sched.get("display") or j.get("schedule_display"),
                    "deliver": j.get("deliver"), "skills": j.get("skills") or []})
    return out


def _frontmatter_text(path):
    """Raw frontmatter text (BOM-tolerant) or None."""
    try:
        with open(path, encoding="utf-8") as f:
            t = f.read()
    except Exception:
        return None
    t = t.lstrip("\ufeff")
    if not t.startswith("---"):
        return None
    end = t.find("\n---", 3)
    return t[3:end] if end != -1 else None


def _frontmatter(path):
    fm = _frontmatter_text(path)
    if fm is None:
        return {}
    try:
        d = yaml.safe_load(fm)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _fm_version(path):
    """The version exactly as written: YAML would read an unquoted `1.10` as the float 1.1."""
    fm = _frontmatter_text(path)
    m = re.search(r"(?m)^version:[ \t]*['\"]?([^'\"\s#]+)", fm or "")
    return m.group(1) if m else ""


def gt_skills():
    """{ rel_dir: {name, version} } for installed skills (excl. .archive / backups)."""
    out = {}
    for sk in sorted(glob.glob(os.path.join(INSTALL, "**", "SKILL.md"), recursive=True)):
        rel = os.path.relpath(os.path.dirname(sk), INSTALL)
        if {".archive", "backups"} & set(rel.split(os.sep)):
            continue
        version = re.sub(r"^[vV]", "", _fm_version(sk))
        if not re.fullmatch(r"\d+(?:\.\d+)*", version):       # the notes can only hold (vN.N.N)
            version = ""
        out[rel] = {"name": _frontmatter(sk).get("name"), "version": version}
    return out


def gt_vip():
    sk = os.path.join(INSTALL, "email-gmail-triage", "SKILL.md")
    if not os.path.exists(sk):    # moved into a category folder?
        sk = next(iter(sorted(p for p in glob.glob(os.path.join(INSTALL, "**", "email-gmail-triage", "SKILL.md"), recursive=True)
                              if ".archive" not in p)), sk)
    try:
        t = open(sk, encoding="utf-8").read()
    except FileNotFoundError:
        return []
    except Exception as e:
        _warn_once("vip", sk, "vip", "email-gmail-triage/SKILL.md", "could not read the VIP roster (%s) — not verified" % type(e).__name__)
        return []
    # The roster is the line that STARTS with the "VIP senders:" label (prose can mention it too).
    line = next((l for l in t.splitlines() if re.match(r"\s*(?:[-*]\s+)?\**VIP senders\**\s*:", l)), None)
    if line is None:
        if "VIP senders" in t:
            _warn_once("vip", sk, "vip", "email-gmail-triage/SKILL.md", "could not find the `VIP senders:` roster line — VIP roster not verified")
        return []
    vip = re.findall(r"`([^`]+@[^`]+)`\s*\(([^)]+)\)", line)
    if not vip:
        _warn_once("vip", sk, "vip", "email-gmail-triage/SKILL.md", "the `VIP senders:` line has no `email` (Name) entries I can parse — VIP roster not verified")
    return vip


def gt_env_keys():
    """Key NAMES in .env, or None if the file can't be read (unknown, not 'no keys')."""
    keys = set()
    try:
        for l in open(ENVF, encoding="utf-8-sig"):
            m = re.match(r"\s*(?:export\s+)?([A-Z][A-Z0-9_]+)\s*=", l)
            if m:
                keys.add(m.group(1))
    except Exception:
        return None
    return keys


def gt_env_value(key):
    try:
        for l in open(ENVF, encoding="utf-8-sig"):
            m = re.match(r"\s*(?:export\s+)?%s\s*=\s*(.+)" % re.escape(key), l)
            if m:
                return m.group(1).strip().strip('"').strip("'")
    except Exception:
        pass
    return None


# ---------- vault io ----------
def _vault_path(rel):
    """Resolve rel inside the vault; return None if it escapes (defense for data-driven rules)."""
    p = os.path.realpath(os.path.join(VAULT, rel))
    return p if p.startswith(VAULT + os.sep) else None


def read(rel):
    p = _vault_path(rel)
    if not p:
        raise ValueError("path escapes vault: %s" % rel)
    return open(p, encoding="utf-8").read()


def _read_core(rel, what):
    """Read a note a check depends on; if it can't be read, say so (once) instead of passing silently."""
    try:
        return read(rel)
    except Exception as e:
        _warn_once("note", rel, "vault", rel, "could not read `%s` (%s) — %s not verified" % (rel, type(e).__name__, what))
        return None


def _atomic_write(path, text):
    tmp = path + ".tmp-audit-" + TS
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        if os.path.exists(path):
            os.chmod(tmp, os.stat(path).st_mode & 0o7777)   # keep the note's mode (a 600 note stays 600)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise


_NOTES = {}
_TITLES = set()        # every note's title, readable or not (an unreadable note is still a link target)


def all_notes():
    if _NOTES or _TITLES:
        return _NOTES
    out = _NOTES
    for p in sorted(glob.glob(os.path.join(VAULT, "**", "*.md"), recursive=True)):
        if "/.obsidian/" in p or ".bak-" in os.path.basename(p):
            continue
        rel = os.path.relpath(p, VAULT)
        if not os.path.isfile(p):          # a dir named *.md, or a dangling symlink: not a note
            continue
        _TITLES.add(unicodedata.normalize("NFC", os.path.splitext(os.path.basename(rel))[0]).lower())
        try:
            out[rel] = open(p, encoding="utf-8").read()
        except Exception as e:
            _warn_once("note", rel, "vault", rel, "could not read `%s` (%s) — skipped by every vault-wide check" % (rel, type(e).__name__))
    return out


def _backup(path):
    if path not in _BACKED_UP:
        # copy (not copy2): the backup must carry THIS run's mtime — copy2 kept the note's old
        # mtime, so _prune_backups deleted the fresh backup of any note untouched for 30 days.
        shutil.copy(path, path + ".bak-audit-" + TS)
        _BACKED_UP.add(path)


def apply_fix(rel, old, new=None):
    """Backup + atomic write + validation. `old` is either a string to replace exactly once with
    `new`, or a function(current text, or None for a missing note) -> new text / None. Returns (ok, err)."""
    path = _vault_path(rel)
    if not path:
        return False, "path escapes vault"
    text = None
    if os.path.lexists(path) or not callable(old):
        try:
            text = open(path, encoding="utf-8").read()
        except Exception as e:
            return False, "unreadable: %s" % e
    if callable(old):
        new_text = old(text)
        if new_text is None:
            return False, "the text to change is no longer there"
    else:
        n = text.count(old)
        if n != 1:
            return False, "anchor not unique (%d matches)" % n
        new_text = text.replace(old, new, 1)
    if new_text == text:
        return False, "no change"
    try:
        if text is not None:
            _backup(path)
        _atomic_write(path, new_text)
        if open(path, encoding="utf-8").read() != new_text:
            return False, "write-back validation failed"
    except OSError as e:
        return False, "write failed: %s" % type(e).__name__
    return True, None


def _quarantine(dirname):
    """Move an orphaned cron output dir into the dated quarantine (reversible; pruned after KEEP_DAYS)."""
    src = os.path.join(CRON_OUT, dirname)
    if not JOB_ID_RE.fullmatch(dirname) or os.path.islink(src) or not os.path.isdir(src):
        return False, "not a plain job-output directory"
    dst_dir = os.path.join(ORPHAN_TRASH, TS)
    try:
        os.makedirs(dst_dir, exist_ok=True)
        os.rename(src, os.path.join(dst_dir, dirname))   # same filesystem: atomic, nothing copied
    except OSError as e:
        return False, "move failed: %s" % type(e).__name__
    return True, None


_TS_SUFFIX = re.compile(r"\.(bak|tmp)-audit-(\d{8}_\d{6})$")


def _ts_age_days(stamp):
    try:
        return (datetime.datetime.now() - datetime.datetime.strptime(stamp, "%Y%m%d_%H%M%S")).days
    except ValueError:
        return None


def _prune_backups(days=KEEP_DAYS):
    """Delete vault audit backups/temp files, and quarantined cron output dirs, older than
    `days` — judged by the timestamp IN THE NAME (never mtime, never this run's TS). Matches
    only the exact `<name>.bak|tmp-audit-<TS>` suffix, does NOT descend directory symlinks,
    and never deletes a path that resolves outside the vault / quarantine."""
    for root, _dirs, files in os.walk(VAULT, followlinks=False):
        for name in files:
            m = _TS_SUFFIX.search(name)
            if not m or m.group(2) == TS:
                continue
            age = _ts_age_days(m.group(2))
            p = os.path.join(root, name)
            if age is None or age < days or not os.path.realpath(p).startswith(VAULT + os.sep):
                continue
            try:
                os.remove(p)
            except OSError:
                pass
    try:
        stamps = os.listdir(ORPHAN_TRASH) if os.path.isdir(ORPHAN_TRASH) and not os.path.islink(ORPHAN_TRASH) else []
    except OSError as e:
        add("prune", "review", "(audit)", "could not list scripts/.vault_audit_orphans (%s) — old quarantine not pruned" % type(e).__name__)
        stamps = []
    if stamps:
        for stamp in stamps:
            age = _ts_age_days(stamp)
            p = os.path.join(ORPHAN_TRASH, stamp)
            if stamp != TS and age is not None and age >= days and os.path.isdir(p) and not os.path.islink(p):
                shutil.rmtree(p, ignore_errors=True)


# ---------- helpers for the automatic fixes ----------
RETIRED_H = "## Retired jobs"
RETIRED_MARK = " (retired job)"
GONE_MARK = " (no longer installed)"
NOENV_MARK = " (not in .env)"
VIP_H = "## VIP senders (mirrored from email-gmail-triage)"
MANY = 5    # more removals/unlinks than this in one run looks like broken input: reported, not applied
_DAYS = ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"]
_UPPER = {"sg", "cc", "lta", "ai", "llm", "api", "pdf"}
_LINK = re.compile(r"(?<!!)\[\[([^\]]+)\]\]")


def _today():
    return datetime.datetime.now().strftime("%Y-%m-%d")


def _norm(s):
    return re.sub(r"[\W_]+", "", unicodedata.normalize("NFC", str(s)).lower())


def _near(s):
    """Same note name bar case, spaces, hyphens and underscores ("C" is not "C++")."""
    return re.sub(r"[\s_-]+", "", unicodedata.normalize("NFC", str(s)).lower())


def _read_file(path):
    try:
        with open(path, encoding="utf-8") as f:
            return f.read()
    except (OSError, UnicodeError):
        return ""


def _plain(s, limit=240):
    """One clean sentence: no links, backticks or line breaks that another check would read as a claim."""
    s = re.sub(r"\[\[|\]\]|`|~/", "", re.sub(r"\s+", " ", str(s or ""))).strip()
    first = re.split(r"(?<=[.!?])\s", s)[0]
    return first if len(first) <= limit else first[:limit].rsplit(" ", 1)[0] + "…"


def _edit(fn):
    """A fix computed on the note's CURRENT text: fn(lines) -> new lines, or None if the target has gone."""
    def run(text):
        out = None if text is None else fn(text.split("\n"))
        return None if out is None else "\n".join(out)
    return run


def _swap_line(old, new):
    return _edit(lambda ls: [new if l == old else l for l in ls] if old in ls else None)


def _current_count(rel, text):
    """(start, end, match) of the note's first CURRENT job count: not in code, a dated section or past tense."""
    code = _mask(text)                                             # same offsets, code blanked
    skip, pos = _record_lines(rel, text.splitlines()), 0
    for n, line in enumerate(text.splitlines(True)):
        for m in re.finditer(r"\*\*(\d+) active \+ (\d+) paused\*\*", line):
            a, b = pos + m.start(), pos + m.end()
            if n not in skip and code[a:b] == m.group(0) and not _PAST.search(line):
                return a, b, m
        pos += len(line)
    return None


def _swap_count(rel, token, new):
    """Replace that current count and no other copy of the same words."""
    def fn(text):
        hit = _current_count(rel, text) if text else None
        return text[:hit[0]] + new + text[hit[1]:] if hit and hit[2].group(0) == token else None
    return fn


def _append_to_section(heading, line, before="## Related"):
    """Add `line` at the end of the section starting with `heading`, creating the section if needed."""
    def fn(ls):
        if line in ls:
            return None
        i = next((n for n, l in enumerate(ls) if l.startswith(heading)), None)
        if i is None:
            j = next((n for n, l in enumerate(ls) if l.startswith(before)), len(ls))
            add_lines = ["", heading, line]
        else:
            j = next((n for n in range(i + 1, len(ls)) if ls[n].startswith("## ")), len(ls))
            add_lines = [line]
        while j and not ls[j - 1].strip() and j - 1 != i:
            j -= 1
        return ls[:j] + add_lines + ls[j:]
    return _edit(fn)


def _title_of(bullet):
    m = re.search(r"\[\[([^\]\|#]+)", bullet)
    return m.group(1).strip() if m else ""


def _block_end(ls, n):
    """One past the bullet at `n` and the indented lines that belong to it."""
    k = n + 1
    while k < len(ls) and ls[k][:1] in (" ", "\t") and ls[k].strip():
        k += 1
    return k


def _insert_bullet(ls, heading, block):
    """`ls` with a `- [[X]]` bullet (and its sub-lines) placed alphabetically under `heading`."""
    i = next((n for n, l in enumerate(ls) if l.startswith(heading)), None)
    if i is None:
        return None
    j = next((n for n in range(i + 1, len(ls)) if ls[n].startswith("## ")), len(ls))
    bullets = [n for n in range(i + 1, j) if ls[n].startswith("- [[")]
    at = next((n for n in bullets if _title_of(ls[n]).lower() > _title_of(block[0]).lower()),
              _block_end(ls, bullets[-1]) if bullets else i + 1)
    return ls[:at] + block + ls[at:]


def _mask(text, inline=True):
    """`text` with code blanked, offsets unchanged: fences (indented or unclosed too), 4-space
    blocks and, with inline=True, `spans`. Nothing inside code is ever checked or edited."""
    blank = lambda m: re.sub(r"[^\n]", " ", m.group(0))
    body = re.sub(r"(?ms)^[ \t]*(`{3,})[^`\n]*$.*?(?:^[ \t]*\1`*[ \t]*$|\Z)", blank, text)
    body = re.sub(r"(?ms)^[ \t]*(~{3,})[^\n]*$.*?(?:^[ \t]*\1~*[ \t]*$|\Z)", blank, body)
    out, col, gap, block = [], 0, True, False          # col: content column of the open list item
    for line in body.split("\n"):
        if not line.strip():
            gap = True
            out.append(line)
            continue
        depth = len(line[:len(line) - len(line.lstrip())].expandtabs(4))
        item = re.match(r"\s*(?:[-*+]|\d+[.)])\s+", line)
        if item and (col or depth < 4):
            col, block = len(item.group(0).expandtabs(4)), False
        elif depth >= col + 4 and (gap or block):
            block, line = True, " " * len(line)
        else:
            block = False
            if not depth:
                col = 0
        gap = bool(re.match(r"\s{0,3}#{1,6}\s", line))           # code may follow a heading directly
        out.append(line)
    body = "\n".join(out)
    return re.sub(r"(`+)[^\n]*?\1", blank, body) if inline else body


def _unlistable(root):
    """True if part of the tree can't be listed: what looks missing there may only be unreadable."""
    bad = []
    for _ in os.walk(root, onerror=bad.append):
        pass
    return bool(bad)


# What records the past is never brought up to date. Three strengths:
#   record — a dated entry or history section: not edited, not reported
#   _PAST  — the sentence says so itself ("was 07:00"): not edited, not reported
#   hedged — might not state a current fact ("until …", "proposed", UTC): never edited, but reported
_DATE_LED = re.compile(r"^\s*(?:[-*|]\s*)?\**\d{2,4}-\d{2}")
_PAST_WORDS = r"was|were|originally|previously|formerly|used to"
_ARROW = r"(?:\d:\d\d|[\d*]`)\**\s*(?:→|->|=>|⇒)\s*\**(?:\d{1,2}:\d\d|`[\d*])"      # "06:00 → 07:25"
_PAST = re.compile(r"(?i)\b(?:%s)\b|%s" % (_PAST_WORDS, _ARROW))
_HEDGE_WORDS = re.compile(r"(?i)\b(?:%s|until|old|proposed?|planned|plan to|do not|don't|not applied|not yet|no longer|stopped|moved|changed"
                          r"|switched|rescheduled|rollback|incident|replaced|retired|disabled|earlier|previous|ran|failed|succeeded|skipped|missed"
                          r"|last (?:good |successful )?(?:run|ran|fired|success|failure))\b" % _PAST_WORDS)
_SHIFTED = re.compile(r"(?i:\b(?:UTC|GMT|PST|PDT|EST|EDT|JST|HKT|IST)\b)|%s" % _ARROW)   # another zone, or a change record
_HEDGED = re.compile("%s|%s" % (_HEDGE_WORDS.pattern.replace("(?i)", "(?i:", 1) + ")", _SHIFTED.pattern))
_SKILL_PAST = re.compile(r"(?i)\b(?:%s|released|moved off)\b" % _PAST_WORDS)
_MONTHS = r"(?:Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|June?|July?|Aug(?:ust)?|Sep(?:t(?:ember)?)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)"
_DATE = r"(?:\d{4}-\d{2}(?:-\d{2})?|\d{1,2}(?:st|nd|rd|th)? %s\b|\b%s \d{1,4}\b)" % (_MONTHS, _MONTHS)
# a section (never the note's "# Title") that records the past: dated, or named for it
_RECORD_HEAD = re.compile(r"(?i)^#{2,6}(?:.*%s|[^\w\n]*(?:history|change ?log|archived?|retired|previous|old)\b"
                          r"|.*\b(?:history|change ?log|archive)\s*(?:\([^()]*\))?\s*$)" % _DATE)
# a parent bullet that makes what is nested under it a record
_RECORD_ITEM = re.compile(r"(?i)%s|^\s*(?:[-*+]|\d+[.)])\s+\**(?:before|old|original|previous|history|changes?)\b" % _DATE)
# a label before a tag saying it records what was, or what to put back ("Before:", "To revert:")
_LEAD_LABEL = re.compile(r"(?i)^\s*(?:(?:[-*+]|\d+[.)])\s+)?\**(?:before|original(?:ly)?|initial(?:ly)?|(?:to )?revert|added|removed)\b[^:`]{0,20}:")


def _sentence(line, pos):
    """The sentence of `line` that holds position `pos`."""
    start = 0
    for m in re.finditer(r"(?<=[.!?;])\s+", line):
        if m.start() >= pos:
            return line[start:m.start()]
        start = m.end()
    return line[start:]


def _past(line, pos):
    """The words leading up to `pos` say it is history ("originally ran …")."""
    return bool(_PAST.search(re.split(r"(?<=[.!?;])\s+", line[:pos])[-1]))


def _hedged(line, pos, end):
    """The claim at line[pos:end] may not be a current fact. Words count when they lead up to it or follow
    it directly: "…(`0 9 * * *`, both cards) - never run manually" still states the schedule, and a
    "(was 06:00)" aside doesn't count."""
    sentence = _sentence(line, pos)
    lead = re.split(r"(?<=[.!?;])\s+", line[:pos])[-1]
    tail = re.split(r"[,;]|\s[-–—]\s|(?<=[.!?])\s", re.sub(r"^\s*[-–—,;:.]+\s*", "", line[end:]))[0]
    near = re.sub(r"\([^()]*\b(?:%s|moved from)\b[^()]*\)" % _PAST_WORDS, "", lead + "\0" + tail)
    return bool(_SHIFTED.search(sentence) or re.search("(?i)" + _DATE, sentence) or _HEDGE_WORDS.search(near))


def _past_skill(line, pos, end):
    """Is the skill reference at `pos` a record? Judged by the sentence leading up to it: "when a skill
    was last used. Skill: `path` (v1.1.0)" is a current claim."""
    lead = re.split(r"(?<=[.!?;])\s+", line[:pos])[-1].replace("Retired skill", "")
    return bool(_DATE_LED.match(line) or _SKILL_PAST.search(lead) or re.match(r"`?\s*(?:was|were)\b", line[end:]))


def _record_lines(rel, lines):
    """Numbers of the lines in a dated note or a history/dated section, and dated lines."""
    if re.search(r"(?i)\d{4}-\d{2}-\d{2}[^/]*$|(?:^|/)(?:journal|daily(?: notes?)?)/|(?:change ?log|history)[^/]*\.md$", rel):
        return set(range(len(lines)))
    out, stack, parents = set(), [], []
    heads = _mask("\n".join(lines), inline=False).split("\n")          # "# tail the log" in code is no heading
    for n, line in enumerate(lines):
        h = re.match(r"(#{1,6})\s", heads[n])
        if h:
            stack = [s for s in stack if s[0] < len(h.group(1))] + [(len(h.group(1)), bool(_RECORD_HEAD.match(line)))]
        depth = len(line[:len(line) - len(line.lstrip())].expandtabs(4))
        if line.strip():
            parents = [p for p in parents if p[0] < depth]
        if _DATE_LED.match(line) or any(r for _, r in stack) or any(r for _, r in parents):
            out.add(n)
        if re.match(r"\s*(?:[-*+]|\d+[.)])\s", line):
            parents.append((depth, bool(_RECORD_ITEM.search(line))))
    return out


# The only words allowed between a job id and a time/expr for it to count as that job's schedule.
_SCHED_WORDS = (r"(?:\b(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun)(?:day|sday|nesday|rsday|urday)?s?\b"
                r"|\b(?:daily|weekly|monthly|every|other|day|weekdays?|SGT|at|cron|job|runs|fires|scheduled|schedule"
                r"|expr|expression|is|posts|sends|starts|daytime|overnight)\b"
                r"|`(?:no_agent|[\w.-]+\.(?:py|sh))`|\d{1,2}(?:st|nd|rd|th)\b|\d{1,2}:\d{2}|[\s,/&*+()–—\-:])*?")
_CLOCK = r"(?<![\d:])(\d{1,2}:\d{2})(?![\d:]|\s*[ap]\.?m\b)"
_CELL_WORDS = re.compile(
    r"(?i)(?:\b(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun)(?:day|sday|nesday|rsday|urday)?s?\b"
    r"|\b(?:daily|weekly|monthly|hourly|every|other|days?|weekdays?|hours?|mins?|minutes?|morning|afternoon|evening|night|noon|midnight"
    r"|SGT|cron|at|on|the|and|or|then|retry|runs?|fires?|cadence)\b|\b24/7\b|\d{1,2}(?:st|nd|rd|th)\b"
    r"|\d{1,2}(?:[:.]\d{2})?\s*[ap]\.?m\b|\d{1,2}:\d{2}|:\d{2}\b|\d{1,2}\.\d{2}\b|\d{1,2}\s*[-–]\s*\d{1,2}\b|\d{1,2}h\b|[\s,/&*+()–—\-:.])*")


def _quiet_spans(line, keep):
    """`line` with every backtick span except those in `keep` blanked (offsets unchanged)."""
    fine = re.compile(r"`(?:no_agent|[\w.-]+\.(?:py|sh))`")
    return re.sub(r"`[^`]*`", lambda m: m.group(0) if m.group(0) in keep or fine.fullmatch(m.group(0))
                  else " " * len(m.group(0)), line)


def _claimed_times(line, jid):
    """(start, end) of every time this line states as job `jid`'s schedule: "`id` … 07:25" through
    schedule words, or "Sun 09:00 (cron `id`)". "Posted by 09:00, `id` is stuck" is neither."""
    ref = "`%s`" % jid
    body = _quiet_spans(line, (ref,))
    pats = (re.escape(ref) + _SCHED_WORDS + _CLOCK,
            _CLOCK + r"(?:\s*SGT)?\**\s*[,(]\s*(?:cron|job)\s+" + re.escape(ref))
    return sorted({m.span(1) for pat in pats for m in re.finditer(pat, body)})


_TAG_END = r"(?=\s*(?:$|[.;,+]|[-–—]\s|->|→))"      # a tag closes its phrase


def _reference_tags(line, jid):
    """(start, end) of the compact references on `line` that state job `jid`'s schedule:
        `id` - `expr` (Tue 07:25)          `id` (daytime `expr`, Fri 20:00)
        `id`, `no_agent`, **27th 09:30 SGT** (`expr`)
        (Sun 09:00, cron `id`)             21:00 (cron `id`)
    Only these are ever edited. A sentence that merely puts a time or an expr near the id
    ("we stopped running `id` at 06:00") is none of them."""
    ref = re.escape("`%s`" % jid)
    expr = r"`(?:@\w+|[-0-9A-Za-z*,/]+(?: [-0-9A-Za-z*,/]+){4})`"
    shapes = (ref + r"\s*[-–—]\s*" + expr + r"(?:\s*\([^()`]*\))?",
              ref + r"\s*\(\s*(?:(?:daytime|overnight|morning|evening|night)\s+)?" + expr + r"(?:,[^()]*)?\)",
              ref + r"(?:,\s*`no_agent`)?,\s*\*\*[^*`]{0,30}\*\*\s*\(" + expr + r"\)",
              r"\((?:[^()`]*,\s*)?(?:cron|job)\s+" + ref + r"(?:,(?:\s*`[^`]*`\s*|[^()`,]*))*\)",
              r"(?<![\d:])\d{1,2}:\d{2}(?:\s*SGT)?\s*\((?:cron|job)\s+" + ref + r"\)")
    return sorted({m.span() for s in shapes for m in re.finditer(s + _TAG_END, line)})


_DAY = r"(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun)(?:day|sday|nesday|rsday|urday)?s?"
_ORD = r"\d{1,2}(?:st|nd|rd|th)"
# one plain statement of a schedule: "Tue/Wed/Thu 07:25", "Mon-Wed 22:00", "27th 09:30", "daily 07:30", "18:00"
_PHRASE = re.compile(r"(?i)(?:\b(daily|weekdays|%s(?:\s*[-–/,&]\s*%s)*|%s(?:\s*[-–]\s*%s)?)\s+)?(?<![\d:])(\d{1,2}:\d{2})(?![\d:]|\s*[ap]\.?m\b)"
                     % (_DAY, _DAY, _ORD, _ORD))
# anything else that speaks of when: if a tag has some, its words are not ours to edit
_OTHER_WHEN = re.compile(r"(?i)\d|\b%s\b|\b(?:daily|weekly|monthly|hourly|yearly|every|each|other|alternate|weekdays?|weekends?"
                         r"|noon|midnight|[ap]\.?m|starts?|ends?|was|until|since|before|after)\b" % _DAY)


def _expr_days(expr):
    f = (_cron_norm(str(expr or "")) or "").split()
    if len(f) != 5:
        return None
    one = lambda x, dow: "*" if x == "*" else (_field_set(x, dow) or x)
    return one(f[2], False), f[3], one(f[4], True)


def _spec_days(spec):
    s = spec.lower()
    if s == "daily":
        return "*", "*", "*"
    if s == "weekdays":
        return "*", "*", frozenset(range(1, 6))
    nums = [int(x) for x in re.findall(r"(\d{1,2})(?:st|nd|rd|th)", s)]
    if nums:
        return frozenset(range(nums[0], nums[-1] + 1) if len(nums) == 2 and re.search(r"[-–]", s) else nums), "*", "*"
    days, ranging = [], False
    for m in re.finditer(r"(sun|mon|tue|wed|thu|fri|sat)[a-z]*|([-–])", s):
        if m.group(2):
            ranging = True
            continue
        d = [x.lower() for x in _DAYS].index(m.group(1))
        k = days[-1] if ranging and days else d
        while k != d:
            k = (k + 1) % 7
            days.append(k)
        if not (ranging and days and days[-1] == d):
            days.append(d)
        ranging = False
    return "*", "*", frozenset(days)


def _update_tag(tag, expr, old):
    """`tag` brought from one of the `old` exprs to `expr`, else None (left for review). Its words are
    edited only when they are exactly one plain form of the old schedule."""
    exprs = [t for t in re.findall(r"`([^`]+)`", tag) if _cron_norm(t)]
    words = re.sub(r"`[^`]*`", lambda m: " " * len(m.group(0)), tag)           # same offsets as `tag`
    words = re.sub(r"(?i)(?<=[,;(])\s*(?:%s|moved from)\b[^,;()]*" % _PAST_WORDS, lambda m: " " * len(m.group(0)), words)
    hits = list(_PHRASE.finditer(words))
    if len(exprs) > 1 or len(hits) > 1 or _OTHER_WHEN.search(_PHRASE.sub(" ", words)):
        return None
    if exprs and not any(_cron_equal(exprs[0], o) for o in old):
        return None
    out = tag
    if hits:
        m, want = hits[0], _expr_hm(expr)
        spec, hm = m.group(1), _hm_tokens(m.group(2))
        was = [o for o in (exprs or old)
               if hm and _expr_hm(o) == hm[0] and (not spec or _spec_days(spec) == _expr_days(o))]
        if not (was and want):
            return None
        if _expr_days(was[-1]) == _expr_days(expr):
            out = tag[:m.start(2)] + "%02d:%02d" % want + tag[m.end(2):]
        elif spec and _gloss(expr):
            out = tag[:m.start(1)] + _gloss(expr) + tag[m.end(2):]
        elif exprs and not spec:                                  # "(18:00)" beside the expr names no days
            out = tag[:m.start(2)] + "%02d:%02d" % want + tag[m.end(2):]
        else:                                                     # "21:00 (cron `id`)": the sentence may name the days
            return None
    elif not exprs:
        return None
    return out.replace("`%s`" % exprs[0], "`%s`" % expr, 1) if exprs else out


def _seen_schedules():
    """{job id: every cron expr an earlier audit run saw on it} — what a stale note may still quote."""
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            d = json.load(f).get("schedules")
        return {k: [str(e) for e in v] for k, v in d.items() if isinstance(v, list)} if isinstance(d, dict) else {}
    except Exception:
        return {}


def _retired_span(ls):
    i = next((n for n, l in enumerate(ls) if l.strip() == RETIRED_H), None)
    if i is None:
        return range(0)
    return range(i, next((n for n in range(i + 1, len(ls)) if ls[n].startswith("## ")), len(ls)))


def _retired_rows(ls):
    inside = {ls[n] for n in _retired_span(ls)}
    return [r for r in _job_rows(ls) if r[0] in inside]


def _ordinal(n):
    return "%d%s" % (n, "th" if 10 <= n % 100 <= 20 else {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th"))


def _gloss(expr):
    """Plain words for a cron expr ("Tue/Wed/Thu 07:25"), or "" when there is no short honest way to say it."""
    f = (_cron_norm(str(expr or "")) or "").split()
    if len(f) != 5 or f[3] != "*":
        return ""
    mi, hr, dom, _, dow = f
    if hr == "*" and dom == "*" and dow == "*":
        if mi == "0":
            return "every hour"
        if re.fullmatch(r"\*/\d{1,2}", mi):
            return "every %d min" % int(mi[2:])
        return "every hour at minute %d" % int(mi) if re.fullmatch(r"\d{1,2}", mi) else ""
    if not (re.fullmatch(r"\d{1,2}", mi) and int(mi) < 60):
        return ""
    if dom == "*" and dow == "*":
        m = re.fullmatch(r"\*/(\d{1,2})", hr)
        if m:
            return "every %dh" % int(m.group(1))
        m = re.fullmatch(r"(\d{1,2})-(\d{1,2})", hr)
        if m and int(m.group(1)) < int(m.group(2)) < 24:
            return "hourly %02d:%02d–%02d:%02d" % (int(m.group(1)), int(mi), int(m.group(2)), int(mi))
    if not re.fullmatch(r"\d{1,2}(,\d{1,2})*", hr):
        return ""
    hours = [int(h) for h in hr.split(",")]
    if max(hours) > 23:
        return ""
    times = ", ".join("%02d:%02d" % (h, int(mi)) for h in hours)
    if dom == "*" and dow == "*":
        return "daily " + times
    if dom == "*":
        s = _field_set(dow, True)
        if not s or max(s) > 6:
            return ""
        order = sorted((d - 1) % 7 for d in s)                  # Mon=0 .. Sun=6
        names = [_DAYS[(d + 1) % 7] for d in order]
        run = len(order) > 3 and order[-1] - order[0] == len(order) - 1
        return "%s %s" % ("%s-%s" % (names[0], names[-1]) if run else "/".join(names), times)
    if dow == "*":
        s = _field_set(dom)
        if not s or min(s) < 1 or max(s) > 31:
            return ""
        d = sorted(s)
        if len(d) > 2 and d[-1] - d[0] == len(d) - 1:
            return "%s–%s %s" % (_ordinal(d[0]), _ordinal(d[-1]), times)
        return "%s %s" % (", ".join(map(_ordinal, d)), times)
    return ""


_REMARK = re.compile(r"(?i)\b(?:was|previously|formerly|originally|moved|since|until|till|by|before|after|window|starts?|ends?"
                     r"|finish(?:es)?|done|lands|arrives|deadline|cut-?off|timeout|feeds?|ready)\b|\b(?:UTC|GMT|PST|PDT|EST|EDT|JST|HKT|IST)\b")


def _split_remark(cell):
    """(schedule part, hand-written remark after ";" or " — "). The remark is kept exactly as it is.
    A separator only starts a remark when the schedule is already stated before it and what follows
    is not more schedule ("`30 7 * * *` — daily 07:30" is all schedule)."""
    for m in re.finditer(r"\s*;|\s+—\s", cell):
        head, tail = cell[:m.start()], cell[m.end():]
        stated = _hm_tokens(head) or any(_cron_norm(t) for t in re.findall(r"`([^`]+)`", head))
        more = any(_cron_norm(t) for t in re.findall(r"`([^`]+)`", tail)) or (
            tail.strip() and _CELL_WORDS.fullmatch(tail))
        if stated and not more:
            return head, cell[m.start():]
    return cell, ""


def _schedule_cell(job, old=""):
    """A whole Routines schedule cell written from jobs.json, keeping hand remarks."""
    expr = str(job.get("expr") or "")
    if expr:
        g = _gloss(expr)
        core = "%s (`%s`)" % (g, expr) if g else "`%s`" % expr
    else:
        core = _plain(job.get("display") or job.get("kind") or "on demand", 60).replace("|", "/")
    main, remark = _split_remark(old)
    kept = [p for p in re.findall(r"\([^()`]*\)", main)
            if _REMARK.search(p) or not (_hm_tokens(p) or _CELL_WORDS.fullmatch(p[1:-1]))]
    extra = []                      # hand wording between commas survives a rewrite, or there is no rewrite
    first, *after = re.split(r"[,;]", re.sub(r"`[^`]*`|\([^()]*\)", "", main))
    if not _CELL_WORDS.fullmatch(re.sub(r"\bwas\b", "", first)):
        return None
    for c in after:
        c = c.strip()
        if not c or (_CELL_WORDS.fullmatch(c) and not _REMARK.search(c)):
            continue
        if not (_REMARK.search(c) or not re.search(r"\d", c)):
            return None
        extra.append(c)
    return " %s%s%s " % (" ".join([core] + kept), "".join(", " + c for c in extra), remark.rstrip())


def _skill_label(job):
    """The note link (or skill name) for a new Routines row."""
    script = os.path.basename(str(job.get("script") or ""))
    inv = gt_skills()
    dirs = [d for d in inv if script and os.path.exists(os.path.join(INSTALL, d, "scripts", script))]
    if script and not dirs:
        mention = re.compile(r"(?<![\w.-])%s(?![\w-])" % re.escape(script))
        hits = [d for d in inv if mention.search(_read_file(os.path.join(INSTALL, d, "SKILL.md")))]
        dirs = hits if len(hits) == 1 else []
    notes = {r: t for r, t in all_notes().items()
             if os.path.dirname(r) == os.path.join("Hermes Agent", "Skills") and os.path.basename(r) != "Skills MOC.md"}
    title = lambda r: "[[%s]]" % os.path.basename(r)[:-3]
    if not dirs:
        hits = [r for r, t in notes.items() if script and script in t]
        if len(hits) == 1:
            return title(hits[0])
        dirs = [d for d in inv if os.path.basename(d) in (job.get("skills") or [])]
    for d in dirs:
        ref = re.compile(r"~/\.hermes/skills/%s(?![\w-])" % re.escape(d))
        for r, t in notes.items():
            if ref.search(t):
                return title(r)
    return os.path.basename(dirs[0]) if dirs else "—"


def _job_row(job, col, width, routines):
    """A complete Routines row for `job`, in the table's own column order."""
    deliver, label = str(job.get("deliver") or ""), _skill_label(job)
    if deliver.startswith("discord:"):
        ch = deliver.split(":")[1]
        short = "→ Discord %s" % ch[-3:]          # the table's shorthand for the home channel
        label += " " + (short if ch == gt_env_value("DISCORD_HOME_CHANNEL") and short in routines else "→ Discord %s" % ch)
    elif deliver and deliver != "local":
        label += " → " + _plain(deliver, 60)
    name = _plain(job.get("name") or job["id"], 80).replace("|", "\\|")
    values = {"id": "`%s`" % job["id"], "name": name + (" **[PAUSED]**" if job["paused"] else ""),
              "schedule": _schedule_cell(job).strip(),
              "script": os.path.basename(str(job.get("script") or "")).replace("|", "\\|"),
              "label": label.replace("|", "\\|")}
    cells = [""] * width
    for key, i in col.items():
        cells[i] = " %s " % values[key]
    return "|".join(cells)


def _row_id(line):
    m = re.match(r"\|\s*`([0-9a-f]{6,})`\s*\|", line)
    return m.group(1) if m else None


def _live_rows(lines, byid):
    """Rows of the tables that list at least one current job. A table listing none is a record (a
    hand-kept "retired" table), as is anything under "Retired jobs". If no table lists a current job,
    all rows."""
    table, table_of = None, {}
    skip = {lines[n] for n in set(_retired_span(lines)) | _record_lines("Routines.md", lines)}
    rows = [r for r in _job_rows(lines) if r[0] not in skip]
    for i, l in enumerate(lines):
        if "|" in l and _DELIM.fullmatch(l):
            table = i
        elif _row_id(l):
            table_of.setdefault(l, table)
    live = {table_of.get(r[0]) for r in rows if _row_id(r[0]) in byid}
    return [r for r in rows if not live or table_of.get(r[0]) in live]


def _add_row(row, jid, byid):
    def fn(ls):
        rows = _live_rows(ls, byid)
        if not rows or any(_row_id(r[0]) == jid for r in rows):
            return None
        kept = next((r[0] for r in _retired_rows(ls) if _row_id(r[0]) == jid and r[1:] == rows[-1][1:]), None)
        if kept:                                  # the job is back: so is its row, as it was written
            ls = list(ls)
            ls.remove(kept)
        at = max(n for n, l in enumerate(ls) if l == rows[-1][0])
        return ls[:at + 1] + [kept or row] + ls[at + 1:]
    return _edit(fn)


def _retire_row(line):
    """Move the whole row, untouched, into a table under "Retired jobs"."""
    def fn(ls):
        if line not in ls:
            return None
        k = ls.index(line)
        d = next((n for n in range(k, 0, -1) if "|" in ls[n] and _DELIM.fullmatch(ls[n])), None)
        if d is None:
            return None
        head, ls = [ls[d - 1], ls[d]], ls[:k] + ls[k + 1:]
        span = _retired_span(ls)
        if span:
            j, add_lines = span.stop, [line]
            while j > span.start + 1 and not ls[j - 1].strip():
                j -= 1
            last = next((n for n in range(j - 1, span.start, -1) if "|" in ls[n] and _DELIM.fullmatch(ls[n])), None)
            joins = ls[j - 1].lstrip().startswith("|") and last is not None and _cells(ls[last - 1].strip()) == _cells(head[0].strip())
            if not joins:                                # never into a table of another shape
                add_lines = [""] + head + add_lines
        else:
            j = next((n for n, l in enumerate(ls) if l.startswith("## Related")), len(ls))
            while j and not ls[j - 1].strip():
                j -= 1
            add_lines = ["", RETIRED_H] + head + [line]
        return ls[:j] + add_lines + ls[j:]
    return _edit(fn)


def _was_job(jid):
    """Something on disk says this id was a cron job (so it isn't, say, a commit hash)."""
    return (jid in _seen_schedules() or os.path.isdir(os.path.join(CRON_OUT, jid)) or bool(glob.glob(os.path.join(glob.escape(ORPHAN_TRASH), "*", jid)))
            or any(_row_id(r[0]) == jid for r in _retired_rows(_read_file(os.path.join(HA, "Routines.md")).split("\n"))))


def _prose_links(text):
    """(start, end, inner text, target) for every [[link]] that isn't inside code."""
    for m in _LINK.finditer(_mask(text)):                                 # same offsets as `text`
        if m.group(1)[:1].isspace():
            continue                                                      # shell: [[ -n "$x" ]]
        tgt = re.split(r"\\?\|", m.group(1))[0].split("#")[0].strip().rstrip("\\").strip()
        yield m.start(), m.end(), text[m.start(1):m.end(1)], tgt


def _relink(target, new):
    """Point every [[target]] at note `new`, or (new=None) turn it into plain text. Any #heading stays."""
    def run(text):
        if text is None:
            return None
        out = text
        for s, e, raw, tgt in reversed(list(_prose_links(text))):
            if tgt != target:
                continue
            m = re.search(r"\\?\|", raw)
            full = (raw[:m.start()] if m else raw).strip()
            suffix = full[full.index("#"):] if "#" in full else ""
            alias = raw[m.end():] if m else full.split("/")[-1]
            if new and not m:
                alias = tgt.split("/")[-1]
            in_table = text[text.rfind("\n", 0, s) + 1:s].lstrip().startswith("|")
            sep = m.group(0) if m else ("\\|" if in_table else "|")
            out = out[:s] + ("[[%s%s%s%s]]" % (new, suffix, sep, alias) if new else alias) + out[e:]
        return out if out != text else None
    return run


# ---------- checks ----------
def check_models():
    rel = "Hermes Agent/Operations.md"
    if os.path.exists(CONFIG) and not _yaml(CONFIG):
        add("config", "review", "config.yaml", "config.yaml is present but unreadable/empty — model & curator checks are skipped, so this run is NOT a clean bill for them")
    gm = gt_models()
    if not (gm["default"] or gm["fallback"] or gm["profiles"].get("pro")):
        return
    text = _read_core(rel, "model names")
    if text is None:
        return
    # Anchor each pattern to the START of a definition line (^[\t *-]* before the
    # backticked label) so a mid-sentence mention of `default`/`fallback`/`pro`
    # elsewhere in the note can't be picked as the edit target. The line-prefix is
    # captured in group 1 so the replacement (group1+truth+group3) preserves it.
    specs = [("default", gm["default"], "default", r"\*\*`([^`]+)`\*\*", "**`%s`**"),
             ("fallback", gm["fallback"], "fallback", r"\*\*`([^`]+)`\*\*", "**`%s`**"),
             ("pro profile", gm["profiles"].get("pro"), "pro", r": `([^`]+)`", ": `%s`")]
    for label, truth, key, pat, shape in specs:
        if not truth:
            continue
        # anchored to the START of a definition line, so a mid-sentence mention is never edited
        m = re.search(r"(?m)^[\t *-]*`%s`[^\n]*$" % key, text)
        found = re.findall(pat, m.group(0)) if m else []
        if key == "pro" and m:            # "`pro` (alias: `p`): `model` (fallback: `x`)": the one after the label
            own = re.match(r"[\t *-]*`pro`(?:[^:`()]|\([^)]*\))*:\s*\**`([^`\s]+)`", m.group(0))
            found = [own.group(1)] if own else []
        if not found:
            add("models", "review", rel, "could not find the `%s` model line in the expected format — not verified (actual '%s')" % (key, truth))
        elif truth not in found:
            if len(found) > 1 and key != "pro":
                add("models", "review", rel, "the `%s` line names several models and none is '%s'" % (key, truth))
                continue
            line, old = m.group(0), found[-1]
            if key == "pro" and "`%s`" % truth in line:     # "`a` → `b`", "`provider` · `model`": not ours to guess
                add("models", "review", rel, "the `pro` line names '%s' but also '%s' — not changed" % (old, truth))
                continue
            if key == "pro":
                head, tail = line[:own.start(1) - 1], line[own.end(1) + 1:]
                shape = "`%s`"
            else:
                head, _, tail = line.rpartition(shape % old)
            add("models", "auto", rel, "%s: note says '%s', actual '%s'" % (label, old, truth), (rel, _swap_line(line, head + shape % truth + tail)))


def check_curator():
    truth = gt_curator()
    if truth is None:
        return
    if not isinstance(truth, bool):   # a quoted "false" is truthy — never rewrite the notes from it
        add("curator", "review", "config.yaml", "curator.enabled is %r, not a boolean — curator notes not verified" % (truth,))
        return
    want = "true" if truth else "false"
    for rel in ["Hermes Agent/Operations.md", "Hermes Agent/Decisions.md"]:
        text = _read_core(rel, "curator state")
        if text is None:
            continue
        m = re.search(r"(`curator\.enabled:\s*)(true|false)(`)", text)
        if not m:
            add("curator", "review", rel, "no `curator.enabled: <bool>` token found — curator state not verified (actual %s)" % want)
        elif m.group(2) != want:
            # Report, never rewrite: both notes pair the flag with the decision behind it
            # ("disabled deliberately — do not re-enable"), and a flipped config is exactly the
            # event they exist to flag — rewriting the token would leave the prose contradicting it.
            add("curator", "review", rel, "curator.enabled is %s in config.yaml but this note says %s — changed on purpose?" % (want, m.group(2)))


def _every_hour(expr):
    f = (expr or "").split()
    return len(f) == 5 and f[0] == "0" and f[1] == "*"


def _expr_hm(expr):
    """(hour, minute) when the expr fires at ONE fixed time of day, else None."""
    f = str(expr or "").split()
    if len(f) == 5 and re.fullmatch(r"\d{1,2}", f[0]) and re.fullmatch(r"\d{1,2}", f[1]):
        return int(f[1]), int(f[0])
    return None


_HM_RE = re.compile(r"(?<![\d:])(\d{1,2}):(\d{2})(?![\d:])")


def _hm_tokens(text):
    """Valid times in text as (hour, minute) — 24h HH:MM, and h:MM am/pm converted to 24h."""
    out = []
    for m in re.finditer(r"(?<![\d:])(\d{1,2}):(\d{2})(?![\d:])(\s*([ap])\.?m\b)?", text, re.I):
        h, mi = int(m.group(1)), int(m.group(2))
        if m.group(4):
            if not 1 <= h <= 12:
                continue
            h = h % 12 + (12 if m.group(4).lower() == "p" else 0)
        if h < 24 and mi < 60:
            out.append((h, mi))
    return out


def _fix_hm(cell, want, old):
    """Rewrite the ONE 24h HH:MM outside backtick spans that reads `old` to `want`, by its exact span.
    Returns the new cell, or None when there isn't exactly one such time (never guess)."""
    parts = re.split(r"(`[^`]*`)", cell)
    hits = [(i, m) for i, part in enumerate(parts) if not part.startswith("`")
            for m in _HM_RE.finditer(part) if (int(m.group(1)), int(m.group(2))) == old
            and not re.match(r"\s*[ap]\.?m\b", part[m.end():], re.I)]
    if len(hits) != 1:
        return None
    i, m = hits[0]
    parts[i] = parts[i][:m.start()] + "%02d:%02d" % want + parts[i][m.end():]
    return "".join(parts)


def _cron_tokens(text):
    return [t.strip() for t in re.findall(r"`([^`]+)`", text)
            if len(t.split()) == 5 and re.fullmatch(r"[0-9*,/ -]+", t)]


_CRON_NAMES = {n: i for i, n in enumerate(["SUN", "MON", "TUE", "WED", "THU", "FRI", "SAT"])}
_CRON_NAMES.update({n: i + 1 for i, n in enumerate(["JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"])})
_CRON_MACROS = {"@yearly": "0 0 1 1 *", "@annually": "0 0 1 1 *", "@monthly": "0 0 1 * *", "@weekly": "0 0 * * 0",
                "@daily": "0 0 * * *", "@midnight": "0 0 * * *", "@hourly": "0 * * * *"}


def _cron_norm(t):
    """A backticked token as a numeric 5-field expr if it IS a cron expr (digits, or day/month
    names, or an @macro), else None — so `after 999de4b21eec` or a 5-word phrase never qualifies."""
    t = t.strip()
    if t.lower() in _CRON_MACROS:
        return _CRON_MACROS[t.lower()]
    f = t.split()
    if len(f) != 5:
        return None
    for k, field in enumerate(f):
        if k >= 3:
            field = re.sub(r"[A-Za-z]{3}", lambda m: str(_CRON_NAMES.get(m.group(0).upper(), "x")), field)
        if not re.fullmatch(r"[0-9*,/-]+", field):
            return None
        f[k] = field
    return " ".join(f)


def _field_set(f, dow=False):
    """The set of numbers a plain cron field denotes (`2-4` == `2,3,4`; dow 7 == 0), or None
    when it uses `*` or `/` (then fields compare as text)."""
    if not re.fullmatch(r"\d{1,3}(?:-\d{1,3})?(?:,\d{1,3}(?:-\d{1,3})?)*", f):
        return None
    out = set()
    for part in f.split(","):
        a, _, b = part.partition("-")
        a, b = int(a), int(b or a)
        if b < a or b - a > 400:
            return None
        out.update(range(a, b + 1))
    return frozenset(0 if dow and v == 7 else v for v in out)


def _cron_equal(a, b, fields=range(5)):
    """Do two cron exprs mean the same schedule (on the given field indexes)?"""
    na, nb = _cron_norm(str(a or "")), _cron_norm(str(b or ""))
    if not (na and nb):
        return str(a or "").strip() == str(b or "").strip()
    fa, fb = na.split(), nb.split()
    for k in fields:
        if fa[k] != fb[k] and (_field_set(fa[k], k == 4) is None or _field_set(fa[k], k == 4) != _field_set(fb[k], k == 4)):
            return False
    return True


def _cells(line):
    """Markdown table cells, splitting only on UNescaped pipes (`\\|` is literal text)."""
    return re.split(r"(?<!\\)\|", line)


def _header_cols(l):
    """({'id','name','schedule','script': col}, width) if `l` is a jobs-table header, else None."""
    t = l.strip()
    t = (t if t.startswith("|") else "|" + t)
    t = (t if t.endswith("|") else t + "|")
    hdr = [c.strip().lower() for c in _cells(t)]
    col = {}
    for j, c in enumerate(hdr):
        for key in ("id", "name", "schedule", "script"):
            if key not in col and (c == key or (key in ("schedule", "script") and re.fullmatch(key + r"\s*\(.*\)", c))):
                col[key] = j
    for j, c in enumerate(hdr):
        if j not in col.values() and re.search(r"\b(?:skill|deliver|delivery|notes?|docs?)\b", c):
            col["label"] = j
            break
    return (col, len(hdr)) if {"id", "name", "schedule"} <= set(col) else None


_DELIM = re.compile(r"\s*\|?\s*:?-+:?\s*(?:\|\s*:?-+:?\s*)*\|?\s*")   # a GFM table delimiter row


def _job_rows(lines):
    """[(line, cols, width)] for every job row whose table header (the line above its
    `|---|` delimiter row) is a jobs header with ID + Name + Schedule. A row under any other
    header, after a heading/prose line that ended its table, or inside a code fence is not
    ours and is never checked or edited; there is no positional fallback."""
    out, cur, fence = [], None, None
    for i, l in enumerate(lines):
        fm = re.match(r"\s{0,3}(`{3,}|~{3,})(.*)$", l)
        if fence:                                       # inside a fence: only its closer ends it
            if fm and fm.group(1)[0] == fence[0] and len(fm.group(1)) >= len(fence) and not fm.group(2).strip():
                fence = None
            continue
        if fm and not (fm.group(1)[0] == "`" and "`" in fm.group(2)):   # ```x``` is inline code
            fence, cur = fm.group(1), None
            continue
        nxt = lines[i + 1] if i + 1 < len(lines) else ""
        if "|" in l and "|" in nxt and _DELIM.fullmatch(nxt) and not _DELIM.fullmatch(l):
            cur = _header_cols(l)                       # a new table: its header decides
            continue
        if _DELIM.fullmatch(l) and "|" in l:
            continue
        if not l.strip():
            continue                                    # blank lines don't end the current table
        if not l.lstrip().startswith("|"):
            cur = None                                  # a heading / prose line ends it
            continue
        if cur and re.match(r"\|\s*`([0-9a-f]{6,})`\s*\|", l):
            out.append((l, cur[0], cur[1]))
    return out


def check_crons():
    rel = "Hermes Agent/Routines.md"
    text = _read_core(rel, "the Routines table")
    if text is None:
        return
    crons = gt_crons()
    if crons is None:
        return
    byid = {c["id"]: c for c in crons}
    lines, earlier = text.splitlines(), _seen_schedules()
    canon = re.compile(r"\s*\*\*\[PAUSED\]\*\*", re.I)
    loose = re.compile(r"\s*(?:\*\*\[PAUSED\]\*\*|\[PAUSED\]|\(PAUSED\)|\*\*PAUSED\*\*)", re.I)
    rows = _live_rows(lines, byid)
    if not rows:
        add("cron", "review", rel, "could not find the jobs table (a header with ID | Name | Schedule columns) — cron rows not checked")
    split = lambda l: _cells(l if l.rstrip().endswith("|") else l + "|")
    stale = [r for r in rows if _row_id(r[0]) not in byid]
    mass = bool(stale) and (not crons or len(stale) > max(3, len(rows) // 4))
    if mass:
        add("cron", "review", rel, "%d of %d Routines rows have no job in jobs.json — too many to be real removals, so none were retired (check jobs.json)" % (len(stale), len(rows)))
    documented = set()
    heading, checked = "", {r[0] for r in rows} | {r[0] for r in _retired_rows(lines)}
    others = {r[0] for r in _job_rows(lines)} - checked
    for line in lines:
        if line.startswith("#"):
            heading = line
        elif line in others and not re.search(r"(?i)\b(?:retired|history|removed|old|before|archived?|previous|log|changelog)\b", heading):
            add("cron", "review", rel, "`%s` is in a jobs table that lists no current job — not checked" % _row_id(line))
    for line, col, width in rows:
        jid = _row_id(line)
        documented.add(jid)
        trail = line.rstrip().endswith("|")     # a row may omit the closing pipe (valid markdown)
        cells = split(line)
        name = cells[col["name"]].strip() if len(cells) > col["name"] else ""
        job = byid.get(jid)
        if not job:
            if not mass:
                label = _plain(canon.sub("", name), 80) or "?"
                add("cron", "auto", rel, "`%s` (%s) is no longer in jobs.json — row moved to \"Retired jobs\"" % (jid, label),
                    (rel, _retire_row(line)))
            continue
        if len(cells) != width:
            add("cron", "review", rel, "Routines row `%s` has %d cells but the header has %d (stray `|`?) — row not checked" % (jid, len(cells), width))
            continue
        unknown = not job["expr"] and not job["kind"]              # no schedule recorded: leave the cell be
        sched_cell = cells[col["schedule"]]
        new_cells, notes = cells[:], []
        # The documented expr: the ONE cron-shaped backticked token in the schedule cell —
        # daily 07:30 (`30 7 * * *`) or bare. A decoy backtick span (`after 999de4b21eec`,
        # `backup_hermes.py`) is never taken for one.
        claimed = raw = None
        main, remark = _split_remark(sched_cell)          # only `main` states the schedule
        raws = [t for t in re.findall(r"`([^`]+)`", main) if _cron_norm(t)]
        named = [t for t in raws if not re.fullmatch(r"[0-9*,/ -]+", t.strip())]
        bad = False                              # can't be patched in place: rewrite the cell from jobs.json
        if len(raws) > 1 or named:
            bad = not all(_cron_equal(t, job["expr"]) for t in raws)
        elif raws:
            raw, claimed = raws[0], raws[0].strip()
        gloss = re.sub(r"`[^`]*`", "", re.sub(r"\(`[^`]*`\)", "", main))
        want = _expr_hm(job["expr"])
        cell = main
        bad = bad or (claimed is not None and not job["expr"])
        expr_drift = claimed is not None and bool(job["expr"]) and not _cron_equal(claimed, job["expr"])
        if expr_drift:
            # Patch in place only a change whose human copy can be rewritten too: the days unchanged AND
            # either a fixed time of day both before and after, or only the minute changed. Anything
            # else would leave words contradicting the new expr, so the whole cell is rewritten.
            old, new = claimed.split(), str(job["expr"]).split()
            other_time = re.search(r"\b\d{1,2}\s*[ap]\.?m\b|\b\d{1,2}\.\d{2}\b|(?<![\d:]):\d{2}\b|\b(?:morning|afternoon|evening|night|noon|midnight|on the hour)\b",
                                   re.sub(r"(?<![\d:])\d{1,2}:\d{2}(?![\d:])(\s*[ap]\.?m\b)?", "", gloss), re.I)
            safe = len(new) == 5 and not other_time and _cron_equal(claimed, job["expr"], fields=(2, 3, 4)) and (
                (_expr_hm(claimed) and want) or (old[1] == new[1] and old[0].isdigit() and new[0].isdigit()))
            if not safe:
                expr_drift, bad = False, True
        if expr_drift:
            cell = cell.replace("`%s`" % raw, "`%s`" % job["expr"], 1)
        # A time in the cell is the schedule's when its clause is pure schedule wording, or when the job
        # provably had it. Any other ("feeds the 08:00 digest", a timeout) is not ours to change.
        old_hms = {_expr_hm(e) for e in earlier.get(jid, []) + ([claimed] if claimed else [])} - {None, want}
        clauses = [c for c in re.split(r"[,;()]", gloss) if not _REMARK.search(c)]
        hms = sorted({t for c in clauses for t in _hm_tokens(c) if _CELL_WORDS.fullmatch(c) or t in old_hms})
        said = [t for c in clauses for t in _hm_tokens(c)]
        if want and not hms and len(said) == 1 and said[0] != want:       # the only time it gives, and it differs
            add("cron", "review", rel, "`%s` schedule cell says %02d:%02d; the job runs %02d:%02d" % ((jid,) + said[0] + want))
        time_ok = not hms or bool(want and hms == [want])
        # Rewrite the time only when the cell's ONE expr is (now) right — never next to stale exprs.
        if not bad and not time_ok and want and len(hms) == 1 and raws:
            fixed = _fix_hm(cell, want, hms[0])
            if fixed is not None:
                cell, time_ok = fixed, True
                notes.append("schedule time %02d:%02d -> %02d:%02d" % (hms[0][0], hms[0][1], want[0], want[1]))
        if not time_ok and (expr_drift or (want and want not in hms)):
            bad = True
        if _every_hour(job["expr"]) and any(re.search(r"(?<![\d-])\d{1,2}\s*[-–]\s*\d{1,2}(?![\d-])", c) for c in clauses):
            bad = True                           # "08-21" beside an expr that runs every hour
        cell += remark
        if unknown:
            cell, bad, expr_drift, notes = sched_cell, False, False, []
        if bad:
            cell, notes = _schedule_cell(job, sched_cell), []
            if cell is None:
                add("cron", "review", rel, "`%s` schedule is now `%s`; the cell '%s' has wording that can't be rewritten safely"
                    % (jid, job["expr"], sched_cell.strip()))
                cell = sched_cell
            elif cell.strip() == sched_cell.strip():
                add("cron", "review", rel, "`%s` schedule cell '%s' can't be reconciled with jobs.json `%s`" % (jid, sched_cell.strip(), job["expr"]))
                cell = sched_cell
            else:
                notes = ["schedule rewritten from jobs.json (was '%s')" % sched_cell.strip()]
        elif expr_drift:
            notes.insert(0, "schedule expr '%s' -> '%s'" % (claimed, job["expr"]))
        new_cells[col["schedule"]] = cell
        script = os.path.basename(str(job.get("script") or ""))
        if script and "script" in col:
            claimed_script = cells[col["script"]].strip().strip("`").strip()
            if re.fullmatch(r"[\w.-]+\.(?:py|sh)", claimed_script) and claimed_script != script:
                new_cells[col["script"]] = " %s " % script
                notes.append("script %s -> %s" % (claimed_script, script))
            elif claimed_script and script not in claimed_script:           # hand wording: not ours to replace
                add("cron", "review", rel, "`%s` Script column says `%s` but the job runs `%s`" % (jid, claimed_script, script))
        # Paused-state marker: the canonical bold **[PAUSED]** token in the Name cell. ADD it when
        # the job is paused (normalising a non-standard [PAUSED]/(PAUSED)/**PAUSED** there), REMOVE
        # any marker when the job is active. The plain word "paused" is not a marker.
        name_cell = new_cells[col["name"]]
        trailing = re.compile(r"(?:%s)+\s*$" % loose.pattern, re.I)    # a marker is the LAST thing in the Name cell
        if job["paused"] and not canon.search(name_cell):
            new_cells[col["name"]] = trailing.sub("", name_cell).rstrip() + " **[PAUSED]** "
            notes.append("add [PAUSED] marker (paused in jobs.json)")
        elif not job["paused"] and trailing.search(name_cell):
            new_cells[col["name"]] = trailing.sub("", name_cell).rstrip() + " "
            notes.append("remove [PAUSED] marker (active in jobs.json)")
        elif not job["paused"] and re.search(r"\[PAUSED\]|\(PAUSED\)|\*\*PAUSED\*\*", line) and not _PAST.search(line):
            add("cron", "review", rel, "`%s` is active in jobs.json but its row still says paused" % jid)
        new_line = "|".join(new_cells)
        if not trail:
            new_line = new_line[:-1]
        if notes and new_line != line:
            # ONE finding per row, so two drifts on the same row can't invalidate each other's anchor.
            add("cron", "auto", rel, "`%s` %s" % (jid, "; ".join(notes)), (rel, _swap_line(line, new_line)))
    routine = [c for c in crons if c["kind"] != "once"]          # one-shot reminders aren't routines
    for c in routine:
        if rows and c["id"] not in documented:
            if re.search(r"(?m)^\|\s*%s\s*\|" % re.escape(c["id"]), text) or not (c["expr"] or c["kind"]):
                add("cron", "review", rel, "job `%s` (%s) is missing from Routines table or listed in a form the audit can't use" % (c["id"], c["name"]))
                continue
            if not re.fullmatch(r"[0-9a-f]{6,}", c["id"]):
                add("cron", "review", rel, "job `%s` (%s) is missing from Routines table and its id can't be listed there" % (c["id"], c["name"]))
                continue
            add("cron", "auto", rel, "added missing job `%s` (%s) to the Routines table" % (c["id"], c["name"]),
                (rel, _add_row(_job_row(c, rows[-1][1], rows[-1][2], text), c["id"], byid)))
    hit = _current_count(rel, text)                # a dated "was 7 active + 2 paused" stays
    mc = hit and hit[2]
    if mc and not mass:
        act = sum(1 for c in routine if not c["paused"])
        pau = len(routine) - act
        if (int(mc.group(1)), int(mc.group(2))) != (act, pau):
            add("cron", "auto", rel, "job count %s + %s paused -> %d active + %d paused" % (mc.group(1), mc.group(2), act, pau),
                (rel, _swap_count(rel, mc.group(0), "**%d active + %d paused**" % (act, pau))))


def check_job_refs():
    """Job ids / schedules quoted OUTSIDE the Routines table (skill notes, People notes). Only a compact
    reference tag is edited (see _reference_tags), and only a value the job really had before, as
    remembered from earlier runs. Anything else that disagrees is reported."""
    crons = gt_crons()
    if not crons:          # unreadable (already reported) or empty: nothing to compare against
        return
    byid, earlier = {c["id"]: c for c in crons}, _seen_schedules()
    routines = os.path.join("Hermes Agent", "Routines.md")
    seen, lines = set(), []
    for rel, text in all_notes().items():
        if rel == routines:
            continue
        all_lines = text.split("\n")
        code, records = _mask(text, inline=False).split("\n"), _record_lines(rel, all_lines)
        for n, line in enumerate(all_lines):
            ids = sorted({t for t in re.findall(r"`([0-9a-f]{12})`", code[n])
                          if re.search(r"[a-f]", t) and re.search(r"\d", t)})
            if ids and n not in records and (rel, line) not in seen:
                seen.add((rel, line))
                lines.append((rel, line, ids))

    def dead(line, ids):
        return [t for t in ids if t not in byid and "`%s`%s" % (t, RETIRED_MARK) not in line
                and not _past(line, line.find("`%s`" % t))
                and not re.search(r"(?i)\b(?:commit|sha|hash|rev|revision|checksum)\b[\s:*(]*`%s`" % t, line)]

    # A 12-hex token is taken for a removed job only with evidence: "job/cron `id`", `id` followed by a
    # cron expr, or a trace of that job (on disk, or seen by an earlier run).
    def proven(line, t):
        return bool(re.search(r"(?i)\b(?:cron|job)\b[\s:*(]*`%s`" % t, line)
                    or re.search(r"`%s`\s*[-–—(]\s*`[0-9*,/-]+(?: [0-9*,/A-Za-z-]+){4}`" % t, line) or _was_job(t))
    mass = len({t for _, line, ids in lines for t in dead(line, ids) if proven(line, t)}) > MANY
    for rel, line, ids in lines:
        new, what = line, []
        for t in dead(line, ids):
            if proven(line, t) and not mass:
                new = new.replace("`%s`" % t, "`%s`%s" % (t, RETIRED_MARK))
                what.append("marked `%s` as a retired job" % t)
            else:
                _warn_once("jobref", (rel, t), "cron-ref", rel, "mentions job `%s`, which is not in jobs.json (retired/renamed?)" % t)
        for t in ids:
            if t in byid and "`%s`%s" % (t, RETIRED_MARK) in new:
                new = new.replace("`%s`%s" % (t, RETIRED_MARK), "`%s`" % t)
                what.append("`%s` is a job again" % t)
        known = [t for t in ids if t in byid]
        for jid in known:
            job = byid[jid]
            old = [e for e in earlier.get(jid, []) if job["expr"] and not _cron_equal(e, job["expr"])]
            if not old:                                   # nothing it quotes can be provably stale
                continue
            for a, b in reversed(_reference_tags(new, jid)):
                if _past(new, a) or _hedged(new, a, b) or _LEAD_LABEL.search(new[:a]):
                    continue
                tag = _update_tag(new[a:b], job["expr"], old)
                if tag is not None and tag != new[a:b]:
                    what.append("`%s` schedule updated: '%s' -> '%s'" % (jid, new[a:b], tag))
                    new = new[:a] + tag + new[b:]
        if new != line:
            add("cron-ref", "auto", rel, "; ".join(what), (rel, _swap_line(line, new)), at=line)
        # what is left and still disagrees is reported, never guessed at
        if len(known) != 1 or dead(new, ids):
            continue
        jid, job = known[0], byid[known[0]]
        exprs, want = _cron_tokens(new), _expr_hm(job["expr"])
        if len(exprs) == 1 and job["expr"] and not _cron_equal(exprs[0], job["expr"]):
            if not _past(new, new.find(exprs[0])):
                _warn_once("jobexpr", (rel, jid), "cron-ref", rel, "says `%s` runs `%s`; jobs.json has `%s`" % (jid, exprs[0], job["expr"]))
            continue
        for a, b in _claimed_times(new, jid) if want else []:
            hm = _hm_tokens(new[a:b])
            if hm and hm[0] != want and not (_past(new, a) or _hedged(new, a, b)):
                _warn_once("jobtime", (rel, jid), "cron-ref", rel, "says `%s` runs at %02d:%02d; jobs.json fires at %02d:%02d" % ((jid,) + hm[0] + want))


def _orphan_label(d):
    """'"<job name>", last run <date>' from the newest output file's header, for a readable report."""
    try:
        files = sorted(f for f in os.listdir(os.path.join(CRON_OUT, d)) if f.endswith(".md"))
        if not files:
            return "no runs saved"
        with open(os.path.join(CRON_OUT, d, files[-1]), encoding="utf-8", errors="replace") as f:
            head = f.readline().strip()
        name = re.sub(r"^#\s*Cron Job:\s*", "", head) or "?"
        return '"%s", last run %s' % (name[:60], files[-1][:10])
    except OSError:
        return "unreadable"


def check_orphaned_output():
    """Cron output dirs whose job no longer exists in jobs.json (one-shot reminders, deleted
    jobs). Auto-fixable: --fix MOVES them into ORPHAN_TRASH/<ts>/ (pruned after KEEP_DAYS).
    Never acts on an unknown/empty job list, on names that aren't job ids, on symlinks, or
    on a bulk "orphaning" that looks like broken ground truth rather than stale jobs."""
    if not os.path.isdir(CRON_OUT):
        return
    crons = gt_crons()
    if crons is None:
        return
    dirs = sorted(d for d in os.listdir(CRON_OUT)
                  if JOB_ID_RE.fullmatch(d) and os.path.isdir(os.path.join(CRON_OUT, d))
                  and not os.path.islink(os.path.join(CRON_OUT, d)))
    if not crons:
        if dirs:
            add("cron-output-orphan", "review", "system", "jobs.json lists no jobs but %d output dirs exist — not cleaning anything; check the scheduler" % len(dirs))
        return
    active = {c["id"] for c in crons}
    if not all(JOB_ID_RE.fullmatch(i) for i in active):
        add("cron-output-orphan", "review", "system", "jobs.json has job ids in an unexpected format — orphan cleanup skipped")
        return
    orphans = [d for d in dirs if d not in active]
    if len(orphans) > max(3, len(dirs) // 4):
        add("cron-output-orphan", "review", "system", "%d of %d cron output dirs have no job in jobs.json — too many to be stale one-shots; not cleaning (check jobs.json)" % (len(orphans), len(dirs)))
        return
    for d in orphans:
        add("cron-output-orphan", "auto", "system", "orphaned cron output dir `%s` (%s) — job no longer in jobs.json" % (d, _orphan_label(d)), action=d)


def check_skills():
    inv = gt_skills()  # rel_dir -> {name, version}
    missing = []
    for nf in sorted(glob.glob(os.path.join(SKILLS_NOTES, "*.md"))):
        if ".bak-" in os.path.basename(nf) or os.path.basename(nf) == "Skills MOC.md":
            continue
        rel = os.path.relpath(nf, VAULT)
        try:
            text = open(nf, encoding="utf-8").read()
        except Exception as e:
            _warn_once("note", rel, "skill-version", rel, "could not read `%s` (%s) — version not verified" % (rel, type(e).__name__))
            continue
        body, refs = _mask(text, inline=False), []                  # offsets as in `text`
        records = _record_lines(rel, text.split("\n"))
        for m in re.finditer(r"~/\.hermes/skills/([\w./-]*[\w/-])(?:`?\s*\(v([\d.]+)\))?", body):
            d = m.group(1).rstrip("/")
            start, end = text.rfind("\n", 0, m.start()) + 1, text.find("\n", m.start())
            line = text[start:end if end >= 0 else len(text)]
            parts = d.split("/")
            exists = d in inv or os.path.exists(os.path.join(INSTALL, d))
            if not d or re.match(r"/?[<*{$\[]", text[m.end(1):]) or _past_skill(line, m.start() - start, m.end() - start) or (
                    text.count("\n", 0, m.start()) in records):
                continue                                            # placeholder, glob or a record of the past
            if not exists and (re.search(r"\.[A-Za-z0-9]{1,5}$", d) or any("/".join(parts[:k]) in inv for k in range(1, len(parts)))
                               or any(r != d and r.startswith(d) for r in inv)):
                continue                                            # a file, or something inside a skill
            refs.append((m, d, line, exists))
        ref = next((r for r in refs if r[0].group(2)), refs[0] if refs else None)
        if not ref:
            continue
        m, d, line, exists = ref
        claimed = m.group(2)
        if exists:
            marked = re.compile(r"(~/\.hermes/skills/%s(?![\w-])/?`?(?:\s*\(v[\d.]+\))?)%s" % (re.escape(d), re.escape(GONE_MARK)))
            if marked.search(line):                  # only the mark on THIS path, not a neighbour's
                add("skill-path", "auto", rel, "skills/%s is installed again — removed the \"no longer installed\" mark" % d,
                    (rel, _swap_line(line, marked.sub(lambda m: m.group(1), line))))
                continue
            truth = inv.get(d, {}).get("version", "")
            if claimed and truth and truth != claimed:
                new = m.group(0).replace("(v%s)" % claimed, "(v%s)" % truth, 1)
                add("skill-version", "auto", rel, "%s version note=v%s actual=v%s" % (d, claimed, truth),
                    (rel, _swap_line(line, line.replace(m.group(0), new, 1))))
        elif GONE_MARK not in line:
            missing.append((rel, d, line, claimed))
    mass = not inv or len(missing) > MANY or _unlistable(INSTALL)
    for rel, d, line, claimed in missing:
        if mass:
            add("skill-path", "review", rel, "references skills/%s which is not installed (renamed/archived?)" % d)
            continue
        base = os.path.basename(d)
        same = [r for r, s in inv.items() if os.path.basename(r) == base or s["name"] == base]
        if len(same) == 1:
            new_d = same[0]
        elif not same and os.path.isdir(os.path.join(ARCHIVE, base)):
            new_d = ".archive/" + base
        else:
            new_d = None
        path = r"~/\.hermes/skills/%s(?![\w-])" % re.escape(d)
        if new_d:
            new = re.sub(path, lambda m: "~/.hermes/skills/" + new_d, line)
            truth = inv.get(new_d, {}).get("version")
            if claimed and truth:
                new = new.replace("(v%s)" % claimed, "(v%s)" % truth, 1)
            detail = "skills/%s moved to skills/%s — path updated" % (d, new_d)
        else:
            new = re.sub(r"(%s/?`?(?:\s*\(v[\d.]+\))?)" % path, lambda m: m.group(1) + GONE_MARK, line, count=1)
            detail = "skills/%s is gone — marked as no longer installed" % d
        add("skill-path", "auto", rel, detail, (rel, _swap_line(line, new)))


def check_new_skills():
    """A skill you built that has no note yet gets one (the MOC check then lists it)."""
    if not os.path.isdir(SKILLS_NOTES):
        return
    blob = "\n".join(all_notes().values())
    titles = {_norm(t) for t in _TITLES}
    new = []
    for d, s in gt_skills().items():
        fm = _frontmatter(os.path.join(INSTALL, d, "SKILL.md"))
        base = os.path.basename(d)
        if not re.search(r"(?i)\bham\b|\banthony\b", str(fm.get("author") or "")) or _norm(base) in titles:
            continue
        # any path to it, old category included: a moved skill's note is being repointed, not missing
        if not re.search(r"~/\.hermes/skills/(?:[\w.-]+/)*%s(?![\w-])" % re.escape(base), blob):
            new.append((d, base, fm, s["version"]))
    if len(new) > MANY:
        add("new-skill", "review", "Skills", "%d skills you built have no note — too many to be new, so none were created" % len(new))
        return
    for d, base, fm, version in new:
        title = " ".join(w.upper() if w in _UPPER else w.capitalize() for w in re.split(r"[-_]", base) if w)
        rel = os.path.join("Hermes Agent", "Skills", title + ".md")
        body = "# %s\n\n**Built by Ham (author: ham).** %s Skill: `~/.hermes/skills/%s`%s.\n\n_Added by Vault Audit on %s from the skill's SKILL.md._\n\n## Related\n- [[Skills MOC]]\n" % (
            title, _plain(fm.get("description")), d, " (v%s)" % version if re.fullmatch(r"[\d.]+", version) else "", _today())
        add("new-skill", "auto", rel, "new note for your skill %s" % d,
            (rel, lambda text, body=body: body if text is None else None))


def _note_origin(title):
    f = os.path.join(SKILLS_NOTES, title + ".md")
    if not os.path.exists(f):
        return None
    t = open(f, encoding="utf-8").read().lower()
    if "built by ham" in t or "author: ham" in t or "user-tuned" in t:
        return "ham"
    if "origin: bundled" in t or "bundled (" in t or "origin: hermes agent" in t:
        return "bundled"
    return None


_MOC = "Hermes Agent/Skills/Skills MOC.md"
_MOC_HEADS = {"ham": "## Built by Ham", "bundled": "## Bundled / Hermes Agent"}


def check_moc_grouping():
    rel = _MOC
    text = _read_core(rel, "Skills MOC grouping and archive bookkeeping")
    if text is None:
        return
    lines = text.splitlines()
    def hdr(prefix):
        return next((i for i, l in enumerate(lines) if l.startswith(prefix)), None)
    i_ham, i_bun = hdr(_MOC_HEADS["ham"]), hdr(_MOC_HEADS["bundled"])
    if i_ham is None or i_bun is None or i_bun < i_ham:
        add("moc", "review", rel, "could not locate the 'Built by Ham' / 'Bundled' sections to verify grouping")
        return
    i_next = next((i for i in range(i_bun + 1, len(lines)) if lines[i].startswith("## ")), len(lines))
    moves = {}
    for cur, body in (("ham", lines[i_ham + 1:i_bun]), ("bundled", lines[i_bun + 1:i_next])):
        for b in body:
            dest = _note_origin(_title_of(b)) if b.startswith("- [[") else None
            if dest and dest != cur:
                moves[b] = dest
    if not moves:
        return

    def regroup(ls):
        if not all(b in ls for b in moves):
            return None
        out, blocks = list(ls), []                     # only these bullets move; all other lines stay put
        for b, dest in moves.items():
            n = out.index(b)
            end = _block_end(out, n)
            blocks.append((out[n:end], dest))
            del out[n:end]
        for block, dest in blocks:
            out = _insert_bullet(out, _MOC_HEADS[dest], block)
        return out
    add("moc", "auto", rel, "regroup by page origin: " + "; ".join("%s -> %s" % (_title_of(b), d) for b, d in moves.items()),
        (rel, _edit(regroup)))


def check_moc_listing():
    """Every skill note with a known origin is linked from the MOC."""
    text = _read_core(_MOC, "Skills MOC grouping and archive bookkeeping")
    if text is None:
        return
    linked = {t.strip().split("/")[-1].lower() for t in re.findall(r"\[\[([^\]\|#\\]+)", text)}
    lost = []
    for nf in sorted(glob.glob(os.path.join(SKILLS_NOTES, "*.md"))):
        title = os.path.basename(nf)[:-3]
        if ".bak-" in os.path.basename(nf) or title == "Skills MOC" or title.lower() in linked:
            continue
        origin = _note_origin(title)
        if origin and any(l.startswith(_MOC_HEADS[origin]) for l in text.splitlines()):
            lost.append((title, origin, _read_file(nf)))
    if len(lost) > MANY:
        add("moc", "review", _MOC, "%d skill notes are not linked here — too many to add blindly" % len(lost))
        return
    for title, origin, note in lost:
        m = re.search(r"~/\.hermes/skills/([\w./-]*[\w-])", note)
        desc = _plain(_frontmatter(os.path.join(INSTALL, m.group(1), "SKILL.md")).get("description"), 90) if m else ""
        bullet = "- [[%s]]%s" % (title, " - " + desc if desc else "")
        add("moc", "auto", _MOC, "added [[%s]] to the Skills MOC" % title,
            (_MOC, _edit(lambda ls, h=_MOC_HEADS[origin], b=bullet: None if b in ls else _insert_bullet(ls, h, [b]))))


def check_vip():
    vip = dict(gt_vip())
    if not vip:
        return
    anthony_rel = "People/Anthony (Ham).md"
    anthony = _read_core(anthony_rel, "the VIP roster") or ""
    try:
        triage = read("Hermes Agent/Skills/Email Gmail Triage.md")   # optional second roster
    except Exception:
        triage = ""
    if not (anthony or triage):
        return
    roster = anthony + "\n" + triage
    missing = [e for e in sorted(vip) if e not in roster]
    for e in missing:
        if anthony and len(missing) <= MANY:
            add("vip", "auto", anthony_rel, "added VIP sender %s from the skill" % e,
                (anthony_rel, _append_to_section(VIP_H, "- %s `%s`" % (_plain(vip[e], 40), e))))
        else:
            add("vip", "review", anthony_rel, "VIP sender %s is in the skill but not in the vault roster" % e)
    fam = re.search(r"## Family[^\n]*\n(.*?)(?:\n## |\Z)", anthony, re.S)
    if fam:
        for e in (x.rstrip(".-") for x in re.findall(r"[\w.+-]+@[\w.-]+", fam.group(1))):
            if e not in vip and e != "centre_admin@myfirstskool.com":
                # not fixable from here: it means this address is NOT protected by the triage skill
                add("vip", "review", anthony_rel, "family email %s in vault is not in the skill VIP_EMAILS" % e)


def check_env_keys():
    rel = "Hermes Agent/API Reference.md"
    text = _read_core(rel, "env key names")
    if text is None:
        return
    envk = gt_env_keys()
    if envk is None:
        _warn_once("env", ENVF, "env", ".env", "could not read ~/.hermes/.env — env key names and channel ids not verified")
        return
    names = sorted(k for k in set(re.findall(r"`([A-Z][A-Z0-9_]{4,})`", text)) if k.endswith(("KEY", "TOKEN", "SECRET")))
    gone = [k for k in names if k not in envk and re.search(r"`%s`(?!%s)" % (k, re.escape(NOENV_MARK)), text)]
    for k in gone:
        if not envk or len(gone) > MANY:
            add("env", "review", rel, "API Reference names `%s` but it is not a key in .env" % k)
            continue
        add("env", "auto", rel, "`%s` is not a key in .env — marked in the note" % k,
            (rel, lambda t, k=k: re.sub(r"`%s`(?!%s)" % (k, re.escape(NOENV_MARK)), "`%s`%s" % (k, NOENV_MARK), t) if t else None))
    for k in names:
        if k in envk and "`%s`%s" % (k, NOENV_MARK) in text:
            add("env", "auto", rel, "`%s` is in .env again — mark removed" % k,
                (rel, lambda t, k=k: t.replace("`%s`%s" % (k, NOENV_MARK), "`%s`" % k) if t else None))


def check_ids():
    if gt_env_keys() is None:
        _warn_once("env", ENVF, "env", ".env", "could not read ~/.hermes/.env — env key names and channel ids not verified")
        return
    home = gt_env_value("DISCORD_HOME_CHANNEL")
    if not home:
        return
    if not re.fullmatch(r"\d{17,20}", home):
        add("ids", "review", ".env", "DISCORD_HOME_CHANNEL is not a channel id — channel ids not verified")
        return
    declares = (r"(?i)^\s*(?:[-*]\s*)?\**(?:home(?:\s*/\s*real)?|main|work\s*/\s*main)\s+channel\**\s*:\s*\**`?(\d{17,20})(?!\d)",
                r"(?i)^\s*(?:[-*]\s*)?\**`?DISCORD_HOME_CHANNEL`?\s*[=:]\s*\**`?(\d{17,20})(?!\d)")
    for rel in ["Hermes Agent/Operations.md", "People/Anthony (Ham).md"]:
        text = _read_core(rel, "channel ids")
        if text is None or home in text:
            continue
        lines, hits = text.split("\n"), {}
        records, code = _record_lines(rel, lines), _mask(text, inline=False).split("\n")
        for n, l in enumerate(lines):
            m = next(filter(None, (re.search(p, code[n]) for p in declares)), None)
            if m and n not in records and not (_PAST.search(l) or _HEDGED.search(l) or re.search(r"(?i)playground|\btest", l)):
                hits[l] = l[:m.start(1)] + home + l[m.end(1):]
        for l in sorted(hits):
            add("ids", "auto", rel, "home channel is now %s — updated" % home, (rel, _swap_line(l, hits[l])))
        if not hits:
            add("ids", "review", rel, "DISCORD_HOME_CHANNEL=%s not found in note (channel changed?)" % home)


def check_wikilinks():
    notes = all_notes()                      # read the vault once
    if _unlistable(VAULT):
        add("links", "review", "vault", "part of the vault can't be listed — wikilinks not checked")
        return
    by_norm = {}
    for rel in notes:
        title = os.path.basename(rel)[:-3]
        by_norm.setdefault(_near(title), set()).add(title)
    found = {}
    for rel, text in notes.items():
        # Links inside code are examples, not links. (?<!!) skips embeds ![[file.png]];
        # Obsidian resolves links case-insensitively and by basename, so compare that.
        for _, _, _, tgt in _prose_links(text):
            key = unicodedata.normalize("NFC", re.sub(r"\.md$", "", tgt.split("/")[-1], flags=re.I)).lower()
            if not tgt or key in _TITLES or (rel, tgt) in found:
                continue
            base = tgt.split("/")[-1]
            if "." in base and glob.glob(os.path.join(glob.escape(VAULT), "**", glob.escape(base)), recursive=True):
                continue                                # a link to an attachment that exists
            found[(rel, tgt)] = key
    for (rel, tgt), key in found.items():
        if len(found) > 2 * MANY:
            add("links", "review", rel, "dangling wikilink [[%s]]" % tgt)
            continue
        near = by_norm.get(_near(key), set()) if _near(key) else set()
        new = next(iter(near)) if len(near) == 1 else None
        add("links", "auto", rel, "dangling wikilink [[%s]] — %s" % (tgt, "pointed at [[%s]]" % new if new else "made plain text"),
            (rel, _relink(tgt, new)))


def check_archive():
    rel = _MOC
    if not os.path.isdir(ARCHIVE):
        return
    try:
        text = read(rel)
    except Exception:
        return            # check_moc_grouping already reported the unreadable MOC
    m = re.search(r"(?ms)^## Archived[^\n]*\n(.*?)(?=^## |\Z)", text)
    if not m:
        add("archive", "review", rel, "no '## Archived' section in the MOC — archive bookkeeping not verified")
        return
    body = m.group(1)
    listed = set(re.findall(r"`([\w.-]+)`", body))
    present, archived = set(), {}                 # every folder name at any depth; name -> path of each skill
    for d, subdirs, files in os.walk(ARCHIVE):
        subdirs[:] = [s for s in subdirs if not s.startswith(".")]
        if d != ARCHIVE:
            present.add(os.path.basename(d))
            if "SKILL.md" in files:
                archived[os.path.basename(d)] = d
                subdirs[:] = []
    for top in os.listdir(ARCHIVE):               # a top folder with no SKILL.md anywhere below is one too
        path = os.path.join(ARCHIVE, top)
        if not top.startswith(".") and os.path.isdir(path) and not any(p.startswith(path + os.sep) or p == path for p in archived.values()):
            archived[top] = path
    for d in sorted(set(archived) - listed):
        if not re.fullmatch(r"[\w.-]+", d):
            add("archive", "review", rel, "archived skill '%s' not listed in the MOC Archived section" % d)
            continue
        desc = _plain(_frontmatter(os.path.join(archived[d], "SKILL.md")).get("description"), 100).rstrip(".")
        bullet = "- `%s` - %sarchived (noticed %s)." % (d, desc + "; " if desc else "", _today())
        add("archive", "auto", rel, "listed archived skill '%s'" % d, (rel, _append_to_section("## Archived", bullet)))
    gone = sorted(t for t in listed - present if "." not in t and re.search(r"(?m)^- `%s`" % re.escape(t), body))
    for t in gone:
        if not archived or len(gone) > MANY or _unlistable(ARCHIVE):
            add("archive", "review", rel, "MOC Archived section lists '%s' but it is not in skills/.archive/" % t)
            continue

        def unlist(text, t=t):
            sec = re.search(r"(?ms)^## Archived[^\n]*\n.*?(?=^## |\Z)", text or "")
            if not sec or not re.search(r"(?m)^- `%s`" % re.escape(t), sec.group(0)):
                return None
            new = re.sub(r"(?m)^- `%s`" % re.escape(t), "- %s (no longer in .archive)" % t, sec.group(0))
            return text[:sec.start()] + new + text[sec.end():]
        add("archive", "auto", rel, "'%s' is no longer in skills/.archive/ — noted in the MOC" % t, (rel, unlist))


# ---------- learned (data-driven) rules — the feedback loop ----------
def _risky_regex(p):
    """True if an UNBOUNDED repeat contains another repeat or an alternation — the
    catastrophic-backtracking shapes ((\\w+\\s?)+, (a|aa)+). Python's re can't be interrupted,
    so such a learned rule could hang the unattended run until the watchdog kills it.
    Conservative: a few safe nestings (v(\\d+(?:\\.\\d+)*)) are refused too — write ([\\d.]+)."""
    try:
        tree = _sre_parse.parse(str(p))
    except Exception:
        return False
    rep_ops = {_sre_parse.MAX_REPEAT, _sre_parse.MIN_REPEAT} | {getattr(_sre_parse, "POSSESSIVE_REPEAT", None)}

    def contains_unbounded_or_branch(items):
        for op, av in items:
            if op in rep_ops and (av[1] == _sre_parse.MAXREPEAT or contains_unbounded_or_branch(av[2])):
                return True
            if op == _sre_parse.BRANCH:
                return True
            if op == _sre_parse.SUBPATTERN and contains_unbounded_or_branch(av[-1]):
                return True
        return False

    def walk(items, inside):
        for op, av in items:
            if op in rep_ops:
                lo, hi, sub = av
                if inside and hi > 1:
                    return True
                if hi > 1 and contains_unbounded_or_branch(sub):
                    return True
                if walk(sub, inside or hi == _sre_parse.MAXREPEAT):
                    return True
            elif op == _sre_parse.BRANCH:
                if inside or any(walk(alt, inside) for alt in av[1]):
                    return True
            elif op == _sre_parse.SUBPATTERN:
                if walk(av[-1], inside):
                    return True
            elif op in (_sre_parse.ASSERT, _sre_parse.ASSERT_NOT):
                if walk(av[1], inside):
                    return True
            elif op == getattr(_sre_parse, "ATOMIC_GROUP", None):
                if walk(av, inside):
                    return True
        return False
    return walk(tree, False)


def _read_rules():
    """(rules, None) or (None, reason) — an unreadable file is never treated as 'no rules'."""
    try:
        data = json.load(open(RULES_FILE, encoding="utf-8"))
    except FileNotFoundError:
        return [], None
    except Exception as e:
        return None, type(e).__name__
    rules = data.get("rules", []) if isinstance(data, dict) else None
    if not isinstance(rules, list) or not all(isinstance(r, dict) for r in rules):
        return None, "unexpected shape"
    return rules, None


def load_rules():
    rules, err = _read_rules()
    if rules is None:
        _warn_once("rules", RULES_FILE, "learned", "(rules)", "learned_rules.json is unreadable (%s) — learned rules skipped" % err)
        return []
    return rules


_SECRET_WORDS = ("KEY", "TOKEN", "SECRET", "PASS", "PRIVATE", "AUTH", "CRED", "WEBHOOK", "COOKIE", "BEARER", "SESSION")
_TRUTH_PATH = re.compile(r"[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)*")


def _is_secret_key(name):
    """True unless `name` is a plain dotted path with no credential-looking word in ANY
    component (model.api_key, auth.token.value, GITHUB_TOKEN_RO, SLACK_WEBHOOK_URL, …)."""
    name = str(name or "")
    return not _TRUTH_PATH.fullmatch(name) or any(w in name.upper() for w in _SECRET_WORDS)


def _resolve_truth(source, path):
    """Resolve a ground-truth value for a learned rule. source: config|profile|env."""
    if _is_secret_key(path):   # never resolve (and thus never print/post) a credential value
        return None
    if source == "env":
        return gt_env_value(path)
    if source == "config":
        d = _yaml(CONFIG)
    elif source == "profile":
        prof, _, path = path.partition(".")           # e.g. "pro.model.default"
        d = _yaml(os.path.join(HOME, "profiles", prof, "config.yaml"))
    else:
        return None
    cur = d
    for k in path.split("."):
        if not isinstance(cur, dict):
            return None
        cur = cur.get(k)
    if cur is None or isinstance(cur, (dict, list)):
        return None
    return str(cur).lower() if isinstance(cur, bool) else str(cur)


RULES_TIMEOUT = 30    # seconds for ALL learned rules (run in a child: Python's re can't be interrupted)


def check_learned_rules():
    """Evaluate the declarative rules in learned_rules.json in a CHILD process with a timeout:
    a catastrophic regex can't hang the unattended run (re has no timeout and ignores signals
    mid-match). This is how new drift types are added without code changes (drift-patterns.md)."""
    rules = load_rules()
    if not rules:
        return
    out, slow = "", None
    try:
        boot = "import runpy,sys; sys.path.append(sys.argv.pop(1)); sys.argv[0]=%r; runpy.run_path(sys.argv[0], run_name='__main__')" % os.path.abspath(__file__)
        p = subprocess.run([sys.executable, "-c", boot, os.path.dirname(os.path.dirname(yaml.__file__)), "--_eval-learned"], stdin=subprocess.DEVNULL,
                           capture_output=True, text=True, timeout=RULES_TIMEOUT, env=dict(os.environ, HERMES_HOME=HOME))
        out = p.stdout
        if p.returncode != 0:
            raise RuntimeError("exit %s" % p.returncode)
    except subprocess.TimeoutExpired as e:
        out = e.stdout.decode("utf-8", "replace") if isinstance(e.stdout, bytes) else (e.stdout or "")
        slow = True
    except Exception as e:
        add("learned", "review", "(rules)", "learned rules could not be evaluated (%s) — some may not have run" % type(e).__name__,
            card=("some learned rules didn't run", "Details are in the run file on the Pi."))
    started, done = None, 0
    for line in out.splitlines():     # one JSON line per rule: {"start": id} then {"done": id, "findings": [...]}
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        if "start" in msg:
            started = msg["start"]
        elif "findings" in msg:
            FINDINGS.extend(f for f in msg["findings"] if isinstance(f, dict))
            done, started = done + 1, None
    if slow:
        add("learned", "review", "(rules)", "learned rule [%s] took > %ds (its regex is too slow) — it and any later rules were skipped; simplify or remove it"
            % (started or "?", RULES_TIMEOUT),
            card=("rule %s is too slow, so it and any later rules were skipped" % (started or "?"), "Simplify or remove it."))


def _eval_learned_rules():
    """Child side: report each rule as one JSON line, so a timeout keeps the finished rules
    and names the slow one."""
    rules = load_rules()
    _emit_findings(None, 0)
    for r in rules:
        print(json.dumps({"start": r.get("id", "?")}), flush=True)
        n = len(FINDINGS)
        _eval_one_rule(r)
        _emit_findings(r.get("id", "?"), n)


def _emit_findings(rid, n):
    print(json.dumps({"done": rid, "findings": FINDINGS[n:]}), flush=True)


def _eval_one_rule(r):
    for r in [r]:
        rid = r.get("id", "?")
        try:
            kind = r.get("kind")
            sev = r.get("sev", "review")
            if sev not in ("auto", "review") or kind != "value_equals":
                sev = "review"        # only value_equals can be fixed in place
            rel = r.get("note")
            if kind not in ("require_in_note", "forbid_in_note", "value_equals") or not isinstance(rel, str) or not rel:
                add("learned", "review", "(rules)", "rule [%s] skipped: unknown kind %r or missing note" % (rid, kind),
                    card=("rule %s was skipped: unknown kind or no note" % rid, "Fix it in learned_rules.json."))
                continue
            try:
                text = read(rel)
            except Exception:
                add("learned", "review", rel, "rule [%s]: note not found" % rid,
                    card=("rule %s can't run: its note is missing" % rid, "Fix it in learned_rules.json."))
                continue
            why = (" — " + re.sub(r"\s+", " ", str(r["why"]))) if r.get("why") else ""
            if _risky_regex(r.get("pattern", "")) or _risky_regex(r.get("anchor", "")):
                add("learned", "review", rel, "rule [%s] skipped: its regex has a nested quantifier (could hang the audit) — rewrite it" % rid,
                    card=("rule %s was skipped: its regex could hang the audit" % rid, "Rewrite that rule."))
                continue
            if kind == "require_in_note" and r["must"] not in text:
                add("learned", sev, rel, "[%s] missing required text %r%s" % (rid, r["must"], why),
                    card=("is missing %s" % _card_quote(r["must"], 200), _card_text(r.get("why") or "Rule %s." % rid, 160)))
            elif kind == "forbid_in_note":
                m = re.search(r["pattern"], text)
                if m:
                    add("learned", sev, rel, "[%s] forbidden pattern present: %r%s" % (rid, m.group(0)[:60], why),
                        card=("contains %s, which rule %s forbids" % (_card_quote(m.group(0)[:60]), rid), _card_text(r.get("why") or "Remove it.", 160)))
            elif kind == "value_equals":
                if _is_secret_key(r["truth_path"]):
                    add("learned", "review", rel, "rule [%s] skipped: truth_path %r looks like a credential (never resolved or printed)" % (rid, r["truth_path"]),
                        card=("rule %s was skipped: it points at a credential" % rid, "Remove that rule."))
                    continue
                truth = _resolve_truth(r["truth_source"], r["truth_path"])
                ms = list(re.finditer(r["anchor"], text))
                m = ms[0] if ms else None
                if truth is not None and ms:
                    m = next((x for x in ms if x.group(1) != truth), None)   # every match must agree
                    if m is None:
                        continue
                if truth is None or not m:
                    add("learned", "review", rel, "rule [%s] not verified: %s" % (rid, "truth_path %r not found in %s" % (r["truth_path"], r["truth_source"])
                                                                             if truth is None else "anchor not found in the note"),
                        card=("rule %s couldn't be checked: %s" % (rid, "the live value wasn't found" if truth is None else
                                                              "its line isn't in the note"), "Fix it in learned_rules.json."))
                elif m.group(1) != truth:
                    inside = m.start(0) <= m.start(1) <= m.end(1) <= m.end(0)
                    new = None
                    if sev == "auto" and m.group(1).strip() and len(ms) == 1 and inside:
                        s, e = m.start(1) - m.start(0), m.end(1) - m.start(0)
                        old = m.group(0)
                        new = old[:s] + truth + old[e:]
                        # The edit must read back as the truth through the SAME anchor (a lookahead
                        # or a greedy group could otherwise splice text in every week).
                        after = text.replace(old, new, 1)
                        ma = list(re.finditer(r["anchor"], after))
                        if len(ma) != 1 or ma[0].group(1) != truth:
                            new = None
                    if new is not None:
                        add("learned", "auto", rel, "[%s] %s = '%s' (actual '%s')%s" % (rid, r["truth_path"], m.group(1), truth, why), (rel, old, new),
                            card=("%s %s → %s" % (r["truth_path"], _card_quote(m.group(1)), _card_quote(truth)), ""))
                    else:
                        add("learned", "review", rel, "[%s] %s note='%s' actual='%s'%s%s" % (rid, r["truth_path"], m.group(1), truth, why,
                            " (anchor matched %d times — not auto-fixed)" % len(ms) if len(ms) > 1 else ""),
                            card=("%s says %s, it is %s" % (r["truth_path"], _card_quote(m.group(1)), _card_quote(truth)), "Edit that note."))
        except Exception as e:
            add("learned", "review", "(rules)", "rule [%s] raised %s: %s" % (rid, type(e).__name__, e),
                card=("rule %s crashed" % rid, "Fix it in learned_rules.json."))


CHECKS = [check_models, check_curator, check_crons, check_job_refs, check_orphaned_output, check_skills,
          check_new_skills, check_moc_grouping, check_moc_listing, check_vip, check_env_keys, check_ids,
          check_wikilinks, check_archive, check_learned_rules]


# ---------- run / report / post ----------
def run_checks():
    for c in CHECKS:
        try:
            c()
        except Exception as e:  # a broken check must never break the whole audit
            add(c.__name__, "review", "(audit)", "%s raised %s: %s — that check did not run" % (c.__name__, type(e).__name__, e))


def do_fix():
    for f in FINDINGS:
        if f["sev"] != "auto" or not (f["fix"] or f["action"]):
            continue
        try:
            ok, err = _quarantine(f["action"]) if f["action"] else apply_fix(*f["fix"])
        except Exception as e:   # one bad fix must not abort the rest (or the report)
            ok, err = False, "%s: %s" % (type(e).__name__, e)
        if ok:
            f["applied"] = True
            if f["action"]:
                f["detail"] += " — moved to scripts/.vault_audit_orphans/%s/" % TS
        else:
            f["sev"] = "review"
            f["detail"] += " [auto-fix skipped: %s]" % err


MAX_ROUNDS = 3
DONE = []        # fixes applied this run (kept across re-checks, and shown even if a later step crashes)


def _reset():
    del FINDINGS[:], _JOBS[:]
    _WARNED.clear()
    _NOTES.clear()
    _TITLES.clear()


def fix_until_stable():
    """--fix: apply, look again, apply whatever the first round unlocked (a new note then needs a MOC
    line), and never report a fix as done twice: one that did not hold is left for review."""
    del DONE[:]
    tried = {}
    for rnd in range(MAX_ROUNDS + 1):
        _reset()
        run_checks()
        keys = {}
        for f in FINDINGS:
            key = (f["check"], f["target"], f["detail"], f.get("at"))
            if f["sev"] == "auto" and key in tried:
                f["sev"], f["detail"] = "review", "%s [%s]" % (f["detail"], tried[key])
            elif f["sev"] == "auto":
                keys[id(f)] = key
        if rnd == MAX_ROUNDS or not keys:
            break
        do_fix()
        for f in FINDINGS:
            key = keys.get(id(f))
            if not key:
                continue
            if f["applied"]:
                DONE.append(f)
                tried[key] = "auto-fix did not hold"
            else:
                tried[key] = f["detail"][len(key[2]):].strip(" []")
    _merge_done()


def _merge_done():
    FINDINGS[:] = DONE + [f for f in FINDINGS if not f["applied"]]


def _fid(f):
    # Mask only free-standing numbers (counts, versions); digits inside ids like `177415f08261`
    # are kept, so two different job ids can't collapse into one recurrence id.
    base = "%s|%s|%s" % (f["check"], f["target"], re.sub(r"(?<![0-9A-Za-z])\d+(?![0-9A-Za-z])", "#", f["detail"])[:120])
    return hashlib.sha1(base.encode("utf-8", "backslashreplace")).hexdigest()[:10]


def _load_state():
    """The run history, or [] — a malformed file is backed up and reported, not silently wiped."""
    try:
        data = json.load(open(STATE_FILE, encoding="utf-8"))
        hist = data.get("runs") if isinstance(data, dict) else None
        if isinstance(hist, list) and all(isinstance(r, dict) and isinstance(r.get("ids", []), list) for r in hist):
            return hist
        raise ValueError("unexpected shape")
    except FileNotFoundError:
        return []
    except Exception as e:
        try:
            shutil.copy(STATE_FILE, STATE_FILE + ".bak-" + TS)
            kept = "old file kept as .vault_audit_state.json.bak-%s" % TS
        except OSError:
            kept = "old file could NOT be backed up"
        add("state", "review", "(audit)", "recurrence state was unreadable (%s) — started fresh; %s" % (type(e).__name__, kept))
        return []


def annotate_recurrence_and_log():
    """Tag review findings that keep recurring (candidates to codify) and log this run.
    Recurrence counts distinct audit DAYS, so a burst of on-demand runs can't fake a pattern."""
    hist = _load_state()
    review = [f for f in FINDINGS if f["sev"] == "review"]
    today = datetime.datetime.now().strftime("%Y-%m-%d")
    days = []
    for run in reversed(hist):
        d = str(run.get("date", ""))[:10]
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", d) and d < today and d not in days:
            days.append(d)
    days = days[:RECUR_WINDOW - 1]
    ids_now = []
    for f in review:
        fid = _fid(f)
        ids_now.append(fid)
        seen = 1 + len({str(run.get("date", ""))[:10] for run in hist
                        if str(run.get("date", ""))[:10] in days and fid in run.get("ids", [])})
        if seen >= RECUR_THRESHOLD:
            f["detail"] += "  \U0001F4CC seen on %d of the last %d audit days" % (seen, len(days) + 1)
    hist.append({"date": datetime.datetime.now().strftime("%Y-%m-%d %H:%M"), "ids": ids_now})
    try:
        schedules = _seen_schedules()
        for c in gt_crons() or []:
            had = [e for e in schedules.get(c["id"], []) if e != c["expr"]]
            schedules[c["id"]] = (had + [c["expr"]] if c["expr"] else had)[-6:]
        _atomic_write(STATE_FILE, json.dumps({"runs": hist[-30:], "schedules": schedules}, indent=2))
    except Exception:
        pass


def add_rule(js):
    """Validate and append a learned drift rule to learned_rules.json (with backup)."""
    try:
        r = json.loads(js)
    except Exception as e:
        sys.stderr.write("invalid JSON: %s\n" % e)
        return 2
    if not isinstance(r, dict):
        sys.stderr.write("a rule must be a JSON object\n")
        return 2
    req = {"value_equals": ["id", "kind", "note", "anchor", "truth_source", "truth_path"],
           "require_in_note": ["id", "kind", "note", "must"],
           "forbid_in_note": ["id", "kind", "note", "pattern"]}
    k = r.get("kind")
    if k not in req:
        sys.stderr.write("unknown kind %r; use one of %s\n" % (k, list(req)))
        return 2
    missing = [f for f in req[k] if f not in r]
    if missing:
        sys.stderr.write("missing fields for %s: %s\n" % (k, missing))
        return 2
    bad = [f for f in req[k] + ["why"] if f in r and not isinstance(r[f], str)]
    if bad or any("\n" in str(r.get(f, "")) for f in ("id", "why", "note")):
        sys.stderr.write("fields must be single-line strings: %s\n" % (bad or "id/why/note"))
        return 2
    for fld in ("pattern", "anchor"):
        if fld in r:
            try:
                re.compile(r[fld])
            except Exception as e:
                sys.stderr.write("bad regex in %s: %s\n" % (fld, e))
                return 2
            if _risky_regex(r[fld]):
                sys.stderr.write("regex in %s has a nested quantifier (catastrophic backtracking risk) — rewrite it\n" % fld)
                return 2
    if k == "value_equals" and re.compile(r["anchor"]).groups < 1:
        sys.stderr.write("value_equals anchor must have a capture group for the claimed value\n")
        return 2
    if k == "value_equals" and r.get("truth_source") not in ("config", "profile", "env"):
        sys.stderr.write("truth_source must be one of config|profile|env\n")
        return 2
    if k == "value_equals" and _is_secret_key(r.get("truth_path")):
        sys.stderr.write("refusing a rule on a secret-looking key (%s) — values would leak into the report\n" % r.get("truth_path"))
        return 2
    if r.get("sev", "review") not in ("auto", "review"):
        sys.stderr.write("sev must be 'auto' or 'review'\n")
        return 2
    if k != "value_equals" and r.get("sev") == "auto":
        sys.stderr.write("only value_equals rules can be sev=auto (the others have nothing to fix in place)\n")
        return 2
    if not _vault_path(r["note"]):
        sys.stderr.write("note path must be inside the vault\n")
        return 2
    rules, err = _read_rules()
    if rules is None:
        sys.stderr.write("learned_rules.json is unreadable (%s) — fix or move it first; refusing to overwrite it\n" % err)
        return 2
    if any(x.get("id") == r["id"] for x in rules):
        sys.stderr.write("rule id %r already exists\n" % r["id"])
        return 2
    r.setdefault("sev", "review")
    r.setdefault("added", datetime.datetime.now().strftime("%Y-%m-%d"))
    rules.append(r)
    if os.path.exists(RULES_FILE):
        shutil.copy2(RULES_FILE, RULES_FILE + ".bak-" + TS)
    _atomic_write(RULES_FILE, json.dumps({"rules": rules}, indent=2))
    print("added rule '%s' (%s, sev=%s). Total rules: %d" % (r["id"], k, r.get("sev"), len(rules)))
    return 0


def _line(f):
    s = "- %s — %s" % (os.path.basename(f["target"]), re.sub(r"\s+", " ", f["detail"]).strip())
    return s.encode("utf-8", "backslashreplace").decode("utf-8")   # a non-UTF-8 filename can't crash print()


def build_report(fix_mode):
    applied = [f for f in FINDINGS if f["applied"]]
    fixable = [f for f in FINDINGS if f["sev"] == "auto" and not f["applied"]]
    review = [f for f in FINDINGS if not f["applied"] and f["sev"] != "auto"]
    date = datetime.datetime.now().strftime("%d-%b-%Y")
    L = ["\U0001FA7A **Vault Audit** — %s" % date]
    if applied:
        L.append("\n✅ **Auto-fixed (%d):**" % len(applied))
        L += [_line(f) for f in applied]
    if fixable:
        L.append("\n\U0001F527 **Fixable drift (%d, run with --fix):**" % len(fixable))
        L += [_line(f) for f in fixable]
    if review:
        L.append("\n⚠️ **Review (%d):**" % len(review))
        L += [_line(f) for f in review]
    if not (applied or fixable or review):
        L.append("\n✓ Vault in sync — %d checks passed, 0 issues." % len(CHECKS))
    else:
        L.append("\n_(%d checks · %d fixed · %d fixable · %d to review)_" % (len(CHECKS), len(applied), len(fixable), len(review)))
    return "\n".join(L), bool(applied or fixable or review)


# ---------- the Discord card ----------
# Discord gets a verdict, what needs a person, then one row per note in plain words. The saved run output
# keeps the full report above, so the card may shorten; it never drops something a person has to act on.
_CARD_PLACES = {"system": "Run logs", "vault": "Vault", "(audit)": "Audit", "(rules)": "Audit rules"}
_CARD_PER_ROW = 4           # changes shown on one note's row, and names listed in one merged change
_CARD_GROUPS = {"added": ("added job", "added %d jobs"), "retired": ("retired job", "retired %d jobs"),
                "linked": ("added", "added"), "unlinked": ("removed broken link", "removed %d broken links"),
                "vip": ("added VIP", "added %d VIPs"), "archived": ("listed as archived", "listed as archived"),
                "logs": ("set aside logs of a removed job", "set aside logs of %d removed jobs")}
_LEFT_IT = "I didn't change it. If that line is about today's schedule, edit it."


def _card_cut(s, limit):
    s = re.sub(r"\s+", " ", s).strip()
    return s if len(s) <= limit else s[:limit - 1].rstrip() + "…"


def _card_text(s, limit=60):
    """A name or remark from a note or job, without formatting that could run on when cut short."""
    return _card_cut(str(s).replace("**", "").replace("[PAUSED]", "").replace("`", ""), limit)


def _card_quote(s, limit=80):
    """A value that must be shown exactly, as a code span (a longer fence if it has backticks of its own)."""
    s = _card_cut(str(s), limit)
    fence = "`" * (max(map(len, re.findall(r"`+", s)), default=0) + 1)
    pad = " " if "`" in s else ""
    return fence + pad + s + pad + fence


def _card_label(jid, label):
    """A job's name as a finding quotes it, or its id when it has none."""
    return "`%s`" % jid if label in ("None", "?", "") else _card_text(label)


def _card_when(tag):
    """The days and time a reference tag words, without its expr and punctuation."""
    return _card_text(re.sub(r"`[^`]*`|\bcron\b|[()]", " ", tag)).strip(" ,;-–—")


def _card_cell(cell, expr):
    now = "" if expr == "None" else " and the job is `%s`" % expr
    return "The cell reads “%s”%s. Check that cell." % (_card_text(cell), now)


def _say(text, hint=""):
    return None, text, hint


def _merge(group, item):
    return group, item, ""


def _card_row(g, job, of):
    """The changes to one Routines row, which arrive joined in a single finding."""
    jid, notes = g
    parts = []
    m = re.search(r"schedule time (\d\d:\d\d) -> (\d\d:\d\d)", notes)
    if m:
        parts.append("%s → %s" % m.groups())
    elif re.match(r"schedule (?:expr|rewritten)", notes):
        parts.append("schedule updated")
    m = re.search(r"(?:^|; )script [\w.-]+ -> ([\w.-]+)", notes)
    if m:
        parts.append("script → `%s`" % m.group(1))
    if "add [PAUSED] marker (paused" in notes:
        parts.append("paused")
    if "remove [PAUSED] marker (active" in notes:
        parts.append("resumed")
    return _say("%s %s" % (job(jid), ", ".join(parts) or "row updated"))


def _card_refs(g, job, of):
    """The edits to job references on one line of another note."""
    parts = []
    for m in re.finditer(r"marked `(\w+)` as a retired job|`(\w+)` is a job again|"
                         r"`(\w+)` schedule updated: '(.*?)' -> '(.*?)'(?=; |$)", g[0]):
        if m.group(1):
            parts.append("marked removed job `%s`" % m.group(1))
        elif m.group(2):
            parts.append("%s is a job again" % job(m.group(2)))
        else:
            old, new = _card_when(m.group(4)), _card_when(m.group(5))
            ot, nt = _hm_tokens(old), _hm_tokens(new)
            if len(ot) == len(nt) == 1 and re.sub(r"\d{1,2}:\d{2}", "", old) == re.sub(r"\d{1,2}:\d{2}", "", new):
                old, new = "%02d:%02d" % ot[0], "%02d:%02d" % nt[0]          # same days: the times say it
            moved = old != new and ot and nt
            parts.append("%s %s" % (job(m.group(3)), "%s → %s" % (old, new) if moved else "schedule updated"))
    return _say(", ".join(parts) or "job reference updated")


def _card_logs(g, job, of):
    m = re.match(r'"(.*)", last run ', g[1])
    return _merge("logs", _card_text(m.group(1)) if m else g[0])


def _card_for(job_name, of):
    """" for <job>" unless the row is already named after the job."""
    return " for %s" % job_name if of(job_name) else ""


_ON_OFF = {"true": "on", "false": "off"}

# (check, detail pattern, make) — make(groups, job, of) -> (merge group, phrase, what to do).
# job(id) is the job's name; of(name) is "name " unless the row is already titled that.
# A detail that matches nothing is shown as it is, so a new finding is never silently lost.
_CARD = [
    ("config", r"config\.yaml is present but unreadable", lambda g, job, of: _say(
        "can't be read, so the model and curator checks were skipped", "Fix that file.")),
    ("models", r"(.+?): note says '(.*)', actual '(.*)'$", lambda g, job, of: _say("%s model %s → %s" % g)),
    ("models", r"could not find the `(\w+)` model line .*\(actual '(.*)'\)$", lambda g, job, of: _say(
        "no `%s` model line found, so it wasn't checked" % g[0], "The live model is %s." % _card_text(g[1]))),
    ("models", r"the `pro` line names '(.*)' but also '(.*)' — not changed$", lambda g, job, of: _say(
        "`pro` line names both %s and %s" % (_card_text(g[0]), _card_text(g[1])), "I can't tell which to keep. Edit that line.")),
    ("models", r"the `(\w+)` line names several models and none is '(.*)'$", lambda g, job, of: _say(
        "`%s` line doesn't name the live model %s" % (g[0], _card_text(g[1])), "Edit that line.")),
    ("curator", r"curator\.enabled is (true|false) in config\.yaml but this note says (true|false)", lambda g, job, of: _say(
        "says curator is %s, the config has it %s" % (_ON_OFF[g[1]], _ON_OFF[g[0]]),
        "Was that change on purpose? I never rewrite this one.")),
    ("curator", r"curator\.enabled is .*, not a boolean", lambda g, job, of: _say(
        "curator setting isn't true or false, so it wasn't checked", "Fix that setting.")),
    ("curator", r"no `curator\.enabled: <bool>` token found.*\(actual (\w+)\)$", lambda g, job, of: _say(
        "doesn't state the curator setting, so it wasn't checked", "Add %s to it, backticks included." % _card_quote("`curator.enabled: %s`" % g[0]))),
    ("cron", r"`(\w+)` \((.*)\) is no longer in jobs\.json — row moved", lambda g, job, of: _merge("retired", _card_label(g[0], g[1]))),
    ("cron", r"added missing job `(\w+)` \((.*)\) to the Routines table$", lambda g, job, of: _merge("added", _card_label(g[0], g[1]))),
    ("cron", r"job count (\d+) \+ (\d+) paused -> (\d+) active \+ (\d+) paused$", lambda g, job, of: _say(
        ", ".join(["active %s → %s" % (g[0], g[2])] * (g[0] != g[2]) + ["paused %s → %s" % (g[1], g[3])] * (g[1] != g[3]))
        or "job count tidied")),
    ("cron", r"cron/jobs\.json is missing", lambda g, job, of: _say(
        "can't be read, so the job checks were skipped", "Fix that file.")),
    ("vault", r"could not read `", lambda g, job, of: _say("can't be read, so it wasn't checked", "Check that file.")),
    ("skill-version", r"could not read `", lambda g, job, of: _say("can't be read, so versions weren't checked", "Check that file.")),
    ("vip", r"could not read the VIP roster|could not find the `VIP senders:`|the `VIP senders:` line has no", lambda g, job, of: _say(
        "couldn't read the VIP list, so it wasn't checked", "Check the `VIP senders:` line.")),
    ("env", r"could not read ", lambda g, job, of: _say(
        "can't be read, so keys and channel ids weren't checked", "Check that file.")),
    ("learned", r"learned_rules\.json is unreadable", lambda g, job, of: _say(
        "the rules file can't be read, so its rules were skipped", "Fix learned_rules.json.")),
    ("cron", r"could not find the jobs table", lambda g, job, of: _say(
        "jobs table not found, so the job rows weren't checked", "Restore the ID | Name | Schedule header.")),
    ("cron", r"(\d+) of (\d+) Routines rows have no job", lambda g, job, of: _say(
        "%s of %s job rows match no job, so none were retired" % g, "That looks wrong. Check jobs.json.")),
    ("cron", r"`(.+?)` is in a jobs table that lists no current job", lambda g, job, of: _say(
        "a jobs table with no current job wasn't checked (`%s`)" % _card_text(g[0]))),
    ("cron", r"Routines row `(.+?)` has \d+ cells", lambda g, job, of: _say(
        "the %s row is malformed, so it wasn't checked" % job(g[0]), "Look for a stray | in that row.")),
    ("cron", r"`(.+?)` schedule cell says (\d\d:\d\d); the job runs (\d\d:\d\d)$", lambda g, job, of: _say(
        "%s says %s, job runs **%s**" % (job(g[0]), g[1], g[2]), "I left that cell as written. Edit it.")),
    ("cron", r"`(.+?)` schedule is now `(.*)`; the cell '(.*)' has wording", lambda g, job, of: _say(
        "%s schedule changed" % job(g[0]), _card_cell(g[2], g[1]))),
    ("cron", r"`(.+?)` schedule cell '(.*)' can't be reconciled with jobs\.json `(.*)`$", lambda g, job, of: _say(
        "%s schedule doesn't match the job" % job(g[0]), _card_cell(g[1], g[2]))),
    ("cron", r"`(.+?)` Script column says `(.*)` but the job runs `(.*)`$", lambda g, job, of: _say(
        "%s script says %s, job runs %s" % (job(g[0]), _card_text(g[1]), g[2]), "Edit that cell.")),
    ("cron", r"`(.+?)` is active in jobs\.json but its row still says paused$", lambda g, job, of: _say(
        "%s row says paused, but the job is active" % job(g[0]), "Edit that row.")),
    ("cron", r"job `(.+?)` \((.*)\) is missing from Routines table or listed", lambda g, job, of: _say(
        "%s isn't listed in a form I can use" % _card_label(g[0], g[1]), "Check the jobs table.")),
    ("cron", r"job `(.+?)` \((.*)\) is missing from Routines table and its id", lambda g, job, of: _say(
        "%s can't be added to the jobs table" % _card_label(g[0], g[1]), "Add it by hand.")),
    ("cron", r"`(\w+)` ((?:schedule|script|add \[PAUSED\]|remove \[PAUSED\]) .*)$", _card_row),
    ("cron-ref", r"mentions job `(\w+)`, which is not in jobs\.json", lambda g, job, of: _say(
        "mentions job `%s`, which no longer exists" % g[0], "If it was removed, add `(retired job)` right after the id.")),
    ("cron-ref", r"says `(\w+)` runs at (\d\d:\d\d); jobs\.json fires at (\d\d:\d\d)$", lambda g, job, of: _say(
        "says %s%s, job runs **%s**" % (g[1], _card_for(job(g[0]), of), g[2]), _LEFT_IT)),
    ("cron-ref", r"says `(\w+)` runs `(.*)`; jobs\.json has `(.*)`$", lambda g, job, of: _say(
        "says `%s`%s, job runs `%s`" % (g[1], _card_for(job(g[0]), of), g[2]), _LEFT_IT)),
    ("cron-ref", r"((?:marked `|`\w+` (?:is a job again|schedule updated)).*)$", _card_refs),
    ("cron-output-orphan", r"orphaned cron output dir `(.+?)` \((.*)\) — job no longer", _card_logs),
    ("cron-output-orphan", r"jobs\.json lists no jobs", lambda g, job, of: _say(
        "jobs.json lists no jobs, so no logs were cleaned", "Check the scheduler.")),
    ("cron-output-orphan", r"jobs\.json has job ids in an unexpected format", lambda g, job, of: _say(
        "job ids look wrong, so no logs were cleaned", "Check jobs.json.")),
    ("cron-output-orphan", r"(\d+) of (\d+) cron output dirs have no job", lambda g, job, of: _say(
        "%s of %s log folders match no job, so none were cleaned" % g, "That looks wrong. Check jobs.json.")),
    ("skill-version", r"(\S+) version note=v(\S+) actual=v(\S+)$", lambda g, job, of: _say(
        "%sv%s → v%s" % (of(os.path.basename(g[0])), g[1], g[2]))),
    ("skill-path", r"skills/(\S+) is installed again", lambda g, job, of: _say(
        "%sis installed again" % of(os.path.basename(g[0])))),
    ("skill-path", r"skills/(\S+) moved to skills/(\S+) — path updated$", lambda g, job, of: _say(
        "%s%s" % (of(os.path.basename(g[0])), "is now archived" if g[1].startswith(".archive/") else "path updated"))),
    ("skill-path", r"skills/(\S+) is gone — marked", lambda g, job, of: _say(
        "%smarked as removed" % of(os.path.basename(g[0])))),
    ("skill-path", r"references skills/(\S+) which is not installed", lambda g, job, of: _say(
        "points to skill %s, which isn't installed" % os.path.basename(g[0]), "Check that line.")),
    ("new-skill", r"new note for your skill ", lambda g, job, of: _say("new note")),
    ("new-skill", r"(\d+) skills you built have no note", lambda g, job, of: _say(
        "%s skills have no note; too many at once, so none were created" % g, "Check the skills folder.")),
    ("moc", r"added \[\[(.+)\]\] to the Skills MOC$", lambda g, job, of: _merge("linked", _card_text(g[0]))),
    ("moc", r"regroup by page origin: (.*)$", lambda g, job, of: _say(
        "regrouped %s" % _card_text(", ".join(x.split(" -> ")[0] for x in g[0].split("; ")), 120))),
    ("moc", r"could not locate the 'Built by Ham'", lambda g, job, of: _say(
        "section headings not found, so grouping wasn't checked", "Restore the two headings.")),
    ("moc", r"(\d+) skill notes are not linked here", lambda g, job, of: _say(
        "%s skill notes aren't linked; too many to add at once" % g, "Check that page.")),
    ("vip", r"added VIP sender (\S+) from the skill$", lambda g, job, of: _merge("vip", g[0])),
    ("vip", r"VIP sender (\S+) is in the skill but not", lambda g, job, of: _say(
        "VIP %s is missing from the list" % g[0], "Add it by hand.")),
    ("vip", r"family email (\S+) in vault is not in the skill", lambda g, job, of: _say(
        "family email %s isn't protected from auto-filing" % g[0], "Ask Hermes to add it to the email triage VIPs.")),
    ("env", r"`(\w+)` is not a key in \.env — marked", lambda g, job, of: _say("marked `%s` as gone from .env" % g[0])),
    ("env", r"`(\w+)` is in \.env again", lambda g, job, of: _say("`%s` is back in .env" % g[0])),
    ("env", r"API Reference names `(\w+)` but", lambda g, job, of: _say(
        "names `%s`, which isn't in .env" % g[0], "Check that line.")),
    ("ids", r"home channel is now \d+ — updated", lambda g, job, of: _say("home channel updated")),
    ("ids", r"DISCORD_HOME_CHANNEL is not a channel id", lambda g, job, of: _say(
        "home channel setting isn't a channel id, so ids weren't checked", "Fix it in .env.")),
    ("ids", r"DISCORD_HOME_CHANNEL=(\d+) not found in note", lambda g, job, of: _say(
        "doesn't list the home channel `%s`" % g[0], "Add it, or check which channel the note names.")),
    ("links", r"dangling wikilink \[\[(.*)\]\] — pointed at \[\[(.*)\]\]$", lambda g, job, of: _say(
        "link %s → %s" % (_card_text(g[0]), _card_text(g[1])))),
    ("links", r"dangling wikilink \[\[(.*)\]\] — made plain text$", lambda g, job, of: _merge("unlinked", _card_text(g[0]))),
    ("links", r"dangling wikilink \[\[(.*)\]\]$", lambda g, job, of: _say(
        "broken link to %s" % _card_text(g[0]), "Fix or remove it.")),
    ("links", r"part of the vault can't be listed", lambda g, job, of: _say(
        "part of it can't be read, so links weren't checked", "Check the folder permissions.")),
    ("archive", r"listed archived skill '(.+)'$", lambda g, job, of: _merge("archived", g[0])),
    ("archive", r"'(.+)' is no longer in skills/\.archive/", lambda g, job, of: _say("%s is no longer archived" % g[0])),
    ("archive", r"no '## Archived' section", lambda g, job, of: _say(
        "no Archived section, so that list wasn't checked", "Add the heading back.")),
    ("archive", r"archived skill '(.+)' not listed", lambda g, job, of: _say(
        "archived skill %s isn't listed" % g[0], "Add it by hand.")),
    ("archive", r"MOC Archived section lists '(.+)' but", lambda g, job, of: _say(
        "lists %s as archived, but it isn't in the archive" % g[0], "Check that line.")),
    ("state", r"recurrence state was unreadable", lambda g, job, of: _say("its run history was unreadable, so it started fresh")),
    ("prune", r"could not list", lambda g, job, of: _say("old set-aside logs weren't cleared out")),
]


def _card_strip(detail):
    """(detail without the run's suffixes, recurrence note, did an auto-fix fail)."""
    seen = ""
    m = re.search(r"\s+\U0001F4CC seen on (\d+) of the last (\d+) audit days$", detail)
    if m:
        seen, detail = "📌 Flagged on %s of the last %s audit days." % m.groups(), detail[:m.start()]
    bare = re.sub(r"\s\[auto-fix .*\]$", "", detail, flags=re.S)
    failed = bare != detail
    return re.sub(r" — moved to scripts/\.vault_audit_orphans/[^/]+/$", "", bare), seen, failed


def _card_item(check, detail, job, of, card=None):
    if card:
        return _say(*card)
    if check.startswith("check_"):
        return _say("the %s check crashed and didn't run" % check[6:].replace("_", " "), "Details are in the run file on the Pi.")
    for name, pattern, make in _CARD:
        m = name == check and re.match(pattern, detail, re.S)
        if m:
            return make(m.groups(), job, of)
    return _say(_card_text(detail, 200))


def _card_place(target):
    """The note's name; a SKILL.md is named after its skill."""
    parts = target.split("/")
    name = parts[-2] if parts[-1] == "SKILL.md" and len(parts) > 1 else parts[-1]
    return _CARD_PLACES.get(target) or _card_text(re.sub(r"\.md$", "", name))


def _card_merged(group, items):
    one, many = _CARD_GROUPS[group]
    times = collections.Counter(items)          # keeps first-seen order; a repeated name is shown "×2"
    names = list(times)[:_CARD_PER_ROW]
    more = len(items) - sum(times[n] for n in names)
    shown = ", ".join(n if times[n] == 1 else "%s ×%d" % (n, times[n]) for n in names) + (" +%d more" % more if more else "")
    lead = one if len(items) == 1 else many.replace("%d", str(len(items)))
    return "%s: %s" % (lead, shown)


def build_digest():
    """The Discord card for the current findings."""
    names = {c["id"]: c["name"] for c in gt_crons() or [] if c["name"]}
    job = lambda jid: _card_text(names[jid]) if jid in names else "`%s`" % _card_text(jid)
    todo, fixed, waiting, count = [], {}, {}, 0
    for f in FINDINGS:
        target = f["target"]
        place = _card_place(target)
        of = lambda name, place=place: "" if _norm(name) == _norm(place) else name + " "
        detail, seen, failed = _card_strip(f["detail"])
        group, text, hint = _card_item(f["check"], detail, job, of, f.get("card"))
        if not f["applied"] and f["sev"] != "auto":
            text = _card_merged(group, [text]) if group else text
            if failed:
                text, hint = "couldn't apply: %s" % text, "The automatic fix didn't work."
            count += 1
            todo.append("👉 **%s** · %s" % (place, text))
            if hint or seen:
                todo.append("↳ %s" % " ".join(x for x in (hint, seen) if x))
            continue
        row = (fixed if f["applied"] else waiting).setdefault(target, [place, {}])[1]
        if group:
            row.setdefault(group, []).append(text)
        else:                            # a tuple key can't collide with a group name. A repeat among Routines rows
            row[(text,)] = row.get((text,), 0) + 1 if f["check"] == "cron" else 1     # is another job of that name

    def rows(found, prefix=""):
        for place, chunks in sorted(found.values(), key=lambda v: v[0] == "Routines"):      # skill notes first
            parts = [_card_merged(k, v) if isinstance(k, str) else k[0] + " ×%d" % v * (v > 1) for k, v in chunks.items()]
            more = len(parts) - _CARD_PER_ROW
            yield "%s**%s** · %s" % (prefix, place, " · ".join(parts[:_CARD_PER_ROW] + ["+%d more" % more] * (more > 0)))

    left = sum(1 for f in FINDINGS if f["sev"] == "auto" and not f["applied"])
    if count:
        head = "## 🟠 Vault · %d thing%s for you" % (count, "" if count == 1 else "s")
    elif left:
        head = "## 🟠 Vault · %d not fixed yet" % left
    else:
        head = "## 🟢 Vault up to date · nothing for you"
    body = todo + list(rows(fixed)) + list(rows(waiting, "🔧 not fixed yet · "))
    return "\n".join([head] + (body or ["✓ %d checks passed" % len(CHECKS)]))


def _card(report):
    """The card, or the full report if drawing it fails: a formatting bug must not cost the post."""
    try:
        card = build_digest()
    except Exception as e:
        sys.stderr.write("[vault-audit] card failed (%s) — posting the full report\n" % type(e).__name__)
        card = report
    return card.encode("utf-8", "backslashreplace").decode("utf-8")   # a non-UTF-8 name can't crash the post


DISCORD_LIMIT = 1900          # UTF-16 units per message (Discord's hard cap is 2000)
DELIVERY_BUDGET = 240.0       # seconds for the whole post, well inside the 600 s cron watchdog


def _u16(s):
    return len(s.encode("utf-16-le")) // 2


def _retry_after(e):
    """Seconds to wait after a 429, from the JSON body or the Retry-After header (finite, >= 0)."""
    ra = None
    try:
        ra = json.loads(e.read().decode()).get("retry_after")
    except Exception:
        pass
    if ra is None:
        try:
            ra = e.headers.get("Retry-After", 1)
        except Exception:
            ra = 1
    try:
        ra = float(ra)
    except (TypeError, ValueError):
        return 1.0
    return ra if math.isfinite(ra) and ra >= 0 else 1.0


def _post_chunk(url, token, chunk, nonce, deadline, attempts=4):
    """POST one chunk; retry on 429 (honoring retry_after), 5xx and network errors with
    bounded backoff, inside `deadline`. Every attempt carries the same `nonce` with
    enforce_nonce, so Discord returns the already-created message instead of posting a
    duplicate when a retry follows a timeout. Returns True only on a 2xx; a 4xx is permanent."""
    body = json.dumps({"content": chunk, "allowed_mentions": {"parse": []}, "flags": 4,
                       "nonce": nonce, "enforce_nonce": True}).encode()
    for attempt in range(attempts):
        if time.monotonic() >= deadline:
            break
        req = urllib.request.Request(
            url, data=body,
            headers={"Authorization": "Bot %s" % token, "Content-Type": "application/json",
                     "User-Agent": "DiscordBot (hermes-agent/1.0)"})
        wait = 1.5 * (attempt + 1)
        try:
            urllib.request.urlopen(req, timeout=max(1.0, min(30.0, deadline - time.monotonic())))
            return True
        except urllib.error.HTTPError as e:
            if e.code == 429:
                wait = min(_retry_after(e), 10) + 0.25
            elif not 500 <= e.code < 600:
                sys.stderr.write("discord post failed: HTTP %s (permanent, not retrying)\n" % e.code)
                return False
        except Exception as e:
            sys.stderr.write("discord post error: %s\n" % type(e).__name__)   # never str(e): it can echo request headers
        if attempt + 1 < attempts and time.monotonic() + wait < deadline:
            time.sleep(wait)
        elif attempt + 1 < attempts:
            break
    sys.stderr.write("discord post failed after retries / delivery budget\n")
    return False


def post_discord(channel, content):
    """Self-post the report. Returns True only if EVERY chunk was delivered, so the
    caller can fall back (print to stdout) when delivery fails — critical on the
    deliver:local cron, where the scheduler pushes no failure alert of its own."""
    token = gt_env_value("DISCORD_BOT_TOKEN")
    if not token:
        sys.stderr.write("no DISCORD_BOT_TOKEN; cannot post\n")
        return False
    url = "https://discord.com/api/v10/channels/%s/messages" % channel
    chunks = _split(content, DISCORD_LIMIT - 20)
    if len(chunks) > 1:
        chunks = ["%s\n_(part %d/%d)_" % (c.rstrip("\n"), i + 1, len(chunks)) for i, c in enumerate(chunks)]
    deadline = time.monotonic() + DELIVERY_BUDGET
    for i, chunk in enumerate(chunks):
        nonce = hashlib.sha1(("%s|%s|%d|%s" % (channel, TS, i, chunk)).encode()).hexdigest()[:24]
        if not _post_chunk(url, token, chunk, nonce, deadline):
            sys.stderr.write("[vault-audit] delivered %d of %d message(s)\n" % (i, len(chunks)))
            return False
        time.sleep(0.4)
    return True


def _split(text, limit):
    """Split into chunks of <= limit UTF-16 units (Discord counts UTF-16, so emoji count
    double). Hard-splits any single line longer than the limit — without cutting a
    character in half — and never emits an empty chunk."""
    out, cur = [], ""
    for line in text.split("\n"):
        while _u16(line) >= limit:              # hard-split an over-long single line (>= leaves room for the "\n")
            if cur:
                out.append(cur)
                cur = ""
            piece, n = "", 0
            for ch in line:
                w = 2 if ord(ch) > 0xFFFF else 1
                if n + w > limit - 1:
                    break
                piece, n = piece + ch, n + w
            out.append(piece)
            line = line[len(piece):]
        if cur and _u16(cur) + _u16(line) + 1 > limit:
            out.append(cur)
            cur = ""
        cur += (line + "\n")
    if cur.strip():
        out.append(cur)
    return [c for c in out if c.strip()]


def _channel_arg(s):
    """Accept a channel/thread id, `<#id>` or `discord:id`; None if it isn't a snowflake."""
    s = re.sub(r"^discord:", "", str(s or "").strip())
    m = re.fullmatch(r"<#(\d+)>|(\d+)", s)
    cid = m and (m.group(1) or m.group(2))
    return cid if cid and cid.isascii() and 17 <= len(cid) <= 20 else None


def main(argv=None):
    ap = argparse.ArgumentParser(description="Audit the Hermes Obsidian vault for drift.")
    ap.add_argument("--fix", action="store_true", help="apply auto-fixable drift in place (with backups)")
    ap.add_argument("--post", metavar="CHANNEL", help="self-post a short card to this Discord channel id (only if findings)")
    ap.add_argument("--post-home", action="store_true", help="self-post to DISCORD_HOME_CHANNEL")
    ap.add_argument("--quiet", action="store_true", help="suppress stdout unless delivery fails")
    ap.add_argument("--learn-rule", metavar="JSON", help="append a learned drift rule (JSON) and exit")
    ap.add_argument("--list-rules", action="store_true", help="print the learned rules and exit")
    ap.add_argument("--_eval-learned", dest="eval_learned", action="store_true", help=argparse.SUPPRESS)
    args = ap.parse_args(argv)

    if args.eval_learned:      # internal: the time-boxed child of check_learned_rules
        _eval_learned_rules()
        return 0
    if args.list_rules:
        rules, err = _read_rules()
        if rules is None:
            sys.stderr.write("learned_rules.json is unreadable (%s)\n" % err)
            return 2
        print(json.dumps(rules, indent=2))
        return 0
    if args.learn_rule:
        return add_rule(args.learn_rule)
    channel = None
    if args.post is not None:
        channel = _channel_arg(args.post)
        if not channel:
            sys.stderr.write("--post needs a Discord channel/thread id (17-20 digits), got %r\n" % args.post)
            return 2

    del DONE[:]
    try:
        if args.fix:
            fix_until_stable()
            _prune_backups()
        else:
            run_checks()
        annotate_recurrence_and_log()
        report, has_findings = build_report(args.fix)
    except Exception:
        # Last-resort guard: whatever was already applied must still be visible in the saved output.
        print("[vault-audit] internal error — run did not complete:\n" + traceback.format_exc(), flush=True)
        try:
            _merge_done()
            print(build_report(args.fix)[0], flush=True)
        except Exception:
            pass
        return 4

    if not args.quiet:
        print(report, flush=True)
    if args.post_home and not channel:
        channel = _channel_arg(gt_env_value("DISCORD_HOME_CHANNEL"))
        if not channel and has_findings:
            sys.stderr.write("[vault-audit] --post-home but DISCORD_HOME_CHANNEL is missing/invalid in .env\n")
            if args.quiet:
                print(report, flush=True)
            return 3
    post_failed = False
    if channel and has_findings and not post_discord(channel, _card(report)):
        post_failed = True
        sys.stderr.write("[vault-audit] Discord delivery FAILED — the report above was not (fully) delivered\n")
        if args.quiet:   # deliver:local fallback: ensure the saved job-output isn't empty
            print(report, flush=True)

    # 3 = a requested post failed (the only real failure of a completed run); 1 = something is
    # unresolved (unfixed drift or review items) — the cron wrapper maps 1 to 0, so a routine
    # week with review items doesn't read as a failed job.
    if post_failed:
        return 3
    return 1 if any(not f["applied"] for f in FINDINGS) else 0


if __name__ == "__main__":
    sys.exit(main())
