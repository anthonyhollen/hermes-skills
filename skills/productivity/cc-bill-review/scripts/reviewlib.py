#!/usr/bin/env python3
"""
Shared review logic for cc-bill-review — the single source of truth for every
"what should be flagged" query and how it is rendered.

`review.py`, `import_and_review.py`, and `approve.py` all import from here so
the numbering shown in a review is the *same* numbering `approve.py` resolves
later. The fraud-signal queries (high-value / foreign / new-merchant) and the
de-duplication rules live in one place instead of being copy-pasted (and
drifting) across scripts.

Key correctness rules baked in here:
  * Every charge is shown. `row_num > 0` rows are real, billed repeat charges
    (same date, merchant and amount — e.g. two coffees); statement totals only
    reconcile with them. They used to be filtered out as "page-break
    duplicates", which hid double charges (fixed 2026-10).
  * The new-/unapproved-merchant list is GROUPED BY merchant — one row per
    unique merchant, never one row per transaction (the old bug).
  * Approval is keyed on the stable `merchant_uid`, so an id printed today is
    the same id `approve.py` acts on tomorrow.
  * "New this cycle" = the merchant's earliest-ever statement month equals this
    statement's month (i.e. genuinely first-seen) — the real fraud signal.
  * Foreign = country_code not SG/blank OR the description carries a
    "FOREIGN CURRENCY" marker (catches USD-billed-by-SG-entity charges that
    OCBC tags with country SG).
"""
from __future__ import annotations

import re

REVIEW_AMOUNT_THRESHOLD = 100.0  # SGD — flag transactions above this

MONTH_NAMES = {
    "01": "Jan", "02": "Feb", "03": "Mar", "04": "Apr",
    "05": "May", "06": "Jun", "07": "Jul", "08": "Aug",
    "09": "Sep", "10": "Oct", "11": "Nov", "12": "Dec",
}

# Bank/system entries — never a "merchant" needing approval, never a fraud
# signal. Matched against merchant_normalized with LIKE.
_SYSTEM_LIKE = (
    "%PAYMENT%INTERNET%",
    "%NETS FLASHPAY TOPUP%",
    "%CASH REBATE%",
    "%CCY CONVERSION FEE%",
)

# ANNUAL FEE is a flag-only item: it is ALWAYS surfaced in its own review
# section (so the user calls the bank to reverse it) and must NEVER appear in
# an approval list or be approvable/hideable. Covers "ANNUAL FEE 516.87" and
# "ANNUAL FEE REVERSAL".
_ANNUAL_LIKE = ("%ANNUAL FEE%",)

CARD_NAMES = {"5999": "365 (5999)", "7008": "90°N (7008)"}

# Discord card colours and limits (characters counted as UTF-16 units, to be safe).
_NEEDS_YOU, _ALL_CLEAR, _NOTE = 0xFEE75C, 0x57F287, 0x99AAB5
_FIELD_MAX, _FIELDS_PER_EMBED, _EMBEDS_PER_MESSAGE, _EMBED_TEXT_MAX = 1024, 25, 10, 6000
_GAP = "\n\u2800"   # blank line between sections (Braille blank; \u200b still looks cramped on iOS)
_FOOTER = "approve #id · approve all · one-off #id (trip / one-time buy) · one-off all"

# What never belongs in a merchant approval list (a/b sections, approve all).
_APPROVAL_EXCLUDE = _SYSTEM_LIKE + _ANNUAL_LIKE

APPROVE_HINT = ("→ Reply `approve #<id> [#<id> ...]` (e.g. `approve #18 #53`), "
                "`approve #<a>-<b>`, `approve all`, or `approve all except #<id>`. For a trip "
                "or one-time buy, `one-off #<id>` or `one-off all` clears it without "
                "approving. Anything left unapproved shows in a review again when it charges "
                "you again.")


def _like_not(column: str, patterns) -> str:
    """Build an `AND column NOT LIKE ?` clause fragment for each pattern."""
    return "".join(f" AND {column} NOT LIKE '{p}'" for p in patterns)


def display_ym(ym: str) -> str:
    y, m = ym.split("-")
    name = MONTH_NAMES.get(m)
    return f"{name} {y}" if name else ym


# ---------------------------------------------------------------------------
# Fraud-signal queries (per transaction)
# ---------------------------------------------------------------------------
def high_value(cur, card: str, ym: str) -> list:
    cur.execute(
        f"""
        SELECT txn_date, merchant_normalized, amount, country_code
        FROM transactions
        WHERE card_suffix=? AND year_month=?
          AND amount > 0 AND amount > ?
          {_like_not('merchant_normalized', _SYSTEM_LIKE)}
          {_like_not('merchant_normalized', _ANNUAL_LIKE)}
        ORDER BY amount DESC
        """,
        (card, ym, REVIEW_AMOUNT_THRESHOLD),
    )
    return cur.fetchall()


def foreign(cur, card: str, ym: str) -> list:
    """Foreign = country not SG/blank, OR a FOREIGN CURRENCY marker in the raw
    description (USD charges billed by SG-registered entities are tagged SG; the
    marker is checked on merchant_raw because canonical names drop it)."""
    cur.execute(
        f"""
        SELECT txn_date, merchant_normalized, amount, country_code, merchant_raw
        FROM transactions
        WHERE card_suffix=? AND year_month=?
          AND amount > 0
          AND (
                (COALESCE(country_code, '') NOT IN ('SG','') )
             OR (merchant_raw LIKE '%FOREIGN CURRENCY%')
             OR (merchant_normalized LIKE '%FOREIGN CURRENCY%')
          )
          {_like_not('merchant_normalized', ('%CCY CONVERSION FEE%',))}
        ORDER BY txn_date, id
        """,
        (card, ym),
    )
    return cur.fetchall()


_FX_RE = re.compile(r"FOREIGN CURRENCY\s+([A-Z]{3})\s+([\d,]+(?:\.\d{1,3})?)\b")


def fx_detail(raw: str | None) -> str:
    """'USD 10.00' from a raw 'FOREIGN CURRENCY USD 10.00' marker, else ''."""
    m = _FX_RE.search(raw or "")
    return f"{m.group(1)} {m.group(2)}" if m else ""


def annual_fee(cur, card: str, ym: str) -> list:
    cur.execute(
        """
        SELECT txn_date, merchant_normalized, amount
        FROM transactions
        WHERE card_suffix=? AND year_month=?
          AND merchant_normalized LIKE '%ANNUAL FEE%'
          AND amount > 0
        ORDER BY txn_date, id
        """,
        (card, ym),
    )
    return cur.fetchall()


ANNUAL_REVERSAL_MONTHS = 3   # a waiver can land on a later statement than the fee


def annual_fee_reversals(cur, card: str, ym: str) -> list:
    """For each annual-fee debit of this statement (in `annual_fee` order), the date
    of the waiver / reversal credit that cancels it, or None. All of the card's fees
    are matched oldest first, so one credit never cancels two of them."""
    def month(value: str) -> int:
        y, m = map(int, value.split("-"))
        return y * 12 + m - 1

    rows = cur.execute(
        "SELECT year_month, txn_date, amount FROM transactions WHERE card_suffix=? "
        "AND merchant_normalized LIKE '%ANNUAL FEE%' ORDER BY year_month, txn_date, id",
        (card,)).fetchall()
    credits = [(month(y), d, a) for y, d, a in rows if a < 0]
    out = []
    for y, _d, amount in rows:
        if amount <= 0:
            continue
        at = month(y)
        hit = next((c for c in credits if at <= c[0] <= at + ANNUAL_REVERSAL_MONTHS
                    and abs(c[2] + amount) < 0.005), None)
        if hit:
            credits.remove(hit)
        if y == ym:
            out.append(hit[1] if hit else None)
    return out


# ---------------------------------------------------------------------------
# Merchant approval lists (de-duplicated — one row per unique merchant)
# ---------------------------------------------------------------------------
def latest_debit_ym(cur, card: str, name: str) -> str | None:
    """The latest statement month in which this merchant charged the card."""
    return cur.execute(
        "SELECT MAX(year_month) FROM transactions WHERE card_suffix=? AND "
        "merchant_normalized=? AND amount > 0", (card, name)).fetchone()[0]


def is_dismissed(cur, card: str, name: str, through: str | None) -> bool:
    """True while a merchant marked one-off (`dismissed_through`) has not charged
    the card in any later statement."""
    return bool(through) and (latest_debit_ym(cur, card, name) or "") <= through


def unapproved_in_statement(cur, card: str, ym: str, only_new: bool = False) -> list:
    """Unique unapproved merchants that appear in this statement (minus those
    marked one-off up to this statement or a later one).

    Returns rows: (merchant_uid, merchant_normalized, n_txns, total, ccy,
    first_seen, is_new) where is_new == 1 iff this statement is the merchant's
    earliest-ever statement month for this card.
    """
    rows = cur.execute(
        f"""
        SELECT m.merchant_uid,
               t.merchant_normalized,
               COUNT(*)                AS n_txns,
               SUM(t.amount)           AS total,
               MAX(t.country_code)     AS ccy,
               m.first_seen,
               CASE WHEN (
                   SELECT MIN(t2.year_month) FROM transactions t2
                   WHERE t2.card_suffix = t.card_suffix
                     AND t2.merchant_normalized = t.merchant_normalized
               ) = t.year_month THEN 1 ELSE 0 END AS is_new
        FROM transactions t
        LEFT JOIN merchants m
          ON t.card_suffix = m.card_suffix
         AND t.merchant_normalized = m.merchant_normalized
        WHERE t.card_suffix=? AND t.year_month=?
          AND COALESCE(m.approved, 0) = 0
          AND t.amount > 0
          AND COALESCE(m.dismissed_through, '') < t.year_month
          {_like_not('t.merchant_normalized', _APPROVAL_EXCLUDE)}
        GROUP BY m.merchant_uid, t.merchant_normalized
        ORDER BY is_new DESC, total DESC
        """,
        (card, ym),
    ).fetchall()
    if only_new:
        rows = [r for r in rows if r["is_new"] == 1]
    return rows


def all_unapproved(cur, card: str | None = None) -> list:
    """Every currently-unapproved merchant (across all statements), deduped.
    It needs a real charge (a refund alone never asks for approval), and one
    marked one-off returns only when it charges again in a later statement.

    This backs the on-demand "show me the full list to approve" command.
    Returns rows: (merchant_uid, card_suffix, merchant_normalized, txn_count,
    total_spent, first_seen, last_seen).
    """
    where = ("WHERE COALESCE(approved,0) = 0 AND EXISTS (SELECT 1 FROM transactions t "
             "WHERE t.card_suffix = merchants.card_suffix AND t.merchant_normalized = "
             "merchants.merchant_normalized AND t.amount > 0 AND t.year_month > "
             "COALESCE(merchants.dismissed_through, ''))")
    params: tuple = ()
    if card:
        where += " AND card_suffix=?"
        params = (card,)
    return cur.execute(
        f"""
        SELECT merchant_uid, card_suffix, merchant_normalized,
               txn_count, total_spent, first_seen, last_seen
        FROM merchants
        {where}
          {_like_not('merchant_normalized', _APPROVAL_EXCLUDE)}
        ORDER BY card_suffix, merchant_uid
        """,
        params,
    ).fetchall()


def backlog_note(cur, cards, shown: list[dict]) -> str:
    """One line for a review: unapproved merchants of these cards that it doesn't
    list (they didn't charge on the statements shown). '' if there are none."""
    listed = {m["uid"] for m in shown}
    n = sum(1 for c in sorted(set(cards)) for r in all_unapproved(cur, c)
            if r["merchant_uid"] not in listed)
    if not n:
        return ""
    return (f"📋 {n} more merchant{'s are' if n > 1 else ' is'} still unapproved from "
            f"other statements — ask for the merchant list.")


def latest_yms(cur, card: str | None = None) -> list[tuple[str, str]]:
    """Return [(card_suffix, latest_year_month)] — the statements the routine
    review shows. `approve all` is scoped to these so it only touches what the
    user just saw."""
    sql = "SELECT card_suffix, MAX(year_month) FROM statements"
    params: tuple = ()
    if card:
        sql += " WHERE card_suffix=?"
        params = (card,)
    sql += " GROUP BY card_suffix ORDER BY card_suffix"
    return [(r[0], r[1]) for r in cur.execute(sql, params).fetchall()]


# ---------------------------------------------------------------------------
# Rendering (Discord markdown — matches SKILL.md formatting rules)
# ---------------------------------------------------------------------------
def say(line) -> None:
    """The ONLY way an entry script writes its reply to stdout: ONE line, whitespace
    collapsed (a Cloudflare HTML error body in `detail` must not become a multi-line
    reply). The agent sends this line to the user as its whole answer (SKILL.md) —
    so it is written for the user: no thread ids, no instructions to the agent.
    Any 17–20-digit Discord id that slips in (an exception text) is masked."""
    import re
    print(re.sub(r"(?<!\d)\d{17,20}(?!\d)", "[id]", " ".join(str(line).split())))


def brief(detail) -> str:
    """A delivery error for the reply line: HTML tags dropped, one line, capped.
    `<urlopen error [Errno -3] …>` is a reason, not a tag — unwrapped first."""
    import re
    text = re.sub(r"<urlopen error (.*?)>", r"\1", str(detail))
    return " ".join(re.sub(r"</?[A-Za-z!][^>]*>", " ", text).split())[:160]


def why(exc: BaseException) -> str:
    """'TypeName: first sentence of the message' (just the name if it has none)."""
    text = " ".join(str(exc).split()).split(". ")[0].rstrip(".")
    return f"{type(exc).__name__}: {text}" if text else type(exc).__name__


MERGED_IDS_KEY = "merged_merchant_ids"   # {"18": 109} — written by migrate_identities


def merged_into(conn, uid: int) -> int | None:
    """The id a deleted merchant id was merged into (None if it never existed)."""
    import json
    row = conn.execute("SELECT value FROM config WHERE key=?", (MERGED_IDS_KEY,)).fetchone()
    try:
        new = json.loads(row[0]).get(str(uid)) if row else None
        return int(new) if new is not None else None
    except (ValueError, TypeError, AttributeError):
        return None


def esc_md(s: str) -> str:
    """Make untrusted text (merchant names from the bank PDF) inert in Discord.

    OCBC masks merchant names with `**` (e.g. `SMP**JUNG SUNG HAIR`). Interpolated
    raw into a review, a stray `**` corrupts Discord's bold parsing for the rest of
    the message — bolding pairs shift and the two card sections render
    inconsistently. Escaping at render time keeps the stored merchant name intact.
    Also defangs (with a zero-width space) masked links `](`, autolinks `://`,
    spoilers `||` and `<@id>` / `<#id>` / `<t:…>` / `<:emoji:>` tokens; pings are
    additionally blocked server-side (`allowed_mentions` in discord_post.py).
    """
    zw = "\u200b"
    s = (s.replace("\\", "\\\\")
          .replace("*", "\\*")
          .replace("_", "\\_")
          .replace("~", "\\~")
          .replace("`", "\\`"))
    s = s.replace("](", "]" + zw + "(").replace("://", ":" + zw + "//")
    s = s.replace("||", "|" + zw + "|")
    s = re.sub(r"<(?=[@#:at]|/)", "<" + zw, s)
    return s


def _uid(m) -> str:
    return f"#{m['merchant_uid']}" if m["merchant_uid"] is not None else "#?"


def card_data(cur, card: str, ym: str, stmt_date: str, due_date: str,
              total_due: float) -> dict:
    """Everything one card/month review shows. The text and the tile renderer both
    read this, so they can't disagree. "shown" lists {"uid", "new", "ym"} for every
    merchant id displayed — the set `approve all` acts on (see approve.py)."""
    fees = annual_fee(cur, card, ym)
    merchants = unapproved_in_statement(cur, card, ym)
    return {
        "card": card, "ym": ym, "stmt_date": stmt_date, "due_date": due_date,
        "total": total_due,
        "hv": high_value(cur, card, ym),
        "fees": list(zip(fees, annual_fee_reversals(cur, card, ym))) if fees else [],
        "fg": foreign(cur, card, ym),
        "new": [m for m in merchants if m["is_new"] == 1],
        "seen": [m for m in merchants if m["is_new"] == 0],
        "shown": [{"uid": m["merchant_uid"], "new": m["is_new"] == 1, "ym": ym}
                  for m in merchants if m["merchant_uid"] is not None],
    }


def render_statement_ex(cur, card: str, ym: str, stmt_date: str, due_date: str,
                        total_due: float, with_hint: bool = True):
    """Render one card/month review block as text (print-only runs, and the fallback
    if Discord rejects the tiles). Returns (lines, shown) — see `card_data`."""
    d = card_data(cur, card, ym, stmt_date, due_date, total_due)
    out = [
        f"### 💳 {card} - {display_ym(ym)}",
        f"Statement date: {stmt_date}",
        f"Due: **{due_date}**",
        f"Total due: **S${total_due:,.2f}**",
        "",
    ]

    hv = d["hv"]
    if hv:
        out.append("**🔴 High-value (>$100):**")
        for txn_dt, merchant, amt, ccy in hv:
            # Every high-value row is bolded: the section is ">$100", so bolding
            # only the >$200 subset rendered the same list inconsistently.
            ccy_suffix = f" | {ccy}" if ccy else ""
            out.append(f"  {txn_dt} | **S${amt:,.2f}** | {esc_md(merchant)}{ccy_suffix}")
        out.append("")

    af = d["fees"]
    if af:
        out.append("**💳 Annual Fee — already reversed, nothing to do:**"
                   if all(when for _fee, when in af)
                   else "**💳 Annual Fee — call bank to reverse:**")
        for (txn_dt, merchant, amt), when in af:
            done = f" — ✅ reversed on {when}" if when else ""
            out.append(f"  {txn_dt} | S${amt:,.2f} | {esc_md(merchant)}{done}")
        out.append("")

    fg = d["fg"]
    if fg:
        out.append("**🌍 Foreign transactions:**")
        for txn_dt, merchant, amt, ccy, raw in fg:
            fx = fx_detail(raw)
            fx_s = f" · {fx}" if fx else ""
            out.append(f"  {txn_dt} | S${amt:,.2f} | {esc_md(merchant)} | {ccy or '??'}{fx_s}")
        out.append("")

    new, seen, shown = d["new"], d["seen"], d["shown"]

    if new:
        out.append("**🆕 NEW merchants — never seen before:**")
        for m in new:
            ccy_suffix = f" | {m['ccy']}" if m["ccy"] and m["ccy"] != "SG" else ""
            out.append(
                f"  `{_uid(m)}` {esc_md(m['merchant_normalized'])} | "
                f"{m['n_txns']}x | S${m['total']:,.2f}{ccy_suffix}"
            )
        out.append("")
    if seen:
        out.append(f"**🔁 Previously-seen, still unapproved ({len(seen)}):**")
        for m in seen:
            out.append(
                f"  `{_uid(m)}` {esc_md(m['merchant_normalized'])} | "
                f"{m['n_txns']}x | S${m['total']:,.2f}"
            )
        out.append("")

    if new or seen:
        if with_hint:
            out.append(APPROVE_HINT)
            out.append("")
    elif hv or af or fg:
        # There are fraud-signal flags but nothing to approve — say so
        # explicitly so an empty approval list never reads as "nothing happened".
        out.append("🆕 New merchants to approve: **none** — nothing on this "
                   "statement is waiting for approval. ✅")
        out.append("")

    if not (hv or af or fg or new or seen):
        out.append("✅ No flags this month — nothing high-value, foreign, or "
                   "waiting for approval.")
        out.append("")

    return out, shown


def render_statement(cur, card: str, ym: str, stmt_date: str, due_date: str,
                     total_due: float) -> list[str]:
    """Render one card/month review block. Returns a list of lines."""
    return render_statement_ex(cur, card, ym, stmt_date, due_date, total_due)[0]


# ---------------------------------------------------------------------------
# Tiles: the posted review — one Discord card (embed) per statement
# ---------------------------------------------------------------------------
def _units(text: str) -> int:
    return len(text) + sum(1 for c in text if ord(c) > 0xFFFF)


def _day(iso: str) -> str:
    """'2026-11-05' -> '05 Nov' (anything else is shown as it is)."""
    name = MONTH_NAMES.get(iso[5:7])
    return f"{iso[8:10]} {name}" if name else iso


def _due_label(due_date: str) -> str:
    """'24-12-2026' -> '24 Dec'."""
    parts = due_date.split("-")
    name = MONTH_NAMES.get(parts[1]) if len(parts) == 3 else None
    return f"{int(parts[0])} {name}" if name else due_date


def _sections(d: dict) -> list:
    """[(heading, lines)] of one card, in the order shown."""
    out = []
    for key, heading in (("new", "🆕 New merchants"), ("seen", "🔁 Seen before, still unapproved")):
        if d[key]:
            out.append((f"{heading} ({len(d[key])})", [
                f"`{_uid(m)}` {esc_md(m['merchant_normalized'])}"
                + (f" · {m['n_txns']}x" if m["n_txns"] > 1 else "")
                + f" · S${m['total']:,.2f}"
                + (f" · {m['ccy']}" if m["ccy"] and m["ccy"] != "SG" else "") for m in d[key]]))
    if d["hv"]:
        out.append(("🔴 High-value (over S$100)", [
            f"{_day(dt)} · **S${amt:,.2f}** · {esc_md(name)}"
            + (f" · {ccy}" if ccy and ccy != "SG" else "") for dt, name, amt, ccy in d["hv"]]))
    if d["fees"]:
        out.append(("💳 Annual fee", [
            f"{_day(dt)} · S${amt:,.2f} · {esc_md(name)} — "
            + (f"✅ reversed {_day(when)}, nothing to do" if when
               else "**call the bank to reverse**")
            for (dt, name, amt), when in d["fees"]]))
    if d["fg"]:
        out.append((f"🌍 Foreign ({len(d['fg'])})", [
            f"{_day(dt)} · S${amt:,.2f} · {esc_md(name)} · {ccy or '??'}"
            + (f" · {fx_detail(raw)}" if fx_detail(raw) else "")
            for dt, name, amt, ccy, raw in d["fg"]]))
    return out


def _field_values(lines: list) -> list:
    """Lines joined into as few field values as Discord's 1024 limit allows. An
    absurdly long line (a mis-parsed name) is wrapped, never cut."""
    out, cur = [], ""
    step = _FIELD_MAX // 2   # even all-emoji pieces stay under the limit
    for line in (ln[i:i + step] for ln in lines for i in range(0, len(ln), step)):
        joined = f"{cur}\n{line}" if cur else line
        if cur and _units(joined) > _FIELD_MAX - _units(_GAP):
            out.append(cur)
            cur = line
        else:
            cur = joined
    return out + [cur] if cur else out


def _embed_units(e: dict) -> int:
    return (_units(e.get("title", "")) + _units(e.get("description", ""))
            + _units(e.get("footer", {}).get("text", ""))
            + sum(_units(f["name"]) + _units(f["value"]) for f in e.get("fields", [])))


def card_embeds(d: dict, show_month: bool = False, show_due: bool = False) -> list:
    """The tile(s) of one card: one, unless the statement is too long for one."""
    title = f"{CARD_NAMES.get(d['card'], d['card'])} — S${d['total']:,.2f}"
    if show_month:
        title += f" · {display_ym(d['ym'])}"
    needs = d["new"] or d["seen"] or any(not when for _fee, when in d["fees"])
    notes = [f"Due **{_due_label(d['due_date'])}**"] if show_due else []
    if not (d["new"] or d["seen"]):
        notes.append("✅ Nothing to approve" if d["hv"] or d["fees"] or d["fg"]
                     else "✅ No flags — nothing high-value, foreign, or waiting for approval")
    first = {"title": title, "color": _NEEDS_YOU if needs else _ALL_CLEAR, "fields": []}
    sections = _sections(d)
    if notes:
        first["description"] = "\n".join(notes) + (_GAP if sections else "")
    out = [first]
    for n, (heading, lines) in enumerate(sections):
        values = _field_values(lines)
        if n < len(sections) - 1:
            values[-1] += _GAP
        for i, value in enumerate(values):
            field = {"name": heading if i == 0 else f"{heading} (continued)", "value": value,
                     "inline": False}
            last = out[-1]
            if last["fields"] and (len(last["fields"]) == _FIELDS_PER_EMBED or _embed_units(last)
                                   + _units(field["name"] + value + _FOOTER) > _EMBED_TEXT_MAX):
                last = {"title": f"{title} (continued)", "color": first["color"], "fields": []}
                out.append(last)
            last["fields"].append(field)
    return out


def review_messages(blocks: list, intro: str = "", tail: str = "") -> list:
    """[(content, embeds)] — one Discord message unless the review is too long.
    `intro` (warnings, failed uploads) goes above the cards, `tail` (backlog count,
    reminder status) in a small tile under them."""
    if not blocks:
        return [("\n\n".join(x for x in (intro, tail) if x), [])]
    months = {b["ym"] for b in blocks}
    dues = {b["due_date"] for b in blocks}
    header = "## 💳 Card Review"
    if len(months) == 1:
        header += f" — {display_ym(blocks[0]['ym'])}"
    if len(dues) == 1:
        header += f"\nDue **{_due_label(blocks[0]['due_date'])}**"
        if len(blocks) == 2 and len(months) == 1:
            header += f" · both cards **S${sum(b['total'] for b in blocks):,.2f}**"
    embeds = [e for b in blocks
              for e in card_embeds(b, show_month=len(months) > 1, show_due=len(dues) > 1)]
    if any(b["shown"] for b in blocks):
        embeds[-1]["footer"] = {"text": _FOOTER}
    if tail:
        embeds.append({"description": tail[:4000], "color": _NOTE})
    groups = [[]]
    for e in embeds:
        if groups[-1] and (len(groups[-1]) == _EMBEDS_PER_MESSAGE or sum(
                map(_embed_units, groups[-1])) + _embed_units(e) > _EMBED_TEXT_MAX):
            groups.append([])
        groups[-1].append(e)
    content = "\n\n".join(x for x in (intro, header) if x)
    return [(content if i == 0 else "", group) for i, group in enumerate(groups)]


# ---------------------------------------------------------------------------
# "What the user was last shown" — `approve all` acts on exactly this set
# ---------------------------------------------------------------------------
LAST_SHOWN_KEY = "last_shown_merchants"


def record_shown(conn, shown: list[dict], source: str, target: str | None = None,
                 blocked: str | None = None) -> None:
    """Persist what a POSTED list displayed, so a later `approve all` touches
    only what the user actually saw. Callers write `blocked="posting in
    progress"` BEFORE posting (a killed run then can't leave an older list live),
    the shown list after a full post, and `blocked=<reason>` after a failed or
    partial post / a print-only run inside an agent session — `approve all` then
    refuses until the list is posted again."""
    import json
    from datetime import datetime
    # Deliberately no merging of an earlier list: after two separate uploads,
    # "approve all" covers only the latest posted review (narrower, never wider —
    # a lap-3 gate probe showed a merge re-approving merchants the user had just
    # un-approved). The user approves the earlier review's ids explicitly.
    payload = {"source": source, "at": datetime.now().isoformat(timespec="seconds"),
               "target": target, "merchants": [] if blocked else list(shown)}
    if blocked:
        payload["blocked"] = blocked
    with conn:
        conn.execute("INSERT INTO config (key, value) VALUES (?, ?) "
                     "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                     (LAST_SHOWN_KEY, json.dumps(payload)))


def last_shown(conn) -> dict | None:
    import json
    row = conn.execute("SELECT value FROM config WHERE key=?", (LAST_SHOWN_KEY,)).fetchone()
    if not row:
        return None
    try:
        data = json.loads(row[0])
        items = data.get("merchants")
        if isinstance(items, list) and all(
                isinstance(it, dict) and isinstance(it.get("uid"), int) for it in items):
            return data
    except (ValueError, AttributeError, TypeError):
        pass
    return {"blocked": "the saved list record is unreadable", "merchants": []}
