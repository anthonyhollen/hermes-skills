"""
tuner.py — the DJ Hermes auto-tuner (v2.28, user 2026-12-10).

Instead of the listener asking for a review when the skips climb, the tuner looks
at the evidence every night (run by the 23:30 skip-report wrapper, after the skip
signals are rebuilt) and moves AT MOST ONE playlist lever, within fixed bounds:

  new           new songs per playlist (DeepSeek picks + new releases), 8–16
  throwback     throwbacks per playlist, 2–10
  front_window  the last position the front layout puts new songs in — follows
                how deep the listener actually gets (the position reached on
                `reach_share` of listening days)
  spacing       favourites between two new songs (1–2)

Rules that keep it from chasing noise:
  - a lever moves only when the 95% Wilson range of its section's skip share is
    entirely above `skip_high` (fewer songs of that kind) or entirely below
    `skip_low` (more) — 7 of 8 skipped is NOT enough;
  - evidence is counted only since that lever last changed (and never before
    `evidence_since`, set when the composition is redesigned), and a lever
    waits `cooldown_days` listening days after a change;
  - frozen with fewer than `min_listening_days` in the window, or while profiling
    is paused; never touches the taste rules or the DeepSeek budget;
  - "more new songs" only when supply is not the limit.

Modes (config.yaml → tuner.mode): off | shadow (default: decide and report "would
change …", apply nothing) | auto (apply; the composer reads levers()). State is
kept in spotify.db (tuner_state / tuner_log), not config.yaml, so a tuning step
is not a git commit. Supply problems (too few new songs in the playlist) raise an
alarm line for the listener instead of a lever move.

CLI (from src/):  python3 tuner.py status | run [--dry] | revert | reset
DB only: no Spotify or DeepSeek calls.
"""
import json
import math
import os
import sys
from datetime import datetime, timedelta, timezone

import db
import skip_signals

SGT = timezone(timedelta(hours=8))
DAY_MS = 86400 * 1000
_CFG_PATH = os.path.join(os.path.dirname(__file__), "..", "config.yaml")

DEFAULTS = {
    "mode": "shadow",            # off | shadow | auto
    "window_days": 14,           # evidence window (listening days inside it)
    "min_listening_days": 5,     # fewer → no decision
    "cooldown_days": 5,          # listening days of evidence after a lever's change before it moves again
    "min_judged": 12,            # verdicts (finished + skipped) a section needs before its lever moves
    "step": 2,
    "new": {"min": 8, "max": 16, "skip_high": 0.50, "skip_low": 0.30},
    "throwback": {"min": 2, "max": 10, "skip_high": 0.25, "skip_low": 0.10},
    "front_window": {"min": 14, "max": 30, "reach_share": 0.7, "min_change": 3, "max_step": 4},
    "spacing": {"min": 1, "max": 2},
    "supply_alarm": {"new_in_playlist_min": 8, "versions": 3},
    "evidence_since": None,      # "YYYY-MM-DD": ignore listening before this (set when the composition is redesigned)
}
NEW_SRC = ("llm", "wildcard")              # first listens (the skip report's comparison)
GROUP = {"llm": "new", "wildcard": "new", "throwback": "throwback", "core": "fav", "fallback": "fav",
         "discovery": "fav", "encore": "encore"}


# ── config / state ───────────────────────────────────────────────────────────

def _yaml() -> dict:
    if not os.path.exists(_CFG_PATH):
        return {}
    import yaml
    with open(_CFG_PATH) as f:
        return yaml.safe_load(f) or {}


def load_config(full: dict | None = None) -> dict:
    full = _yaml() if full is None else full
    live = full.get("tuner") or {}
    cfg = json.loads(json.dumps(DEFAULTS))
    if isinstance(live, dict):
        for k, v in live.items():
            if isinstance(v, dict) and isinstance(cfg.get(k), dict):
                cfg[k].update({kk: vv for kk, vv in v.items() if vv is not None})
            elif v is not None:
                cfg[k] = v
    cfg["mode"] = str(cfg.get("mode") or "shadow").strip().lower()
    if cfg["mode"] not in ("off", "shadow", "auto"):
        cfg["mode"] = "shadow"
    return cfg


def base_levers(full: dict | None = None) -> dict:
    """The config's lever values (what the composer uses with no tuner override)."""
    full = _yaml() if full is None else full
    pl = full.get("playlist") or {}
    comp = pl.get("composition") or {}
    front = pl.get("front_layout") or {}
    return {"new": int(comp.get("llm", 0)) + int(comp.get("wildcard", 0)),
            "throwback": int(comp.get("throwback", 0)),
            "front_window": int(front.get("window", 22)), "spacing": int(front.get("spacing", 1))}


def _now_ms() -> int:
    return int(datetime.now(timezone.utc).timestamp() * 1000)


def _get(key: str):
    with db.get_conn() as conn:
        r = conn.execute("SELECT value FROM tuner_state WHERE key=?", (key,)).fetchone()
    try:
        return json.loads(r[0]) if r and r[0] else None
    except Exception:
        return None


def _put(key: str, value, now: int):
    with db.get_conn() as conn:
        conn.execute("INSERT OR REPLACE INTO tuner_state (key, value, updated_at) VALUES (?,?,?)",
                     (key, json.dumps(value, ensure_ascii=False), now))


def state() -> dict:
    """Applied lever overrides ({} = config values)."""
    s = _get("levers")
    return s if isinstance(s, dict) else {}


def levers() -> dict:
    """What the composer applies: the stored levers in auto mode, else {}. An
    override whose config value has changed since it was set is dropped (a
    config edit wins over an old tuning step)."""
    if load_config()["mode"] != "auto":
        return {}
    base, at_set = base_levers(), _get("levers_base") or {}
    return {k: int(v) for k, v in state().items()
            if k in ("new", "throwback", "front_window", "spacing") and at_set.get(k, base.get(k)) == base.get(k)}


# ── evidence ─────────────────────────────────────────────────────────────────

def _day_start(ms: int) -> int:
    d = datetime.fromtimestamp((ms - skip_signals.DAY_SHIFT_MS) / 1000, SGT)
    return int(d.replace(hour=4, minute=0, second=0, microsecond=0).timestamp() * 1000)


def day_records(now: int, days: int) -> list[dict]:
    """One record per listening day of the window (days with any reached
    position): {ds, counts: {group: [finished, skipped]}, deepest, new_in_pl}.
    Same counting as the skip report (skip_signals.day_outcomes / _outcome)."""
    today = _day_start(now)
    starts = [today - i * DAY_MS for i in range(days - 1, -1, -1)]
    versions = [v for v in db.get_playlist_versions(starts[0]) if v.get("origin") != "bootstrap"]
    ends = {v["version_id"]: skip_signals._version_end(v) or now for v in versions}
    uri = skip_signals.PLAYLIST_URI
    out = []
    for ds in starts:
        rec = {"ds": ds, "counts": {}, "deepest": 0, "new_in_pl": 0}
        for v in versions:
            lo, hi = max(v["applied_at"], ds), min(ends[v["version_id"]], ds + DAY_MS, now)
            if hi <= lo:
                continue
            rec["new_in_pl"] = max(rec["new_in_pl"], sum(1 for s in v["sources"] if s in NEW_SRC))
            o = skip_signals.day_outcomes(dict(v, applied_at=lo), hi)
            for pos, src in enumerate(v["sources"], 1):
                x = o["positions"][pos]
                sec, _ = skip_signals._outcome(x)
                if sec == "none":
                    continue
                if (any(r.get("context_uri") == uri for r in x["sampler"])
                        or any(e.get("context_uri") == uri for e in x["recorded"]) or x["fallback"]):
                    rec["deepest"] = max(rec["deepest"], pos)    # depth: plays FROM the playlist only
                c = rec["counts"].setdefault(GROUP.get(src, src), [0, 0])
                if sec == "done":
                    c[0] += 1
                elif sec in ("skip", "skim"):
                    c[1] += 1
        if rec["deepest"] or any(sum(c) for c in rec["counts"].values()):
            out.append(rec)
    return out


def _sum(recs: list[dict], group: str) -> tuple[int, int]:
    return (sum(r["counts"].get(group, [0, 0])[0] for r in recs),
            sum(r["counts"].get(group, [0, 0])[1] for r in recs))


def wilson(k: int, n: int, z: float = 1.96) -> tuple[float, float]:
    if n <= 0:
        return 0.0, 1.0
    p = k / n
    d = 1 + z * z / n
    c = (p + z * z / (2 * n)) / d
    h = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / d
    return max(0.0, c - h), min(1.0, c + h)


def _quantile(xs: list[int], q: float) -> int:
    xs = sorted(xs)
    if not xs:
        return 0
    i = min(len(xs) - 1, max(0, int(math.floor(q * (len(xs) - 1) + 0.5))))
    return xs[i]


def supply(now: int, cfg: dict) -> dict:
    """New songs (first listens: picks + releases) and repeats (encores) in the
    last few playlists, and what last night's batch produced."""
    n = int(cfg["supply_alarm"]["versions"])
    with db.get_conn() as conn:
        vids = [r[0] for r in conn.execute("SELECT version_id FROM playlist_version WHERE origin != 'bootstrap' "
                                           "ORDER BY version_id DESC LIMIT ?", (n,))]
        by_src = [dict(conn.execute("SELECT source, COUNT(*) FROM playlist_version_track WHERE version_id=? "
                                    "GROUP BY source", (v,)).fetchall()) for v in vids]
        b = conn.execute("SELECT detail FROM llm_batch WHERE status != 'running' ORDER BY batch_id DESC LIMIT 1").fetchone()
    d = {}
    try:
        d = json.loads(b[0] or "{}") if b else {}
    except Exception:
        pass
    f = d.get("funnel") or {}
    per = [sum(c.get(s, 0) for s in NEW_SRC) for c in by_src]
    repeats = [c.get("encore", 0) for c in by_src]
    return {"new_in_playlist": per, "avg_new": round(sum(per) / len(per), 1) if per else 0.0,
            "repeats_in_playlist": repeats,      # avg_filled: new-song slots not taken by a favourite
            "avg_filled": round((sum(per) + sum(repeats)) / len(per), 1) if per else 0.0,
            "picks_usable": (f.get("pick") or {}).get("resolved", 0),
            "releases": (f.get("new_release") or {}).get("resolved", 0),
            "scouted": f.get("scout", 0) if isinstance(f.get("scout"), int) else 0,
            "artist": f.get("artist", 0) if isinstance(f.get("artist"), int) else 0,
            "known_artist_share": d.get("known_artist_share")}


def _last_change(lever: str, mode: str) -> int:
    """When this lever last moved (applied), or — in shadow mode — was last proposed."""
    # a revert is a change too (else the same evidence re-applies the step the next night)
    with db.get_conn() as conn:
        if mode == "shadow":
            r = conn.execute("SELECT MAX(COALESCE(reverted_at, at_ms)) FROM tuner_log WHERE lever=?", (lever,)).fetchone()
        else:
            r = conn.execute("SELECT MAX(COALESCE(reverted_at, at_ms)) FROM tuner_log WHERE lever=? AND applied=1",
                             (lever,)).fetchone()
    return int(r[0]) if r and r[0] else 0


def _since_ms(cfg: dict) -> int:
    """evidence_since as the 04:00 SGT start of that listening day (0 = no floor)."""
    v = cfg.get("evidence_since")
    if not v:
        return 0
    try:
        d = datetime.fromisoformat(str(v)).replace(hour=4, minute=0, second=0, microsecond=0, tzinfo=SGT)
        return int(d.timestamp() * 1000)
    except Exception:
        return 0


def _paused(now: int) -> bool:
    try:
        import profiling_pause
        return bool(profiling_pause.load_mask().paused(_day_start(now), now))
    except Exception:
        return False


# ── decision ─────────────────────────────────────────────────────────────────

def decide(recs: list[dict], cur: dict, cfg: dict, sup: dict, since: dict, now: int) -> dict:
    """{lever, old, new, reason, evidence} for at most one lever, or lever None
    with the reason nothing moved. `since` = {lever: ms of its last change}."""
    if len(recs) < int(cfg["min_listening_days"]):
        return {"lever": None, "reason": f"too little listening ({len(recs)} of {cfg['min_listening_days']} days)"}
    if _paused(now):
        return {"lever": None, "reason": "profiling is paused"}
    step, notes = int(cfg["step"]), []

    def evidence(lever):
        s0 = since.get(lever, 0)
        r = [x for x in recs if not s0 or x["ds"] > s0]      # days that started after the change
        return r if len(r) >= int(cfg["cooldown_days"]) or not since.get(lever) else None

    for lever, group in (("new", "new"), ("throwback", "throwback")):
        r = evidence(lever)
        if r is None:
            notes.append(f"{lever}: waiting after its last change")
            continue
        f, k = _sum(r, group)
        n = f + k
        if n < int(cfg["min_judged"]):
            notes.append(f"{lever}: {n} judged (needs {cfg['min_judged']})")
            continue
        lo, hi = wilson(k, n)
        b = cfg[lever]
        ev = {"skipped": k, "judged": n, "days": len(r), "range": [round(lo, 2), round(hi, 2)]}
        if lo > float(b["skip_high"]):
            if cur[lever] - step >= int(b["min"]):
                return {"lever": lever, "old": cur[lever], "new": cur[lever] - step, "evidence": ev,
                        "reason": f"{round(100 * k / n)}% skipped ({k} of {n}) over {len(r)} listening days — "
                                  f"above the {round(100 * float(b['skip_high']))}% target"}
            if lever == "new" and cur["spacing"] < int(cfg["spacing"]["max"]) and evidence("spacing") is not None:
                return {"lever": "spacing", "old": cur["spacing"], "new": cur["spacing"] + 1, "evidence": ev,
                        "reason": f"new songs still {round(100 * k / n)}% skipped at the minimum count — "
                                  "more favourites between them"}
            notes.append(f"{lever}: high but at its minimum")
        elif hi < float(b["skip_low"]):
            if lever == "new" and sup.get("avg_filled", sup.get("avg_new", 0)) < cur["new"]:
                notes.append("new: few skips, but supply is the limit")
            elif cur[lever] + step <= int(b["max"]):
                return {"lever": lever, "old": cur[lever], "new": cur[lever] + step, "evidence": ev,
                        "reason": f"only {round(100 * k / n)}% skipped ({k} of {n}) over {len(r)} listening days — "
                                  f"below {round(100 * float(b['skip_low']))}%, room for more"}
        else:
            notes.append(f"{lever} {round(100 * k / n)}% skipped ({k}/{n}): inside the target band")

    r = evidence("front_window")
    if r is not None:
        fw = cfg["front_window"]
        target = _quantile([x["deepest"] for x in r], 1 - float(fw["reach_share"]))
        reach = target
        target = max(int(fw["min"]), min(int(fw["max"]), target))
        ms = int(fw.get("max_step") or 4)                     # at most this far per night
        step_to = max(cur["front_window"] - ms, min(cur["front_window"] + ms, target))
        if abs(target - cur["front_window"]) >= int(fw["min_change"]) and step_to != cur["front_window"]:
            return {"lever": "front_window", "old": cur["front_window"], "new": step_to,
                    "evidence": {"deepest": [x["deepest"] for x in r]},
                    "reason": f"you reach position {reach} on {round(100 * float(fw['reach_share']))}% of "
                              f"listening days (over {len(r)} days)"
                              + ("" if step_to == target else f" — moving toward {target}, ≤ {ms} a night")}
    return {"lever": None, "reason": "; ".join(notes) or "inside every target"}


def run_nightly(now_ms: int | None = None, dry: bool = False) -> dict | None:
    """Decide (and in auto mode apply) tonight's step; stores the outcome for the
    report. None when the tuner is off. Never raises into the caller's report."""
    cfg = load_config()
    if cfg["mode"] == "off":
        return None
    now = now_ms or _now_ms()
    base, st = base_levers(), state()
    live = levers() if cfg["mode"] == "auto" else {}      # shadow: what the composer really uses = config
    cur = {k: int(live.get(k, base[k])) for k in base}
    recs = [r for r in day_records(now, int(cfg["window_days"])) if r["ds"] >= _since_ms(cfg)]
    sup = supply(now, cfg)
    since = {lv: _last_change(lv, cfg["mode"]) for lv in ("new", "throwback", "front_window", "spacing")}
    with db.get_conn() as conn:
        tonight = conn.execute("SELECT COUNT(*) FROM tuner_log WHERE at_ms >= ? AND mode = ?",
                               (_day_start(now), cfg["mode"])).fetchone()[0]
    if tonight:
        dec = {"lever": None, "reason": "one step per night — already done tonight"}
    else:
        dec = decide(recs, cur, cfg, sup, since, now)
    alarm = None
    recent = bool(recs) and max(r["ds"] for r in recs) >= _day_start(now) - 2 * DAY_MS   # listened in the last 3 days
    if recent and sup["new_in_playlist"] and sup["avg_new"] < float(cfg["supply_alarm"]["new_in_playlist_min"]):
        alarm = (f"Only {sup['avg_new']:g} new songs per playlist lately (target {cur['new']}, repeats not "
                 f"counted): last night "
                 f"DeepSeek {sup['picks_usable']} usable picks, {sup['releases']} new releases"
                 + (f", {sup['artist']} by artists you finish" if sup.get("artist") else "")
                 + (f", {sup['scouted']} scouted." if sup["scouted"] else "."))
    totals = {g: list(_sum(recs, g)) for g in ("new", "throwback", "fav", "encore")}
    out = {"at": now, "mode": cfg["mode"], "decision": dec, "current": cur, "alarm": alarm,
           "listening_days": len(recs), "totals": totals, "supply": sup}
    if dry:
        return out
    if dec.get("lever"):
        applied = cfg["mode"] == "auto"
        with db.get_conn() as conn:          # log + lever in ONE transaction
            conn.execute("INSERT INTO tuner_log (at_ms, mode, lever, old_value, new_value, applied, reason, metrics) "
                         "VALUES (?,?,?,?,?,?,?,?)", (now, cfg["mode"], dec["lever"], dec["old"], dec["new"],
                                                      int(applied), dec["reason"],
                                                      json.dumps({"evidence": dec.get("evidence"), "totals": totals,
                                                                  "supply": sup}, ensure_ascii=False)))
            if applied:
                st[dec["lever"]] = dec["new"]
                at_set = _get("levers_base") or {}
                at_set[dec["lever"]] = base[dec["lever"]]
                for key, val in (("levers", st), ("levers_base", at_set)):
                    conn.execute("INSERT OR REPLACE INTO tuner_state (key, value, updated_at) VALUES (?,?,?)",
                                 (key, json.dumps(val, ensure_ascii=False), now))
    _put("last_run", out, now)
    return out


# ── report / CLI ─────────────────────────────────────────────────────────────

_NAMES = {"new": "new songs", "throwback": "throwbacks", "front_window": "new-song window (last position)",
          "spacing": "favourites between new songs"}


def report_lines(now_ms: int | None = None) -> list[str]:
    """Lines for the nightly report from tonight's run (none if it is older than 20 h)."""
    now = now_ms or _now_ms()
    last = _get("last_run")
    if not isinstance(last, dict) or now - int(last.get("at") or 0) > 20 * 3600 * 1000:
        return []
    dec, lines = last.get("decision") or {}, []
    if dec.get("lever"):
        what = f"{_NAMES.get(dec['lever'], dec['lever'])} {dec['old']} → {dec['new']}"
        if last.get("mode") == "auto":
            lines.append(f"🔧 **Auto-tune:** {what} — {dec['reason']}")
            lines.append("-# Applied from the 03:00 refresh. Ask Hermes to \"revert the auto-tune\" to undo.")
        else:
            lines.append(f"🔧 Auto-tune (trial run, not applied): would set {what} — {dec['reason']}")
    else:
        t = last.get("totals") or {}
        bits = []
        for g, label in (("new", "new"), ("throwback", "throwbacks"), ("fav", "favourites")):
            f, k = (t.get(g) or [0, 0])
            if f + k:
                bits.append(f"{label} {round(100 * k / (f + k))}%")
        tag = "" if last.get("mode") == "auto" else " (trial run)"
        lines.append(f"-# 🔧 Auto-tune{tag}: no change — {dec.get('reason', '')}"
                     + (f" · skipped over {last.get('listening_days')} days: {', '.join(bits)}" if bits else ""))
    if last.get("alarm"):
        lines.append(f"⚠️ {last['alarm']}")
    return lines


def revert(now_ms: int | None = None) -> str:
    """Undo the newest applied, unreverted change."""
    now = now_ms or _now_ms()
    with db.get_conn() as conn:
        r = conn.execute("SELECT log_id, lever, old_value, new_value FROM tuner_log WHERE applied=1 AND "
                         "reverted_at IS NULL ORDER BY log_id DESC LIMIT 1").fetchone()
        if not r:
            return "nothing to revert"
        conn.execute("UPDATE tuner_log SET reverted_at=? WHERE log_id=?", (now, r[0]))
    st = state()
    if r[2] == base_levers().get(r[1]):
        st.pop(r[1], None)
    else:
        st[r[1]] = r[2]
    _put("levers", st, now)
    return f"reverted {_NAMES.get(r[1], r[1])} {r[3]} → {r[2]} (takes effect at the next refresh)"


def reset(now_ms: int | None = None) -> str:
    _put("levers", {}, now_ms or _now_ms())
    return "levers reset to the config values"


def status() -> str:
    cfg = load_config()
    base, st = base_levers(), state()
    lines = [f"mode: {cfg['mode']}", "levers: " + ", ".join(
        f"{k}={st.get(k, base[k])}" + (" (tuned)" if k in st else "") for k in base)]
    last = _get("last_run")
    if isinstance(last, dict):
        lines.append(f"last run {datetime.fromtimestamp(last['at'] / 1000, SGT):%d %b %H:%M}: "
                     f"{json.dumps(last.get('decision'), ensure_ascii=False)}")
        if last.get("alarm"):
            lines.append(f"alarm: {last['alarm']}")
    with db.get_conn() as conn:
        rows = conn.execute("SELECT at_ms, mode, lever, old_value, new_value, applied, reverted_at, reason "
                            "FROM tuner_log ORDER BY log_id DESC LIMIT 10").fetchall()
    for at, mode, lever, o, n, ap, rv, why in rows:
        lines.append(f"  {datetime.fromtimestamp(at / 1000, SGT):%d %b} {mode:6} {lever} {o}→{n}"
                     f"{' applied' if ap else ''}{' reverted' if rv else ''}: {why}")
    return "\n".join(lines)


def _main(argv: list[str]) -> int:
    db.init_db()
    cmd = argv[0] if argv else "status"
    if cmd == "status":
        print(status())
    elif cmd == "run":
        print(json.dumps(run_nightly(dry="--dry" in argv), ensure_ascii=False, indent=1))
    elif cmd == "revert":
        print(revert())
    elif cmd == "reset":
        print(reset())
    else:
        print("usage: tuner.py status | run [--dry] | revert | reset")
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(_main(sys.argv[1:]))
