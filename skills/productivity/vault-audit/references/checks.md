# Vault Audit — check registry

Each check compares one class of vault claim against a local, structured ground-truth
source. No network, no LLM. Add a check = add one `check_*()` function in
`vault_audit.py`, append it to `CHECKS`, document it here, and add a case to
`scripts/test_vault_audit.py`.

## Ground-truth sources
| Source | File | Used by |
|---|---|---|
| Model config | `~/.hermes/config.yaml` → `model.default` / `model.fallback` | models |
| Profile models | `~/.hermes/profiles/*/config.yaml` → `model.default` | models (`pro`) |
| Curator state | `config.yaml` → `curator.enabled` (must be a real boolean) | curator |
| Cron jobs | `~/.hermes/cron/jobs.json` → `id`, `name`, `schedule.expr`, `script`, `enabled`/`paused_at` | cron, cron-ref, cron-output-orphan |
| Past schedules | `.vault_audit_state.json` → `schedules`: the last 6 exprs each run saw per job | cron-ref |
| Installed skills | `~/.hermes/skills/**/SKILL.md` frontmatter `name` + the raw `version:` text, excl. `.archive/`,`backups/` | skill-version, skill-path |
| VIP roster | email-gmail-triage `SKILL.md` (any category folder) → the line starting `VIP senders:` | vip |
| Env keys | `~/.hermes/.env` → key NAMES only (values never read except `DISCORD_*` ids/token) | env, ids |
| Archive | `~/.hermes/skills/.archive/` directory listing | archive |
| Vault itself | all `*.md` under the vault | moc, links, and every "claim" side |

`jobs.json` is parsed as leniently as Hermes's own loader (raw control characters, a bare list, an id-keyed map) but
all-or-nothing: missing, unparseable, or ANY entry without a clean string id ⇒ one "missing, unreadable…" review
item and every cron check is skipped. It is never treated as "no jobs".

## Checks
| Check | Severity | Vault target | What `--fix` does |
|---|---|---|---|
| `models` | auto | Operations | rewrites the model token after the line-anchored `default`/`fallback`/`pro` label; a missing label line ⇒ review |
| `curator` | review | Operations, Decisions | nothing: both pair the flag with the decision behind it |
| `cron` (rows) | auto / review | Routines | adds a row for every recurring job that has none (one-shot reminders are not routines); moves a removed job's whole row into a table under `## Retired jobs`, and back if the job returns. Refused (review) when the job list is empty or more than max(3, 25%) of rows look removed. Review only: a row with the wrong cell count, and rows in a table that lists no current job (unless its heading says retired/history/old/archive) |
| `cron` (cells) | auto / review | Routines | schedule: patched in place when only the minute or a fixed time changed, else the cell is rewritten from `jobs.json`, keeping bracketed remarks and what follows a comma, `;` or ` — `; if other hand wording would be lost it is reported instead. A time is changed only when its clause is pure schedule wording or the job provably had that time ("feeds the 08:00 digest" stays). Script column: a single filename is replaced, other hand wording is reported. `**[PAUSED]**` marker at the end of the Name cell |
| `cron` (count) | auto | Routines | `**N active + M paused**`, counting recurring jobs |
| `cron-ref` | auto / review | every other note | edits **only a reference tag**, and only a value the job really had on an earlier run (see below). Other claims that disagree are reported. A removed job is marked `(retired job)` only with evidence it was a job; otherwise reported. Never touched: dated or history sections, journal notes, code, "was …", "until …", "proposed", another time zone |
| `skill-version` | auto | per-skill note | the `(vX.Y.Z)` next to the install path; code blocks, placeholders, history sections and history sentences are skipped |
| `skill-path` | auto | per-skill note | repoints to the one installed skill of that name, else `.archive/<name>`, else marks `(no longer installed)`; removes the mark if it comes back. Refused when more than 5 at once, no skills are found, or the skills dir can't be listed |
| `new-skill` | auto | Skills/ | creates a note for a skill whose `author:` is ham/anthony and that no note mentions. Refused when more than 5 |
| `moc` | auto | Skills MOC | moves bullets (with their sub-lines) to the section matching each note's origin; links notes that are missing, at most 5. Missing section headings ⇒ review |
| `vip` | auto / review | Anthony (Ham) | a skill VIP missing from the vault is added under `## VIP senders (mirrored …)`. A family email the skill does not list stays review |
| `env` | auto | API Reference | marks a missing key `(not in .env)`, unmarks it when back. Refused when more than 5 or `.env` has no keys |
| `ids` | auto / review | Operations, Anthony (Ham) | replaces only the id a line declares ("Home … channel: N" or `DISCORD_HOME_CHANNEL = N`), never on a playground/test/history line. No such line and the id is absent ⇒ review |
| `links` | auto | all notes | retargets to the single note with the same name bar case, spaces, hyphens and underscores, else plain text (a `#heading` is kept); code and attachments untouched. Skipped if part of the vault can't be listed; refused when more than 10 |
| `archive` | auto | Skills MOC → `## Archived` | adds archived-but-unlisted skills (category folders are walked into); marks bullets that start with a name no longer anywhere in `.archive/`. Refused when more than 5 or the archive is empty or unlistable |
| `cron-output-orphan` | auto | system | moves `cron/output/<id>/` of a deleted job to `~/.hermes/scripts/.vault_audit_orphans/<ts>/` (pruned after 30 days); refused on unknown/empty job list or bulk orphaning |
| `learned` | auto / review | per-rule note | data-driven rules from `learned_rules.json`, evaluated in a child process with a 30 s budget |
| `vault` / `state` / `prune` | review | (audit) | a note or state file that can't be read: says what was NOT checked |

## Reference tags (the only prose that is edited)
A tag is a compact annotation that closes its phrase (end of line, punctuation, dash or arrow):

| Shape | Example |
|---|---|
| id, dash, expr | `` `4879434e50ed` - `30 7 * * *` - no-agent `` |
| id, bracket, expr | `` `afdb0b06e11a` (daytime `0 4,7 * * *`) `` |
| id, bold time, expr | `` `06d04a75fb4d`, `no_agent`, **27th 09:30 SGT** (`30 9 27 * *`) `` |
| bracketed cron/job ref | `` (Sun 09:00, cron `0613525a80ee`) `` |
| time, then cron/job ref | `` 21:00 (cron `b387e67967aa`) `` |

Anything else is prose ("we stopped running `id` at 06:00") and is never rewritten. Write new references in one of
these shapes to have them kept up to date. A value counts as stale only if an earlier run saw the job use it, so a
change is picked up by the first audit after it, provided one ran before it.

The words inside a tag are edited only when they are exactly one plain form of the old schedule (`Tue/Wed/Thu 07:25`,
`Mon-Wed 22:00`, `27th 09:30`, `daily 07:30`, `18:00`) naming exactly its days. Any other day, time or frequency
wording ("every Sunday", "9am", "Sat and Sun") leaves the whole tag for review, as does a time-only tag whose days
changed (the sentence around it may name them). Tags in changelog/journal notes, dated or history sections, under a
dated parent bullet, or after a "Before:" / "Original:" label are left alone.

## Auto-fix invariants
1. Back up the note to `<note>.bak-audit-<ts>` (fresh mtime) before the first edit in a run.
2. A fix is computed from the note's text at apply time; if its target has gone, it becomes a review item.
3. Write atomically (temp + fsync + `os.replace`, file mode kept) and re-read to confirm it landed.
4. After fixing, check again (up to 3 rounds, so a new note can then be listed). A fix that is still detected is
   reported as "auto-fix did not hold" and not applied again.
5. Removals are moves; bulk removals are refused.
6. `*.bak-audit-<ts>` / `*.tmp-audit-<ts>` and quarantined output dirs are pruned after 30 days by the timestamp in the name.

## Recurrence signal
Every run is logged to `.vault_audit_state.json`. A review finding seen on ≥ 3 of the last 6 distinct audit DAYS is
tagged `📌 seen on N of the last M audit days` — same-day manual runs count once. The finding id masks free-standing numbers only (job ids are
kept). (1.3.0 changed the id for findings that contain ids — those restart their count once.)

## Delivery (`--post` / the weekly cron)
What is posted is `build_digest()`'s card, not the printed report. It words each finding through `_CARD`
(check name + detail pattern → phrase and what to do; learned rules pass `card=` to `add()` instead) and groups applied fixes into one row per note. **Changing the
wording of a finding's detail means updating its `_CARD` pattern**; an unmatched detail is shown as written. If the card
raises, the full report is posted and stderr says so.

Text-only urllib JSON POST (User-Agent set; `allowed_mentions: {parse: []}`, `flags: 4`), token from `~/.hermes/.env`.
Messages are split at 1880 UTF-16 units (+ a `(part i/n)` marker). Each message carries a deterministic `nonce` with
`enforce_nonce`, so retries (429 honouring a sane `retry_after`, 5xx, network/timeouts) can't duplicate it; the whole
post is bounded by a 240 s budget (per-attempt timeout ≤ what's left). A failed or partial post ⇒ exit 3, stderr says
how many messages landed, the full report is in stdout (= the saved cron output). Error lines print the exception type
only.

## Verification
- `python3 scripts/test_vault_audit.py` — offline cases on throwaway HERMES_HOMEs, network stubbed (needs the
  sibling `vault_audit.py` + `vault_audit_cron.py`; `VAULT_AUDIT_ENGINE` / `VAULT_AUDIT_WRAPPER` override them).
- A run on an in-sync vault prints "✓ Vault in sync".
- After deliberately editing a note (e.g. a wrong model name), a `--fix` run reports the fix, restores accuracy, and
  leaves a `.bak-audit-*` backup.

## Known limitations
- Days of the week written in prose ("Sun 09:00" in a People note) are not checked; only the time and the cron expr are.
- A full schedule rewrite drops other hand wording before the `;`/`—` remark (the old cell is quoted in the report and
  kept in the backup).
- A job time or expr outside a reference tag is left alone (an expr, or a time shaped like a claim, is reported). This
  is deliberate: word lists cannot tell a current fact from history.
- With a fresh or lost state file nothing in prose is rewritten until a run has seen the old schedule; drift is
  reported instead.
- If a job changes twice between two weekly runs, a note quoting the middle value is reported, not fixed.
- `ids` only rewrites lines that declare the home/main channel; other notes that quote an old channel id are left.
- Skill-note ↔ install mapping relies on the note embedding the `~/.hermes/skills/...` path.
- A fix rewrites a CRLF note with LF line endings (Obsidian writes LF).
- Learned-rule regexes with nested quantifiers are refused at `--learn-rule` (write `([\d.]+)`, not
  `(\d+(?:\.\d+)*)`); slower shapes are caught by the 30 s child-process budget.
