#!/usr/bin/env python3
"""Did Ham's own update to a job cause the odd result? Asked before an output-shape or speed
finding is raised, so a deliberate change isn't reported as upgrade breakage.

The evidence is the skills git repo on the Pi: every push from the Mac and every live edit by the
Hermes agent lands there, and its reflog says what the Pi had at any moment. So the code behind the
last normal run can be compared with the code behind the odd one. Only repo-tracked code counts,
so nothing the Hermes upgrade itself rewrites can excuse itself. Stdlib + git, no LLM.
"""
from __future__ import annotations

import ast
import os
import re
import subprocess
import time

CODE_SUFFIXES = (".py", ".sh", ".json", ".yaml", ".yml", ".toml")
PROOF_LEN = 10       # shorter fixed text matches by chance too easily to prove anything
FALLBACK_LEN = 6
_SPLIT = re.compile(r"%(?:\(\w+\))?[-+ #0-9.*]*[sdifrxXeEgG%]|\{[^{}\n]*\}|\$\{?\w+\}?|\n")
_SKILL_PATH = re.compile(r"\bskills/([\w.-]+(?:/[\w.-]+)*)")
_SKILL_PARTS = re.compile(r"""['"]skills['"]((?:\s*[,/]\s*['"][\w.-]+['"])+)""")
_VERSION = re.compile(r"^([\w.-]+) (\d+(?:\.\d+)+)\b")
_DEGRADED = re.compile(r"(?i)⚠|\bskipped:|\b(unavailable|unable to|could ?n[o'’]t|cannot|can['’]t|did ?n[o'’]t|has ?n[o'’]t"
                       r"|fail(?:ed|s|ure)?|error|no (?:\w+ )?(?:data|reading)|not available|not enough|not finished|not sent"
                       r"|not posted|last updated|stale|timed out)\b")


def imports(src):
    """Every name a source file imports, any part of which may be a module of the job's."""
    try:
        tree = ast.parse(src)
    except (SyntaxError, ValueError):
        return []
    out = []
    for n in ast.walk(tree):
        if isinstance(n, ast.Import):
            out += [part for a in n.names for part in a.name.split(".")]
        elif isinstance(n, ast.ImportFrom):
            out += (n.module or "").split(".") + [a.name for a in n.names]
    return out


def fragments(path, src, min_len):
    """The fixed pieces of text a source file can print (docstrings and comments excluded)."""
    strings = []
    if path.endswith(".py"):
        try:
            tree = ast.parse(src)
        except (SyntaxError, ValueError):
            return set()
        bare = set(id(n.value) for n in ast.walk(tree) if isinstance(n, ast.Expr))
        strings = [n.value for n in ast.walk(tree)
                   if isinstance(n, ast.Constant) and isinstance(n.value, str) and id(n) not in bare]
    elif path.endswith(".sh"):
        strings = [a or b for a, b in re.findall(r'"([^"\n]*)"|\'([^\'\n]*)\'', src)]
    out = set()
    for s in strings:
        for part in _SPLIT.split(s):
            part = part.strip()
            if len(part) >= min_len and sum(c.isalpha() for c in part) >= 4:
                out.add(part)
    return out


def _all_fragments(code, min_len):
    out = set()
    for path, src in code.items():
        if src is not None:
            out |= fragments(path, src, min_len)
    return out


def accounts_for(change, before, after, norm):
    """The text of the update's own that explains the difference between two outputs, or None: a
    line that disappeared carries text the update removed, or a line that appeared carries text it
    added. The longest such piece, being the least likely to match by chance."""
    old, new = _all_fragments(change["old"], PROOF_LEN), _all_fragments(change["new"], PROOF_LEN)
    had, has = set(map(norm, before)), set(map(norm, after))
    gone = [x for x in before if norm(x) not in has]
    came = [x for x in after if norm(x) not in had]
    hits = [f for f in old - new if any(f in x for x in gone)] + [f for f in new - old if any(f in x for x in came)]
    if hits:
        return max(sorted(hits), key=len)
    # A job that now says nothing on purpose: the update added the scheduler's [SILENT] marker.
    added = _all_fragments(change["new"], FALLBACK_LEN) - _all_fragments(change["old"], FALLBACK_LEN)
    return "[SILENT]" if not after and "[SILENT]" in added else None


def degraded(code, before, after, norm):
    """A new output line that is the fallback the code prints when something is broken
    ("route unavailable", "failed to fetch"). An update never excuses one of these."""
    bad = [f for f in _all_fragments(code, FALLBACK_LEN) if _DEGRADED.search(f)]
    had = set(map(norm, before))
    return any(_DEGRADED.search(x) and norm(x) not in had and any(f in x for f in bad) for x in after)


class JobCode(object):
    """Job code as the repo knows it. Repo paths are relative to the Hermes home."""

    def __init__(self, repo, home):
        self.repo = os.path.expanduser(repo or "")
        self.home = home
        self._memo = {}

    def git(self, *args):
        if args not in self._memo:
            out = None
            if self.repo and os.path.isdir(os.path.join(self.repo, ".git")):
                try:
                    p = subprocess.run(["git", "-C", self.repo, "-c", "core.quotepath=off"] + list(args),
                                       capture_output=True, timeout=30)
                    if p.returncode == 0:
                        out = p.stdout.decode("utf-8", "replace")
                except (OSError, subprocess.TimeoutExpired):
                    pass
            self._memo[args] = out
        return self._memo[args]

    def rev_at(self, t):
        """The commit the Pi had at time t (reflog; commit dates if that doesn't reach back)."""
        for line in (self.git("log", "-g", "--date=unix", "--format=%gd%x09%H", "HEAD") or "").splitlines():
            ref, _, commit = line.partition("\t")
            m = re.search(r"\{(\d+)\}", ref)
            if m and int(m.group(1)) <= t:
                return commit
        return (self.git("rev-list", "-1", "--before=@%d" % t, "HEAD") or "").strip() or None

    def live(self, path):
        try:
            with open(os.path.join(self.home, path), "rb") as f:
                return f.read().decode("utf-8", "replace")
        except OSError:
            return None

    def content_at(self, path, t, rev):
        """What was on disk at time t: the live file if unchanged since, else the repo's copy."""
        try:
            if os.path.getmtime(os.path.join(self.home, path)) <= t:
                return self.live(path)
        except OSError:
            pass
        return self.git("show", "%s:%s" % (rev, path))

    def paths(self, job, revs):
        """Repo paths holding this job's code: its cron script, sibling modules that imports, and
        the code of every skill folder it names."""
        files = set()
        for rev in revs:
            files |= set((self.git("ls-tree", "-r", "--name-only", rev) or "").splitlines())
        script = os.path.basename(job.get("script") or "")
        roots = set(os.path.dirname(p) for p in files if p.startswith("skills/") and p.endswith("/SKILL.md"))
        found, skills, todo = set(), set(), ["scripts/" + script] if script else []
        while todo:
            p = todo.pop()
            if p in found or p not in files:
                continue
            found.add(p)
            src = self.live(p) or ""
            refs = _SKILL_PATH.findall(src)
            refs += ["/".join(re.findall(r"[\w.-]+", m)) for m in _SKILL_PARTS.findall(src)]
            for ref in refs:
                full = "skills/" + ref
                skills |= set(r for r in roots if full == r or full.startswith(r + "/"))
            todo += ["scripts/%s.py" % m for m in imports(src)]
        for r in roots:
            if r + "/scripts/" + script in files or os.path.basename(r) in (job.get("skills") or []):
                skills.add(r)
        for p in files:
            if (any(p.startswith(r + "/") for r in skills) and p.endswith(CODE_SUFFIXES)
                    and not os.path.basename(p).startswith("test_") and "/references/" not in p):
                found.add(p)
        return sorted(found)

    def reached(self, job, paths):
        """The files among paths that the cron script runs or reads: those it imports or names,
        and so on from there. A skill folder also holds code that other jobs or nobody runs."""
        stems = {}
        for p in paths:
            stems.setdefault(os.path.splitext(os.path.basename(p))[0], []).append(p)
        seen, todo = set(), ["scripts/" + os.path.basename(job.get("script") or "")]
        while todo:
            p = todo.pop()
            if p in seen or p not in paths:
                continue
            seen.add(p)
            src = self.live(p) or ""
            for name in imports(src):
                todo += stems.get(name, [])
            todo += [q for q in paths if os.path.basename(q) in src]
        return seen

    def snapshot(self, job, t):
        """{path: source} of the job's code at time t."""
        rev = self.rev_at(t)
        if not rev:
            return {}
        return dict((p, self.content_at(p, t, rev)) for p in self.paths(job, (rev, "HEAD")))

    def compare(self, job, t0, t1):
        """The job's code at t0 and at t1, or None if it didn't change (or there's no repo)."""
        r0, r1 = self.rev_at(t0), self.rev_at(t1)
        if not r0 or not r1:
            return None
        paths = self.paths(job, (r0, r1, "HEAD"))
        old = dict((p, self.content_at(p, t0, r0)) for p in paths)
        new = dict((p, self.content_at(p, t1, r1)) for p in paths)
        changed = [p for p in paths if old[p] != new[p]]
        if not changed:
            return None
        return {"old": old, "new": new, "changed": changed, "revs": (r0, r1), "label": self.label((r0, r1), changed),
                "runs": bool(set(changed) & self.reached(job, paths))}

    def label(self, revs, changed, text=None):
        """"sg-commute 1.17.0 (Sun 15:33)", as the sync cards name it: the newest update in the range,
        or, given the text that proves the difference, the first one that added or removed it."""
        def history(*pick):
            log = self.git("log", "--reverse", "--format=%ct%x09%s", *(pick + ("%s..%s" % revs, "--") + tuple(changed))) or ""
            return [line.split("\t", 1) for line in log.splitlines() if "\t" in line]
        found = history("-S" + text) if text else []
        rows = found[:1] or history()
        named = [(int(ct), m) for ct, m in ((ct, _VERSION.match(s)) for ct, s in rows) if m]
        if named:
            when, what = named[-1][0], "%s %s" % named[-1][1].groups()
        else:
            times = [int(rows[-1][0])] if rows else []
            for p in changed:
                try:
                    times.append(os.path.getmtime(os.path.join(self.home, p)))
                except OSError:
                    pass
            when, what = (times[0] if times else None), "edit to %s" % os.path.basename(changed[0])
        return what + (time.strftime(" (%a %H:%M)", time.localtime(when)) if when else "")
