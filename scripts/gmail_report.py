#!/usr/bin/env python3
"""
Gmail Triage Report Script — posts to Discord channel 1499972245437550602
Run at 7:10am, 1:10pm, 7:10pm SGT daily.
Reports on emails triaged since last report.

v2: Uses Gmail API directly (no subprocess spawning) for ~10x faster execution.
v3: triaged_at watermark. 2026-09-28: 2000-unit Discord cap, send retry, exit 1 on
failure (deliver: local jobs get no scheduler alert), atomic/guarded file I/O.
"""

import json, os, sys, time, socket
from datetime import datetime, timezone, timedelta
from pathlib import Path

EPOCH = "1970/01/01 00:00:00"  # sortable sentinel: older than any real stamp

# ─── Config ───────────────────────────────────────────────────────────────
HERMES_HOME = os.path.expanduser(os.environ.get("HERMES_HOME", "~/.hermes"))
TOKEN_PATH = Path(f"{HERMES_HOME}/google_token.json")
STATE_FILE = Path(f"{HERMES_HOME}/scripts/gmail_triage_state.json")
REPORT_LOG_FILE = Path(f"{HERMES_HOME}/scripts/gmail_triage_report_log.json")
DISCORD_CHANNEL = "1499972245437550602"
DISCORD_MAX = 2000   # Discord bot message content limit, in UTF-16 code units
STALE_AFTER = timedelta(hours=2)   # triage is hourly: two missed runs

# Card layout (ham picked it 2026-12-27). Discord embed limits: 1024 per field,
# 25 fields and 6000 characters per message — kept a little under.
FIELD_MAX, EMBED_MAX, FIELDS_MAX = 1000, 5800, 25
SUBJECT_MAX, SENDER_MAX = 90, 60
# A Braille blank on its own line is the blank row that survives on iOS (a
# zero-width space renders unevenly). Ends every section.
GAP = "\n\u2800"
RED, GREEN, AMBER = 0xED4245, 0x57F287, 0xFEE75C

SGT = timezone(timedelta(hours=8))

# ─── Gmail API (in-process, no subprocess) ────────────────────────────────

def _build_gmail_service():
    """Build Gmail API service using stored OAuth2 credentials."""
    from google.oauth2.credentials import Credentials
    from google.auth.transport.requests import Request
    from googleapiclient.discovery import build

    if not TOKEN_PATH.exists():
        print("ERROR: No Google token found at", TOKEN_PATH, file=sys.stderr)
        sys.exit(1)

    creds_data = json.loads(TOKEN_PATH.read_text())
    creds = Credentials(
        token=creds_data.get("token"),
        refresh_token=creds_data.get("refresh_token"),
        token_uri=creds_data.get("token_uri", "https://oauth2.googleapis.com/token"),
        client_id=creds_data.get("client_id"),
        client_secret=creds_data.get("client_secret"),
        scopes=creds_data.get("scopes"),
    )
    # Bound every in-process Google HTTP call (build()/execute() take no timeout).
    socket.setdefaulttimeout(30)
    if creds.expired and creds.refresh_token:
        creds.refresh(Request())
        # Persist refreshed token — atomically: google_api.py (triage) reads the
        # same file, and a torn write would break every Gmail call.
        creds_data["token"] = creds.token
        _write_atomic(TOKEN_PATH, json.dumps(creds_data))

    return build("gmail", "v1", credentials=creds)

# Singleton service — built once, reused across all fetches
_service = None

def gmail_service():
    global _service
    if _service is None:
        _service = _build_gmail_service()
    return _service

def get_labels_map() -> dict:
    """Fetch all Gmail labels → {id: name} mapping."""
    svc = gmail_service()
    results = svc.users().labels().list(userId="me").execute()
    return {l["id"]: l["name"] for l in results.get("labels", [])}

def get_messages_metadata(msg_ids: list[str]) -> list[dict]:
    """Fetch metadata for a batch of message IDs in-process.

    Uses format='metadata' with only From/Subject headers — much lighter
    than format='full'. Returns list of {id, labels, from, subject, snippet}.
    """
    svc = gmail_service()
    results = []
    for msg_id in msg_ids:
        try:
            msg = svc.users().messages().get(
                userId="me", id=msg_id,
                format="metadata",
                metadataHeaders=["From", "Subject"],
            ).execute()
            headers = {h["name"]: h["value"] for h in msg.get("payload", {}).get("headers", [])}
            results.append({
                "id": msg["id"],
                "labels": msg.get("labelIds", []),
                "from": headers.get("From", ""),
                "subject": headers.get("Subject", ""),
                "snippet": msg.get("snippet", ""),
            })
        except Exception as e:
            print(f"  [warn] Could not fetch {msg_id}: {e}", file=sys.stderr)
    return results

# ─── Helpers ──────────────────────────────────────────────────────────────

def _write_atomic(path: Path, text: str):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)

def discord_len(s: str) -> int:
    """Length as Discord counts it: UTF-16 code units (astral emoji = 2)."""
    return len(s) + sum(1 for c in s if ord(c) > 0xFFFF)

def extract_email(addr: str) -> str:
    """Same parsing as gmail_triage.extract_email (kept in sync)."""
    from email.utils import parseaddr
    addr = addr or ""
    if "<" in addr:
        return addr.split("<")[-1].split(">")[0].strip().lower()
    parsed = parseaddr(addr)[1]
    return (parsed or addr).strip().lower()

def sanitize_discord(text: str) -> str:
    """Neutralize untrusted email content (subjects) before posting to Discord:
    strip newlines, escape backticks, and defang @mentions so a crafted subject
    cannot ping the channel or inject/break digest formatting. Paired with
    allowed_mentions={"parse": []} on the send."""
    if not text:
        return ""
    text = text.replace("\r", " ").replace("\n", " ")
    text = text.replace("`", "'")
    text = text.replace("](", "]\u200b(")   # break [label](url) masked links
    text = text.replace("://", ":\u200b//")  # break bare http(s):// autolinks
    text = text.replace("@", "@\u200b")
    return text.strip()

def load_state() -> dict:
    """Triage writes the state atomically (temp + os.replace), so a reader sees a
    complete old-or-new file. An unreadable file is a hard failure: exit 1 so the
    run shows as failed rather than posting an empty digest."""
    if STATE_FILE.exists():
        try:
            with open(STATE_FILE) as f:
                return json.load(f)
        except (ValueError, OSError) as e:
            print(f"ERROR: triage state unreadable ({e}): {STATE_FILE}", file=sys.stderr)
            sys.exit(1)
    if REPORT_LOG_FILE.exists():
        # A watermark exists, so triage has run before: a missing state file is a
        # breakage, not "no new mail" (it would otherwise post empty digests forever).
        print(f"ERROR: triage state missing: {STATE_FILE}", file=sys.stderr)
        sys.exit(1)
    return {"processed_ids": [], "last_run": None}

def load_report_log() -> dict:
    """Stores the last report timestamp (the WATERMARK) and which IDs were included.

    If the log is unreadable, do NOT fall back to EPOCH (that would re-report every
    stored email). Fall back to the file's mtime — when the last successful digest
    wrote it — so the next digest covers roughly "since the last digest"."""
    if REPORT_LOG_FILE.exists():
        try:
            with open(REPORT_LOG_FILE) as f:
                log = json.load(f)
            if isinstance(log, dict):
                return log
            raise ValueError("not a JSON object")
        except (ValueError, OSError) as e:
            try:
                ts = datetime.fromtimestamp(REPORT_LOG_FILE.stat().st_mtime, SGT)
                wm = ts.strftime("%Y/%m/%d %H:%M:%S")
            except OSError:
                wm = datetime.now(SGT).strftime("%Y/%m/%d %H:%M:%S")
            print(f"  [warn] report log unreadable ({e}); using its mtime {wm} as the watermark.",
                  file=sys.stderr)
            return {"last_report_ts": wm, "last_reported_ids": []}
    return {"last_report_ts": None, "last_reported_ids": []}

def save_report_log(log: dict):
    _write_atomic(REPORT_LOG_FILE, json.dumps(log, indent=2, default=str))

def load_env() -> dict:
    env_path = Path(f"{HERMES_HOME}/.env")
    vars_ = {}
    if env_path.exists():
        for line in env_path.read_text().splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                vars_[k.strip()] = v.strip().strip("'\"").strip()
    return vars_

# ─── Report builder ───────────────────────────────────────────────────────

def heal_metadata(msg_ids: list) -> dict:
    """Last-resort, READ-ONLY fetch of from/subject for selected entries that
    are missing them. Triage normally persists these at triage time, so this
    should almost never run — when it does, it is logged loudly so a gap is
    visible on the very next digest rather than discovered weeks later. Never
    writes state (the triage script is the only writer of the state file)."""
    out = {}
    if not msg_ids:
        return out
    try:
        for m in get_messages_metadata(msg_ids):
            out[m["id"]] = {"from": m.get("from", ""), "subject": m.get("subject", "")}
        # OAuth token-refresh race can strip payload.headers on large batches;
        # rebuild the service once and retry the empties.
        empty = [i for i in msg_ids if not out.get(i, {}).get("from")]
        if empty:
            global _service
            _service = None
            for m in get_messages_metadata(empty):
                if m.get("from"):
                    out[m["id"]] = {"from": m.get("from", ""), "subject": m.get("subject", "")}
    except Exception as e:
        print(f"  [heal] FAILED: {e} — affected rows render a placeholder", file=sys.stderr)
    return out


def _clip(text: str, cap: int) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= cap else text[:cap - 1].rstrip() + "…"


def _line(i: int, m: dict) -> str:
    """`sender`: subject — untrusted text, so sanitized and markdown-escaped."""
    sender = sanitize_discord(_clip(extract_email(m["from"]), SENDER_MAX)) or "(unknown sender)"
    subject = sanitize_discord(_clip(m["subject"], SUBJECT_MAX)) or "(no subject)"
    for ch in ("\\", "*", "_", "~", "|"):
        subject = subject.replace(ch, "\\" + ch)
    return f"{i}. `{sender}`: {subject}"


def _chunks(lines: list) -> list:
    """Lines grouped into field values, the last one ending in the blank row."""
    out, cur = [], ""
    for line in lines:
        if cur and discord_len(cur) + 1 + discord_len(line) + len(GAP) > FIELD_MAX:
            out.append(cur)
            cur = ""
        cur = cur + "\n" + line if cur else line
    out.append(cur + GAP)
    return out


def card_messages(slot: str, summary: list, colour: int, sections: list, footer: str) -> list:
    """Discord payloads for one digest. The summary (counts, warnings) is message
    text under the title, outside the card: a notification, and so ham's glasses,
    shows only that. The card holds the lists, continued on further messages only
    when they would not fit — nothing is ever cut."""
    title = f"## 📬 Gmail Triage Digest — {slot}"
    pages = [{"color": colour, "fields": []}]
    size = discord_len(footer)
    for name, lines in sections:
        for n, value in enumerate(_chunks(lines)):
            page = pages[-1]
            label = name if n == 0 else "\u200b"
            need = discord_len(label) + discord_len(value)
            if len(page["fields"]) >= FIELDS_MAX or size + need > EMBED_MAX:
                page = {"color": colour, "fields": []}
                pages.append(page)
                label = name if n == 0 else f"{name} (continued)"
                need = discord_len(label) + discord_len(value)
                size = discord_len(footer)
            page["fields"].append({"name": label, "value": value})
            size += need
    if footer:
        pages[-1]["footer"] = {"text": footer}
    head = "\n".join([title] + summary)
    return [{"content": head if i == 0 else f"{title} (page {i + 1})",
             "embeds": [page] if page["fields"] or "footer" in page else []}
            for i, page in enumerate(pages)]


def message_text(messages: list) -> str:
    """Plain-text view of the payloads, for the run log."""
    out = []
    for m in messages:
        out.append(m.get("content", ""))
        for e in m.get("embeds", []):
            out.append(e.get("description", ""))
            for f in e.get("fields", []):
                out += [f["name"], f["value"]]
            out.append(e.get("footer", {}).get("text", ""))
    return "\n".join(x for x in out if x)


def triage_footer(state: dict, now: datetime) -> str:
    stamp = state.get("last_finished_run") or state.get("last_run")
    try:
        last = datetime.strptime(stamp, "%Y/%m/%d %H:%M:%S").replace(tzinfo=SGT)
    except (TypeError, ValueError):
        return ""
    when = f"{last:%H:%M}" if last.date() == now.date() else f"{last:%d %b %H:%M}"
    return f"Triage last ran {when} · {state.get('last_run_failed') or 0} failed"


def health_warnings(state: dict, now: datetime) -> list:
    """Lines that stop a broken triage from looking like a quiet day: it has not
    finished a run lately, or its last run could not file something."""
    out = []
    stamp = state.get("last_finished_run") or state.get("last_run")
    try:
        last = datetime.strptime(stamp, "%Y/%m/%d %H:%M:%S").replace(tzinfo=SGT)
    except (TypeError, ValueError):
        last = None
    if last and now - last > STALE_AFTER:
        hours = int((now - last).total_seconds() // 3600)
        out.append(f"⚠️ Triage has not finished a run since {last:%d %b %H:%M} "
                   f"({hours}h ago), so new mail is not being filed.")
    failed = state.get("last_run_failed") or 0
    if failed:
        out.append(f"⚠️ {failed} email(s) could not be filed on the last triage run.")
    return out


def build_report(report_slot_label: str, state: dict, report_log: dict, now: datetime = None):
    """Build the digest card(s) for emails triaged since the last report.

    Selection is a TIMESTAMP WATERMARK, not a set-difference of two capped
    lists: an email is "new" iff its triaged_at is strictly after the last
    report's watermark. Once the watermark advances past an email it can never
    be selected again — and an email that ages out of the 5000-cap state is
    simply gone. There is no second list to drift out of sync, which is what
    used to re-report old emails (state cap 5000 vs report-log cap 500).

    Returns (discord_payloads, selected_entries, new_watermark, total).
    """
    last_report_ts = report_log.get("last_report_ts") or EPOCH

    entries = [e for e in state.get("processed_ids", []) if isinstance(e, dict)]
    # Fixed-width "%Y/%m/%d %H:%M:%S" stamps sort lexically == chronologically,
    # so a plain string compare is correct (and locale/DST-proof; SGT is fixed).
    # Tie-break AT the watermark: triage persists after every email, so a digest
    # can read a run half-way; an email filed later in the same second carries
    # the watermark's own stamp. It is still new iff it isn't one of the ids the
    # digest(s) already reported at exactly that stamp. Same single watermark
    # mechanism (invariant #8) — this only resolves equal stamps.
    # A log written before this key existed falls back to last_reported_ids (the
    # previous digest's ids — a superset of those at its watermark); with
    # neither key, ties are excluded (the original strict ">" behaviour).
    if "reported_at_watermark" in report_log:
        at_wm, tie_ok = set(report_log.get("reported_at_watermark") or []), True
    elif report_log.get("last_reported_ids"):
        at_wm, tie_ok = set(report_log["last_reported_ids"]), True
    else:
        at_wm, tie_ok = set(), False
    new_entries = [e for e in entries
                   if (e.get("triaged_at") or "") > last_report_ts
                   or (tie_ok and last_report_ts != EPOCH
                       and (e.get("triaged_at") or "") == last_report_ts
                       and e.get("id") not in at_wm)]

    now = now or datetime.now(SGT)
    warnings = health_warnings(state, now)
    footer = triage_footer(state, now)
    if not new_entries:
        colour = AMBER if warnings else GREEN
        summary = ["No new emails since last digest."] + warnings
        return (card_messages(report_slot_label, summary, colour, [], footer),
                [], last_report_ts, 0)

    # Heal any selected entry missing sender/subject (rare header-strip race at
    # triage time). Read-only; loud. Merge healed values onto a working copy.
    missing = [e["id"] for e in new_entries if not e.get("from") or not e.get("subject")]
    if missing:
        print(f"  [heal] {len(missing)} selected entr(ies) missing from/subject — "
              f"fetching from Gmail API (triage should have stored these)...", file=sys.stderr)
    healed = heal_metadata(missing)

    action_msgs, readlater_msgs, autofiled_msgs, unsure_count = [], [], [], 0
    for e in new_entries:
        h = healed.get(e["id"], {})
        row = {"id": e["id"],
               "from": e.get("from") or h.get("from", ""),
               "subject": e.get("subject") or h.get("subject", "")}
        cat = e.get("category", "")
        if cat == "Action":
            action_msgs.append(row)
        elif cat == "ReadLater":
            readlater_msgs.append(row)
        elif cat == "Auto-filed":
            autofiled_msgs.append(row)
        elif cat == "VIP":
            # VIP is a flag, never a standalone category, but a re-encountered
            # already-labeled VIP email can carry it — surface under Action.
            action_msgs.append(row)
        elif cat == "Unsure":
            unsure_count += 1   # asked in Discord separately; not a digest row
        # empty category (legacy/orphan) is intentionally not rendered
        if cat not in ("Unsure", "") and not row["from"] and not row["subject"]:
            print(f"  [warn] blank row for {e['id']} (cat={cat!r}) after heal — "
                  f"rendering placeholder.", file=sys.stderr)

    # Footer total now equals the sum of the rendered sections (Action +
    # Read Later + Auto-filed). Unsure is surfaced as its own count so the math
    # always reconciles (old code set total = len(new) which silently included
    # Unsure/empty and never matched the section counts).
    total = len(action_msgs) + len(readlater_msgs) + len(autofiled_msgs)

    counts = (f"🔴 {len(action_msgs)} action    🟡 {len(readlater_msgs)} later    "
              f"⚪ {len(autofiled_msgs)} filed")
    if unsure_count:
        counts += f"    ❓ {unsure_count} unsure"
    colour = RED if action_msgs else AMBER if warnings else GREEN
    sections = [(name, [_line(i, m) for i, m in enumerate(msgs, 1)] or [empty])
                for name, msgs, empty in (
                    ("🔴 Action — Needs Attention Today", action_msgs, "No urgent emails."),
                    ("🟡 Read Later", readlater_msgs, "No important emails."),
                    ("⚪ Auto-filed", autofiled_msgs, "No junk emails."))]
    report = card_messages(report_slot_label, [counts] + warnings, colour, sections, footer)

    # New watermark = the max stamp actually included, so a triage run racing
    # this digest (a later stamp not yet read) is picked up next time, never
    # skipped. Strictly > selection means this batch is never re-shown.
    new_watermark = max(e.get("triaged_at") or EPOCH for e in new_entries)
    return report, new_entries, new_watermark, total

def advance_watermark(report_log: dict, new_entries: list, new_watermark: str) -> dict:
    """The post-send watermark update (the only writer of the selection state).
    last_report_ts = newest stamp shown; reported_at_watermark = ids already shown
    AT that stamp (the tie-break build_report honors), accumulated while the
    watermark stays on the same second."""
    prev_ts = report_log.get("last_report_ts") or EPOCH
    wm = max(prev_ts, new_watermark)
    at_wm = [e["id"] for e in new_entries if e.get("triaged_at") == wm]
    out = dict(report_log)
    out["last_report_ts"] = wm
    if wm == prev_ts:
        # Same second as before: carry the prior ties forward. They come from the
        # key, else (legacy log) from last_reported_ids — the SAME fallback
        # build_report uses. With neither, the set of ids already shown at wm is
        # unknown, so stay strict and do not start tracking (gate lap 2: seeding
        # from [] re-reported every tie on the next digest).
        if "reported_at_watermark" in report_log:
            prior = report_log.get("reported_at_watermark") or []
        elif report_log.get("last_reported_ids"):
            prior = report_log["last_reported_ids"]
        else:
            prior = None
        if prior is None:
            out.pop("reported_at_watermark", None)
        else:
            out["reported_at_watermark"] = list(dict.fromkeys(list(prior) + at_wm))[-1000:]
    else:
        out["reported_at_watermark"] = at_wm[-1000:]   # wm advanced: fully known
    # Kept for debugging/inspection only — NOT used for selection.
    out["last_reported_ids"] = [e["id"] for e in new_entries][-500:]
    return out

# ─── Discord delivery ─────────────────────────────────────────────────────

def send_discord(payload: dict):
    env = load_env()
    bot_token = env.get("DISCORD_BOT_TOKEN", "")
    if not bot_token:
        print("ERROR: DISCORD_BOT_TOKEN not found in .env")
        return False

    import requests
    # Retry ONCE, only where the message cannot already exist: HTTP 429 (honor
    # retry_after) and a connection error before the request was sent. No retry on
    # a read timeout / 5xx — Discord may have created it, a re-POST would duplicate.
    for attempt in range(2):
        try:
            resp = requests.post(
                f"https://discord.com/api/v10/channels/{DISCORD_CHANNEL}/messages",
                headers={
                    "Authorization": f"Bot {bot_token}",
                    "Content-Type": "application/json",
                    "User-Agent": "DiscordBot (hermes-agent/1.0)",
                },
                json={**payload, "allowed_mentions": {"parse": []}},
                timeout=15
            )
        except requests.exceptions.ConnectionError as e:
            # Retry only if the request provably never reached Discord (connect
            # timeout / DNS / refused); a reset after sending could duplicate.
            never_sent = isinstance(e, requests.exceptions.ConnectTimeout) or any(
                k in repr(e) for k in ("NewConnectionError", "NameResolutionError",
                                       "Failed to resolve", "Connection refused"))
            if attempt == 0 and never_sent:
                time.sleep(2)
                continue
            print(f"  [discord] Failed: {e}")
            return False
        except Exception as e:
            print(f"  [discord] Failed: {e}")
            return False
        if resp.status_code == 429 and attempt == 0:
            try:
                wait = float(resp.json().get("retry_after", 1))
            except Exception:
                wait = 1.0
            time.sleep(min(wait, 10) + 0.25)
            continue
        if 200 <= resp.status_code < 300:
            try:
                msg_id = resp.json().get("id", "unknown")
            except Exception:
                msg_id = "unknown"
            print(f"  [discord] Report sent successfully (msg_id={msg_id}).")
            return True
        print(f"  [discord] HTTP {resp.status_code}: {resp.text[:200]}")
        return False
    return False

# ─── Main ─────────────────────────────────────────────────────────────────

def main():
    now_sgt = datetime.now(SGT)

    # Determine slot label
    hour = now_sgt.hour
    if hour == 7:
        slot_label = "7:10 AM SGT"
    elif hour == 13:
        slot_label = "1:10 PM SGT"
    elif hour == 19:
        slot_label = "7:10 PM SGT"
    else:
        slot_label = now_sgt.strftime("%-I:%M %p SGT")
        print(f"[{now_sgt.strftime('%Y-%m-%d %H:%M:%S SGT')}] Report script called at unexpected hour ({hour})")

    print(f"[{now_sgt.strftime('%Y-%m-%d %H:%M:%S SGT')}] Generating {slot_label} report...")

    state = load_state()
    report_log = load_report_log()
    report, new_entries, new_watermark, total = build_report(slot_label, state, report_log)

    print(f"  Report preview:\n{message_text(report)[:500]}")
    print(f"  Total triaged: {total} emails")

    if total == 0 and not new_entries:
        print("  No new emails to report since last digest.")

    # All pages or nothing: a failed page leaves the watermark, so the next
    # digest sends the whole batch again.
    success = all(send_discord(payload) for payload in report)

    if success:
        # Advance the watermark to the newest stamp we just reported. Because
        # selection is "triaged_at > watermark", nothing in this batch can be
        # re-selected. No second capped list to drift — the old re-report bug
        # (state cap 5000 vs report-log cap 500) is structurally impossible now.
        save_report_log(advance_watermark(load_report_log(), new_entries, new_watermark))
    else:
        # deliver: local → the scheduler pushes NO alert for this job; the full
        # report goes into the saved run output and a non-zero exit marks the run
        # failed (last_status=error). The watermark did not move, so the next
        # digest re-includes these emails.
        print("  [discord] DELIVERY FAILED — full digest follows; it will be re-included next slot.")
        print(message_text(report))
        print(f"[{datetime.now(SGT).strftime('%Y-%m-%d %H:%M:%S SGT')}] Report FAILED.")
        sys.exit(1)

    print(f"[{datetime.now(SGT).strftime('%Y-%m-%d %H:%M:%S SGT')}] Report complete.")

if __name__ == "__main__":
    main()
