#!/usr/bin/env python3
"""Regression suite for the digest selection WATERMARK (gmail_report.py).

Proves the property the old design violated: an email reported in one digest
NEVER reappears in a later digest — even when cumulative volume far exceeds the
old 500-entry report-log cap. Also covers the watermark boundary, exclusion of
unstamped/legacy entries, category routing, and footer-total reconciliation.

Pure: constructs state/report_log dicts in memory and calls build_report
directly. No Gmail API, no Discord, no file or network I/O (entries always
carry from/subject so the heal path never fires).

Run:  python3 test_report_window.py
      GMAIL_REPORT_PATH=/tmp/gmail_audit/gmail_report.py python3 test_report_window.py
"""
import os, sys, importlib.util
from datetime import datetime, timedelta

REPORT_PATH = os.environ.get("GMAIL_REPORT_PATH",
                             "/home/amh/.hermes/scripts/gmail_report.py")
spec = importlib.util.spec_from_file_location("gr", REPORT_PATH)
gr = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gr)

fail = 0
def check(name, cond, detail=""):
    global fail
    print(f"[{'PASS' if cond else 'FAIL'}] {name}" + (f"  {detail}" if detail else ""))
    if not cond:
        fail += 1

BASE = datetime(2026, 1, 1, 0, 0, 0)
def ts(minutes):
    """Monotonic, fixed-width stamp matching triage's '%Y/%m/%d %H:%M:%S'."""
    return (BASE + timedelta(minutes=minutes)).strftime("%Y/%m/%d %H:%M:%S")

def entry(i, cat="Auto-filed", stamp=None):
    return {"id": f"id{i}", "category": cat,
            "from": f"sender{i}@example.com", "subject": f"Subject {i}",
            "triaged_at": stamp if stamp is not None else ts(i)}

def run_digest(state, report_log):
    """Mirror main()'s successful-send watermark advance."""
    messages, new_entries, new_wm, total = gr.build_report("TEST SLOT", state, report_log)
    report_log = gr.advance_watermark(report_log, new_entries, new_wm)   # main()'s own update
    return gr.message_text(messages), new_entries, total, report_log

def within_limits(messages):
    """Discord's embed limits, per message."""
    for m in messages:
        if gr.discord_len(m.get("content", "")) > 2000 or len(m["embeds"]) > 1:
            return False
        e = (m["embeds"] or [{}])[0]
        fields = e.get("fields", [])
        size = gr.discord_len(e.get("description", "")) + gr.discord_len(e.get("footer", {}).get("text", ""))
        size += sum(gr.discord_len(f["name"]) + gr.discord_len(f["value"]) for f in fields)
        if size > 6000 or len(fields) > 25 or any(gr.discord_len(f["value"]) > 1024 or not f["value"] for f in fields):
            return False
    return True


# ── 1) THE core invariant: reported once → never re-reported, well past 500. ──
# 100 triage runs × 10 emails = 1000 (> old 500 cap, < 5000 state cap).
# A digest fires after every 3 runs. Every email must be shown EXACTLY once.
state = {"processed_ids": [], "last_run": None}
report_log = {"last_report_ts": None, "last_reported_ids": []}
shown_counts = {}
counter = 0
run = 0
RUNS, PER_RUN, RUNS_PER_DIGEST = 100, 10, 3
for run in range(1, RUNS + 1):
    for _ in range(PER_RUN):
        counter += 1
        # All emails in one triage run share that run's timestamp (realistic).
        state["processed_ids"].append(entry(counter, stamp=ts(run)))
    state["processed_ids"] = state["processed_ids"][-5000:]
    if run % RUNS_PER_DIGEST == 0:
        _, new_entries, _, report_log = run_digest(state, report_log)
        for e in new_entries:
            shown_counts[e["id"]] = shown_counts.get(e["id"], 0) + 1
# final flush
_, new_entries, _, report_log = run_digest(state, report_log)
for e in new_entries:
    shown_counts[e["id"]] = shown_counts.get(e["id"], 0) + 1

duplicates = [i for i, c in shown_counts.items() if c > 1]
never_shown = [f"id{n}" for n in range(1, counter + 1) if f"id{n}" not in shown_counts]
check("1000 emails (>500): none re-reported", not duplicates,
      f"{len(duplicates)} re-reported, e.g. {duplicates[:3]}")
check("1000 emails (>500): every email shown exactly once", not never_shown,
      f"{len(never_shown)} never shown, e.g. {never_shown[:3]}")

# ── 2) Watermark boundary: strictly-after selection. ──────────────────────────
state = {"processed_ids": [entry(1, stamp=ts(10)), entry(2, stamp=ts(20)),
                           entry(3, stamp=ts(30))]}
rlog = {"last_report_ts": ts(20)}              # already reported up to minute 20
_, new_entries, total, _ = run_digest(state, rlog)
ids = {e["id"] for e in new_entries}
check("entry AT the watermark is excluded", "id2" not in ids, f"got {ids}")
check("entry BEFORE the watermark is excluded", "id1" not in ids, f"got {ids}")
check("entry AFTER the watermark is included", ids == {"id3"}, f"got {ids}")

# ── 3) Unstamped / legacy / EPOCH entries are never selected. ────────────────
state = {"processed_ids": [
    {"id": "legacyA", "category": "Auto-filed", "from": "a@x.com", "subject": "A"},  # no triaged_at
    {"id": "legacyB", "category": "", "from": "", "subject": "", "triaged_at": gr.EPOCH},
    entry(99, stamp=ts(500)),
]}
rlog = {"last_report_ts": ts(100)}
report, new_entries, total, _ = run_digest(state, rlog)
ids = {e["id"] for e in new_entries}
check("entry with no triaged_at excluded", "legacyA" not in ids, f"got {ids}")
check("EPOCH/empty-category orphan excluded", "legacyB" not in ids, f"got {ids}")
check("only the real new entry selected", ids == {"id99"}, f"got {ids}")
check("no blank '`: `' rows rendered", "`: `" not in report and "``:" not in report)

# ── 4) Footer total == sum of sections; Unsure counted separately. ───────────
state = {"processed_ids": [
    entry(1, "Action",     ts(10)),
    entry(2, "Action",     ts(11)),
    entry(3, "ReadLater",  ts(12)),
    entry(4, "Auto-filed", ts(13)),
    entry(5, "Unsure",     ts(14)),   # asked in Discord, not a digest row
    {"id": "id6", "category": "", "from": "x@y.com", "subject": "x", "triaged_at": ts(15)},  # empty cat
]}
rlog = {"last_report_ts": ts(0)}
report, new_entries, total, _ = run_digest(state, rlog)
check("footer total = Action+ReadLater+Auto-filed (excludes Unsure/empty)",
      total == 4, f"total={total}")
check("counts line reconciles: 2 Action / 1 ReadLater / 1 Auto-filed",
      "🔴 2 action" in report and "🟡 1 later" in report and "⚪ 1 filed" in report,
      report)
check("Unsure surfaced as its own count", "❓ 1 unsure" in report, report)
check("numbered 'sender: subject' lines", "1. `sender1@\u200bexample.com`: Subject 1" in report
      and "2. `sender2@\u200bexample.com`: Subject 2" in report, report)

# ── 5) Category routing into the right sections. ─────────────────────────────
check("Action subject rendered under Action", "Subject 1" in report and "Subject 2" in report)
check("ReadLater subject rendered", "Subject 3" in report)
check("Auto-filed subject rendered", "Subject 4" in report)
check("Unsure subject NOT rendered as a row", "Subject 5" not in report)
check("empty-category subject NOT rendered", "Subject 6" not in report)

# VIP category (re-encountered already-labeled VIP) surfaces under Action.
state = {"processed_ids": [entry(7, "VIP", ts(10))]}
report, new_entries, total, _ = run_digest(state, {"last_report_ts": ts(0)})
check("VIP category surfaces under Action", "🔴 1 action" in report and "Subject 7" in report, report)

# ── 6) Empty selection leaves the watermark unchanged. ───────────────────────
state = {"processed_ids": [entry(1, "Action", ts(10))]}
rlog = {"last_report_ts": ts(50)}              # nothing newer than minute 50
report, new_entries, total, new_rlog = run_digest(state, rlog)
check("no new emails → 'No new emails since last digest.'",
      "No new emails since last digest." in report and total == 0, report)
check("empty selection does not move the watermark", new_rlog["last_report_ts"] == ts(50),
      f"watermark={new_rlog['last_report_ts']}")

# ── 7) The card: within Discord's limits, and nothing is ever cut. ────────────
def many(n, cat="Auto-filed", subject="A fairly long promotional subject line number %d here"):
    return {"processed_ids": [dict(entry(i, cat, ts(10 + i)), subject=subject % i) for i in range(n)]}
msgs = gr.build_report("S", many(13), {"last_report_ts": ts(0)})[0]
check("an ordinary digest is ONE message", len(msgs) == 1 and within_limits(msgs))
fields = msgs[0]["embeds"][0]["fields"]
# A section split over two fields gets its blank row on the LAST one only.
ends = [f for i, f in enumerate(fields) if i + 1 == len(fields) or fields[i + 1]["name"] != "\u200b"]
check("every section ends with the blank row (iOS)", len(ends) == 3 and all(f["value"].endswith("\n\u2800") for f in ends),
      str([f["value"][-3:] for f in fields]))
head = msgs[0]["content"].split("\n")
check("counts sit right under the title, outside the card (readable in a notification)",
      head[1:] == ["🔴 0 action    🟡 0 later    ⚪ 13 filed"] and head[0].startswith("## 📬")
      and "description" not in msgs[0]["embeds"][0], str(head))
quiet = gr.build_report("S", {"processed_ids": []}, {"last_report_ts": ts(0)})[0]
check("nothing new: said under the title too",
      quiet[0]["content"].split("\n")[1] == "No new emails since last digest.", quiet[0]["content"])
check("empty sections keep their wording", "No urgent emails." in gr.message_text(msgs)
      and "No important emails." in gr.message_text(msgs))
msgs = gr.build_report("S", many(150), {"last_report_ts": ts(0)})[0]
txt = gr.message_text(msgs)
check("150 emails: several messages, each within limits", len(msgs) > 1 and within_limits(msgs), str(len(msgs)))
check("150 emails: every one listed exactly once", all(txt.count("number %d here" % i) == 1 for i in range(150)))
check("continued pages are labelled", "(page 2)" in msgs[1]["content"])
msgs = gr.build_report("S", many(8, "Action", "%d " + "X" * 900), {"last_report_ts": ts(0)})[0]
check("huge subjects are clipped, all 8 listed, within limits",
      within_limits(msgs) and gr.message_text(msgs).count("…") == 8 and "8. `" in gr.message_text(msgs))
txt = gr.message_text(gr.build_report("S", many(1, "Action", "**bold** ||spoil|| [a](http://x.co) @everyone %d"),
                                      {"last_report_ts": ts(0)})[0])
check("untrusted subject is neutralised", "**bold**" not in txt and "||spoil" not in txt
      and "](" not in txt and "://" not in txt and "@everyone" not in txt, txt)

# ── 8) 2026-09-28: a failed send exits non-zero and does NOT move the watermark;
#    an unreadable report log falls back to its mtime, never EPOCH. ────────────
import tempfile, json as _json
from pathlib import Path as _P
d = _P(tempfile.mkdtemp())
gr.STATE_FILE = d / "state.json"; gr.REPORT_LOG_FILE = d / "log.json"
gr.STATE_FILE.write_text(_json.dumps({"processed_ids": [entry(1, "Action", ts(10))]}))
gr.REPORT_LOG_FILE.write_text(_json.dumps({"last_report_ts": ts(0)}))
gr.send_discord = lambda msg: False
try:
    gr.main(); code = 0
except SystemExit as e:
    code = e.code
check("send failure → exit code 1", code == 1, f"code={code}")
check("send failure → watermark unchanged",
      _json.loads(gr.REPORT_LOG_FILE.read_text())["last_report_ts"] == ts(0))
gr.REPORT_LOG_FILE.write_text('{"last_report_ts": "2026/09')       # torn file
log = gr.load_report_log()
check("torn report log → watermark from mtime (not EPOCH/None)",
      log["last_report_ts"] and log["last_report_ts"] > "2020", str(log))
gr.send_discord = lambda msg: True
gr.REPORT_LOG_FILE.write_text(_json.dumps({"last_report_ts": ts(0)}))
gr.main()
check("send success → watermark advanced + log still valid JSON",
      _json.loads(gr.REPORT_LOG_FILE.read_text())["last_report_ts"] == ts(10))
# A later page failing must not mark the batch as sent.
gr.STATE_FILE.write_text(_json.dumps(many(150)))
gr.REPORT_LOG_FILE.write_text(_json.dumps({"last_report_ts": ts(0)}))
sent_pages = []
gr.send_discord = lambda msg: sent_pages.append(msg) or len(sent_pages) < 2
try:
    gr.main(); code = 0
except SystemExit as e:
    code = e.code
check("page 2 fails → exit 1, watermark unchanged", code == 1 and len(sent_pages) == 2
      and _json.loads(gr.REPORT_LOG_FILE.read_text())["last_report_ts"] == ts(0), f"{code} {len(sent_pages)}")

# ── 9) 2026-09-28 gate lap 1: a digest reading a HALF-WRITTEN triage run (per-
#    email persist) must not lose the emails filed later in the same second. ───
S = ts(100)
state = {"processed_ids": [entry(1, "Auto-filed", S)]}                 # m1 persisted
rlog = {"last_report_ts": ts(0)}
_, sel, _, rlog = run_digest(state, rlog)
check("race: digest#1 shows the 1 entry persisted so far", [e["id"] for e in sel] == ["id1"])
state["processed_ids"] += [entry(2, "Auto-filed", S), entry(3, "Auto-filed", S)]   # same second, later
_, sel, _, rlog = run_digest(state, rlog)
check("race: digest#2 picks up the same-second stragglers (tie-break)", sorted(e["id"] for e in sel) == ["id2", "id3"],
      str([e["id"] for e in sel]))
_, sel, _, rlog = run_digest(state, rlog)
check("race: digest#3 shows nothing (no re-report at the tie)", sel == [], str([e["id"] for e in sel]))
state["processed_ids"] += [entry(4, "Auto-filed", ts(101))]
_, sel, _, rlog = run_digest(state, rlog)
check("race: later stamp moves on normally", [e["id"] for e in sel] == ["id4"] and rlog["reported_at_watermark"] == ["id4"])

# Deploy-time compatibility: a LEGACY report log (no reported_at_watermark) must
# not re-report the entries the old code already showed at its watermark.
state = {"processed_ids": [entry(1, stamp=ts(20)), entry(2, stamp=ts(20)), entry(3, stamp=ts(30))]}
_, sel, _, _ = run_digest(state, {"last_report_ts": ts(20), "last_reported_ids": ["id1", "id2"]})
check("legacy log: ties already in last_reported_ids are NOT re-reported",
      [e["id"] for e in sel] == ["id3"], str([e["id"] for e in sel]))

# gate lap 2: legacy log + an EMPTY same-second digest must not wipe the tie set.
state = {"processed_ids": [entry(1, stamp=ts(20)), entry(2, stamp=ts(20))]}
rlog = {"last_report_ts": ts(20), "last_reported_ids": ["id1", "id2"]}
_, sel, _, rlog = run_digest(state, rlog)                      # empty digest, same second
_, sel2, _, rlog = run_digest(state, rlog)
check("legacy log: empty same-second digest keeps ties (no re-report next time)",
      sel == [] and sel2 == [], f"{[e['id'] for e in sel]} {[e['id'] for e in sel2]}")
rl = gr.advance_watermark({"last_report_ts": ts(20)}, [], ts(20))
check("no tie info at all → stays strict (key not invented)", "reported_at_watermark" not in rl, str(rl))

# ── 2026-12-27: a broken triage must not look like a quiet day. ──────────────
NOW = datetime(2030, 1, 10, 7, 10, 0, tzinfo=gr.SGT)
def hb(minutes):
    return (NOW - timedelta(minutes=minutes)).strftime("%Y/%m/%d %H:%M:%S")
log = {"last_report_ts": "2030/01/01 00:00:00"}
def warned(state):
    return gr.message_text(gr.build_report("S", state, log, now=NOW)[0])
txt = warned({"processed_ids": [], "last_finished_run": hb(10)})
check("healthy triage: no warning, footer shows the last run", "⚠️" not in txt and "Triage last ran 07:00 · 0 failed" in txt, txt)
dead = gr.build_report("S", {"processed_ids": [], "last_finished_run": hb(3 * 24 * 60)}, log, now=NOW)[0]
check("the warning is message text, not hidden in the card", "not finished a run" in dead[0]["content"], dead[0]["content"])
txt = warned({"processed_ids": [], "last_finished_run": hb(3 * 24 * 60)})
check("dead triage: the empty digest warns", "not finished a run" in txt and "72h ago" in txt, txt)
txt = warned({"processed_ids": [], "last_run": hb(200)})
check("older state without last_finished_run falls back to last_run", "not finished a run" in txt, txt)
txt = warned({"processed_ids": [], "last_finished_run": hb(10), "last_run_failed": 2})
check("failed filings are reported", "2 email(s) could not be filed" in txt and "2 failed" in txt, txt)
big = [entry(i, "Action", "2030/01/05 10:00:00") for i in range(80)]
txt = warned({"processed_ids": big, "last_finished_run": hb(600)})
check("a full digest keeps the warning", "not finished a run" in txt, txt[:200])

print(f"\n{'ALL PASS' if fail == 0 else f'{fail} FAILURE(S)'}")
sys.exit(1 if fail else 0)
