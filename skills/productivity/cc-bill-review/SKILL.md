---
name: cc-bill-review
category: productivity
version: 3.8.1
description: Review OCBC credit card statements (cards 5999 / 7008) — import the bill PDFs, flag high-value / foreign / annual-fee / new-merchant charges, handle "approve #…" and "one-off #…" replies, and send automatic payment-due reminders.
triggers:
  - "review my credit card bill"
  - "credit card statement review"
  - "cc bill review"
  - "parse credit card statement"
  - "card statement"
---

## ⚡ Agent Operating Contract (READ FIRST)

You are a **router**: run ONE script. For steps 1–3 below, its one-line stdout is
written for the user and IS your whole reply — send it exactly as printed, nothing
before or after; don't look into it (no session search, logs or file reads). The
scripts post to Discord themselves (to the current thread — no id needed). Never
hand-write a review, never paste merchant names, never query or edit the DB yourself.
Use the terminal tool (not `execute_code`) with a **300 s timeout** for every command below.

```bash
cd ~/.hermes/skills/productivity/cc-bill-review    # ALWAYS run from here
```

1. **Statement PDF(s) uploaded** → one command imports AND posts the review:
   ```bash
   python3 scripts/import_and_review.py --post <pdf1> [<pdf2> ...]
   ```
   Exit **3** → run the SAME command once more (safe: re-import replaces, delivered
   parts are de-duplicated) and reply with that run's line. Exit **4** → re-run it once
   with `/usr/bin/python3`. Any other exit → reply with the line. Never use `execute_code`.
2. **The user replies about merchants** ("approve #18 #53", "approve all", "one-off all",
   "ignore #140", …) → pass
   their message verbatim on stdin, in a QUOTED heredoc (so the shell can't alter `$`,
   backticks or quotes):
   ```bash
   python3 scripts/approve.py --post - <<'CCBR_EOF'
   <the user's message, exactly>
   CCBR_EOF
   ```
   The script refuses (and tells the user) anything ambiguous — negations, "don't",
   two actions, questions, amounts, unknown words. Don't rephrase the reply for it.
   Whatever the exit code, reply with its line and never re-run it (a re-run would
   apply the reply twice or hide what the first run did).
   "Ignore", "exclude", "one-off" or "one-time" is **never** approval — never write an
   `approve` or `one-off` command yourself. If an UPLOAD message also asks to leave out trip
   or one-time merchants, do step 1 only: the posted review already says how.
3. **"Show me the unapproved / new merchants"** → `python3 scripts/review.py --merchants-only --post`
   ("approve all" afterwards approves exactly that list). **Re-show the latest
   review** → `python3 scripts/review.py --post`. Reply with its line, whatever the exit code.
4. **"Why is X flagged as new?"** → `python3 scripts/find_duplicate_merchants.py` and
   show the user its clusters + raw evidence; merging two names moves an approval, so
   the USER decides (recipe: `references/duplicate-merchant-sweep.md`).
5. **Reminders are fully automatic** (daily no-agent cron) — never run, pause or
   edit them yourself.

**Hard rules:** never auto-approve (the user is the sole source of truth); `ANNUAL FEE`
is always flagged and never approvable; never `DELETE FROM merchants` (it wipes
approvals); never write a review, a confirmation or merchant names into your reply
yourself (you drop the `\*` escapes in names like `SMP**JUNG` and corrupt the formatting).

## What the review looks like

One Discord post: a header (month, due date, two-card total), one card per statement (yellow =
something needs the user, green = nothing to do; sections for new / still-unapproved merchants,
high-value, annual fee, foreign) and a small note tile (unapproved from other statements,
reminder status). Parser warnings and failed uploads sit above the header. Print-only runs, the
merchant list and approval confirmations are plain text.

## What the review flags

| Flag | Condition |
|------|-----------|
| 🔴 High-value | debit > S$100 (not system rows, not the annual fee — it has its own section) |
| 🌍 Foreign | country ≠ SG/blank, or a `FOREIGN CURRENCY` marker in the raw description (shows e.g. `SG · USD 10.00`) |
| 💳 Annual Fee | any `ANNUAL FEE` debit — always shown; "call bank to reverse" unless a matching waiver / reversal credit is already on a statement |
| 🆕 New / 🔁 previously-seen | unapproved merchants on this statement (new = first ever seen this month) |

Every charge is shown — a same-day repeat charge (two coffees, or a double charge)
appears twice. System rows (payments, rebates, FX fees, NETS top-ups), refund-only
merchants and merchants marked one-off (until they charge again in a later statement) never
appear in approval lists.

**Approval replies** (`approve.py`): `approve #18 #53` · `approve #9-12` · `approve all`
(= everything still unapproved in the list last posted in this thread) · `approve all new`
(review lists only) · `approve all 5999` · `approve all 5999 except #18` · `approve all 6`
(refused unless "all" covers 6) · `approve all backlog` (every month) · `one-off #18` /
`one-off all` (trip or one-time buy: not approved, off the lists until it charges again;
also "ignore" / "skip") · `unapprove #18` · `unapprove all` · `reject #18` (= keep flagged)
· `hide #99` (bank/system rows only, by id). `approve all` and ranges leave out anything
the user rejected, un-approved by id or marked one-off. After two separate uploads, `approve all`
covers the latest review only — approve the earlier one's ids explicitly. A merchant left
unapproved shows in a review again only when it charges again (the review counts the rest);
"show me the unapproved merchants" lists them all. Never use emoji reactions.

## Reminders (cron `7b68c1ef7afe`, daily 09:00, no-agent, `deliver: local`)

`~/.hermes/scripts/cc_payment_reminder.py` posts to #alerts (`1499972245437550602`),
@-mentioning the account holder. Per card and cycle: one reminder 3 days before the due
date (sent late on due−2/−1 if that run failed or the statement came late) and one on
the due date (sent as **OVERDUE** up to 2 days later if missed). Cards with the same due
date share one message. Before sending, OCBC's bill-payment emails in Gmail are checked
(`scripts/payments.py`): a paid card gets a "bill has been paid" update (no mention) and
nothing more that cycle; a part payment is reminded for the balance; if Gmail can't be
read the reminder goes out as usual. S$0 statements never ping. Failures self-alert and
turn the job red; the upload/approval confirmation then
shows 🚨 (it reads `last_status`/`failure_streak` from `~/.hermes/cron/jobs.json`).
A new statement turns a manual pause (`config.reminders_disabled = '1'`) back off.
From the 8th of a month, a card with no statement for that month gets one "share the PDF"
note (mentioned) per month, for up to 3 months.
**Never `hermes cron create`** (a duplicate double-sends) — edit with
`hermes cron edit 7b68c1ef7afe …`.

## Manual / maintenance

```bash
python3 scripts/selftest.py                                   # regression suite (all must pass)
python3 ~/.hermes/scripts/cc_payment_reminder.py --dry-run    # what the cron would send today
python3 scripts/reminder.py                                   # same, read-only
python3 scripts/review.py [--all|--card 5999|--month 2026-09] # print only — inside a Discord
                                                              # session this pauses "approve all"
                                                              # until a list is posted again
```

## References

| File | Read when |
|------|-----------|
| `references/developer-guide.md` | Changing any code: layout, flow, schema, normalization, parser quirks, delivery, testing |
| `references/duplicate-merchant-sweep.md` | A merchant is wrongly flagged new (OCBC renamed it) — verify + merge recipe |
| `references/parse-ocbc-errors.md` | A statement fails to parse / parser warnings |
| `references/merchant-approval-enhancement.md` | Planning a full DB rebuild (approvals must be saved first) |
| `references/reminder-lifecycle.md`, `references/row-num-migration.sql` | History only (pre-v3 reminder design; a one-time May-2026 migration) |
| `CHANGELOG.md` | Why a rule exists — every past bug and fix |
