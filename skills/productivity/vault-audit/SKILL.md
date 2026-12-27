---
name: vault-audit
category: productivity
version: 1.5.0
description: 'Run the vault audit — check the Obsidian vault for drift against live ground truth (config, cron, installed skills, VIP roster) and fix drift itself; only what it cannot safely decide is reported. Also: clean up MEMORY.md against the vault.'
author: ham
triggers:
  - "audit the vault"
  - "run vault audit"
  - "audit my obsidian vault"
  - "check my obsidian vault"
  - "check the vault is accurate"
  - "vault drift check"
  - "is the vault out of date"
metadata:
  hermes:
    tags: [maintenance, obsidian, memory, accuracy]
    related_skills: [obsidian, hermes-skill-tuneup]
---

# Vault Audit

## Overview
Keeps Ham's Obsidian vault (`~/.hermes/memories/ObsidianHam`, Hermes's long-term memory) accurate by comparing what
the notes claim against live ground truth on the Pi, and updating the notes itself. Ham wants it to need no input from
them. Pure Python, zero LLM tokens.

## When to use
- Ham says "run vault audit", "audit the vault", "check my obsidian vault", "is the vault out of date".
- The weekly cron (Sun 10:30 SGT) runs it automatically and only pings Discord when it changed something or cannot decide something.
- After a config / model / cron / skill change, to confirm the vault caught up.

## How to run
The engine is `~/.hermes/scripts/vault_audit.py` (pure Python, **safe by default**):

| Command | Effect |
|---|---|
| `python3 ~/.hermes/scripts/vault_audit.py` | Detect + print report. **No vault edits, no posting** (it does log the run to the recurrence state). |
| `python3 ~/.hermes/scripts/vault_audit.py --fix` | Also apply the auto-fixable drift (backs up every edited note; orphaned cron output dirs are quarantined, not deleted). |
| `python3 ~/.hermes/scripts/vault_audit.py --post <channel_id>` | Self-post a short card (not the full report) to a Discord channel/thread id (17–20 digits; `<#id>` / `discord:id` accepted), only if there are findings. Test runs go to the **playground** channel. The script posts it — **don't also relay its stdout**. |

Exit codes: `0` clean / everything fixed · `1` something left to review (normal, not an error) · `2` bad CLI input ·
`3` a requested post was not (fully) delivered · `4` internal error (traceback + report printed).

## What Discord gets
A card, not the report: a verdict (`🟢 … nothing for you` / `🟠 … N things for you`), then each item needing a person
with what to do (`👉` / `↳`), then one row per changed note (`**Note** · change · change`). The full technical report
(job ids, old cell text) is what the script prints and what the cron saves to `cron/output/`; relay that one when Ham
asks for details.

## What it checks
Two severities — `references/checks.md` has the full registry and how to add a check.
- **auto** (fixed by `--fix`, then re-checked):
  - models in Operations;
  - the Routines table: missing rows added, rows of removed jobs moved to "Retired jobs" (and back), schedules, scripts,
    `**[PAUSED]**`, the active/paused count;
  - job schedules and times in other notes' reference tags (`` `id` - `expr` (Tue 07:25) ``, `` 21:00 (cron `id`) ``), and
    the mark on removed job ids;
  - skill versions; moved or removed skill paths;
  - a note for each new skill Ham built; the Skills MOC (grouping, missing notes, archived list);
  - dangling `[[wikilinks]]` (retargeted when exactly one note matches, else plain text);
  - `.env` key mentions, the home channel id, VIP senders missing from the vault;
  - orphaned `~/.hermes/cron/output/<id>/` dirs (quarantined).
- **review** (the only things left to a person): `curator.enabled` flipped against the recorded decision; a family email
  in the vault that the triage skill does not protect; a Routines row it cannot safely edit (stray `|`, hand wording in
  the Script column or a schedule cell, a jobs table with no current job); **anything it could not verify** (a missing note or anchor line,
  an unreadable `jobs.json`/`.env`); and **bulk changes** (many removals or unlinks at once usually means broken input).

## Safety rules (do not weaken)
- **Never invent facts.** Every edit comes from a ground truth on the Pi. Preferences, working style, relationships and
  decision rationale have none, so their prose is never rewritten.
- **Nothing is lost.** Every edited note is backed up first to `<note>.bak-audit-<ts>` (pruned after 30 days). Removed
  table rows move to "Retired jobs", broken links keep their words, orphaned output goes to a 30-day quarantine.
- **Bulk changes are refused** and reported instead.
- **Sentences, history and hand remarks stay as written.** Outside the Routines table only reference tags are
  rewritten, and only values the job really had (`references/checks.md`). When writing a job reference into a note,
  use a tag shape so it stays current.
- **A fix that does not hold is reported, never repeated.** `--fix` re-checks after fixing.
- **Never print secret values** — `.env` is checked by key *name* only; a learned rule can't target a credential path.
- Source of truth for skill categorisation is each skill's **own note** (its origin marker); the MOC mirrors the notes.

## Handling review items
There should rarely be any. Do not "tidy" what the audit handles itself; run it with `--fix`.
- A Routines row or table "not checked" — repair that row (usually a stray `|`); do not hand-edit the values.
- "says `<id>` runs at …" or "mentions job `<id>`" — the audit could not prove the value is stale. Read the sentence:
  if it states the current schedule, correct that value; if it is history, say so in the sentence ("was …").
  For a job that was removed, `(retired job)` right after the id clears it.
- `curator.enabled` differs from the note — do not edit the decision. Ask Ham whether the config change was intended.
- "family email … is not in the skill VIP_EMAILS" — that sender is not protected from auto-filing. Add it to the triage
  skill's `VIP_EMAILS` if Ham agrees.
- "too many to be real removals" or "could not read / not verified" — the input is broken. Fix the file it names
  (usually `jobs.json` or a note), then rerun.
- `📌 seen on N of the last M audit days` — the same item keeps coming back.

## Cron job
- `b807fa57ef4b`, `no_agent`, `30 10 * * 0` (Sun 10:30 SGT), `deliver: local`, script `vault_audit_cron.py` →
  `vault_audit.main(["--fix", "--post-home"])`. Posts to the home channel `1499972245437550602` only when there are findings.
- `deliver: local`: the scheduler only **saves** stdout (the full report, every run) to
  `~/.hermes/cron/output/b807fa57ef4b/`. The wrapper exits 0 on a normal week and non-zero only for a failed post (3)
  or an internal error (4). Delivery mechanics: `references/checks.md`.

## Feedback loop — learning new drift types
When a new kind of vault inaccuracy turns up (during reconciliation, a manual edit, or a `📌 recurring` finding):
1. **Record** it in `references/drift-patterns.md` (the drift-class taxonomy).
2. **Mechanise** it — prefer a **data rule** (no code):
   `python3 ~/.hermes/scripts/vault_audit.py --learn-rule '{"id":...,"kind":...}'` (`--list-rules` to inspect).
   Kinds: `value_equals` (auto-fixable), `require_in_note`, `forbid_in_note` (report-only). Rules with nested
   quantifiers or credential-looking paths are refused; all rules run in a time-boxed child process (30 s). For
   logic a rule can't express, add a coded `check_*()`.
   Rules and the recurrence log live beside the engine (`~/.hermes/scripts/learned_rules.json`, `.vault_audit_state.json`).

## Keeping in sync (Ham's rule)
After changing the logic, keep `scripts/vault_audit.py` in this skill dir byte-identical to the live
`~/.hermes/scripts/vault_audit.py`, run the offline suite `python3 scripts/test_vault_audit.py` (never touches real
data), bump the version, and document the change in `references/checks.md` + `CHANGELOG.md`.

## References
| File | Read when |
|------|-----------|
| `references/checks.md` | Adding/changing a check; what each check anchors on; verification steps; known limits |
| `references/drift-patterns.md` | A new kind of drift was found — the taxonomy + the record → mechanise protocol |
| `references/memory-cleanup.md` | Ham asks to "clean up memory" / audit MEMORY.md against the vault |
| `CHANGELOG.md` | History and the reasoning behind each safety rule |
