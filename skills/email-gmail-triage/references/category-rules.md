# Category Detection Rules (relocated from SKILL.md, 2026-06-09)

The authoritative source is the `categorize()` function in `~/.hermes/scripts/gmail_triage.py`.
This reference documents the rules for debugging categorization issues.

## Order of evaluation in `categorize()` — each gate short-circuits

1. **VIP gate** (`VIP_EMAILS`) → `categorize_vip()` (Action/ReadLater only, NEVER Auto-filed)
2. **READ_LATER gate** (`READ_LATER_EMAILS` addresses + `READ_LATER_DOMAINS` domains) → ReadLater
2b. **READ_LATER sender+subject gate** (`READ_LATER_SUBJECT_RULES`) → ReadLater
3. **.gov.sg gate** (sender domain `gov.sg` or `*.gov.sg`) → ReadLater (security/billing → Action), excluding `GOV_AD_SENDERS` which fall through
3a. **Explicit Auto-filed sender gate** (`AUTO_FILED_SENDERS`) → Auto-filed
3b. **Auto-reply gate** → Auto-filed
3c. **Human role inbox** (`READ_LATER_AFTER_AUTOREPLY`) → ReadLater (security/billing → Action)
3d. **Singapore Pools gate** (2026-12-27) — see below
4. **Ambiguity gate** → Unsure (two-tier; see *If unsure* below)
4b. **Subject-level alerts** — see *Subject-level rules* below
5. Auto-filed checks (Gmail `CATEGORY_PROMOTIONS`/`CATEGORY_UPDATES`, no-reply, promo/receipt subject)
6. Action checks (security/billing, reply prefix, **human** action-phrases)
7. `GOV_AD_SENDERS` → Auto-filed, then Toto/OCBC/travel → ReadLater
8. Default: human sender → Action, else Auto-filed

> `is_human_sender()` is allowlist-first (see below).

## Singapore Pools (gate 3d, ham 2026-12-27)

Sender domain `singaporepools.com.sg` or a subdomain (not a substring), checked in this order:
1. Draw results (`DRAW_RESULT_RE`, not advert-worded) → **ReadLater**, even when tagged Promotions.
2. Security/billing wording, a `Re:`/`Fwd:` subject, or a thread ham has sent in → **Action**.
3. ham's money or account standing (winnings, withdrawal, refund, statement, closure) or a renewal → **ReadLater**.
4. Everything else (jackpot adverts, responsible-gambling and scam notes, "update your account details") → **Auto-filed**.

## Auto-filed (Hermes/Auto-filed + archive)

- Gmail native `CATEGORY_PROMOTIONS` label present → immediate Auto-filed (no keyword check needed)
- `CATEGORY_UPDATES` + a promo indicator (`unsubscribe`, `promo`, `deal`, `offer`, `sale`, `newsletter`, `digest`, `receipt`, `order confirmation`) anywhere in subject/snippet/body → Auto-filed. Spared (2026-12-27): `in_conversation()` (allowlisted, or a thread ham sent in), and a non-role address ham has emailed when the mail has no `unsubscribe`
- (`CATEGORY_SOCIAL` is *not* an Auto-filed rule — it only makes `is_human_sender()` false. Correction 2026-09-28: this doc used to list it as "immediate Auto-filed".)
- No-reply sender prefixes (`no-reply`, `noreply`, `donotreply`, `no_reply`)
- **Exception**: no-reply emails whose subject/snippet/body contains a renewal keyword (`RENEWAL_KEYWORDS`) skip *this one* branch. (Correction 2026-09-28: that skip alone never kept them out of Auto-filed — they fell to the next Auto-filed return. The renewal rule that actually works is the subject-level gate 4b.)
- Promotional keywords in subject (`PROMO_KEYWORDS`): `newsletter`, `digest`, `weekly roundup`, `weekly`, `promo`, `deal`, `offer`, `sale`, `discount`, `promotion`, `marketing`, ` unsubscribe `, `<adv>` — only for non-human senders
  > **⚠️ Pitfall:** `offer` is a high false-positive keyword — legitimate transactional emails from schools, employers, agencies routinely use "offer" in subjects. Always pair with sender identity checks, never apply `offer` as a standalone promo signal without also checking the sender.
- Receipt keywords in subject (`RECEIPT_KEYWORDS`: `receipt`, `order confirmation`, `your order`, `purchase complete`, `order #`, `order no`, `invoice`, `payment receipt`) — only for non-human senders
- `unsubscribe` + a promo signal in subject/snippet/body (non-gov, non-Toto; a human sender → Action instead)
- Social media domains (`SOCIAL_DOMAINS`, substring of the sender): `linkedin.com`, `facebookmail.com`, `meta.com` (Correction 2026-09-28: `instagram.com`/`x.com` were never in the code.)
- **Exception**: Real human senders (e.g. `FirstName.LastName@domain` pattern, known humans like Boon Chong Hao) are never auto-filed — they default to Action if nothing else matches. This prevents legitimate personal emails from being auto-archived.

## Read Later (Hermes/ReadLater)

- **Explicit senders/domains (hard top gate)**: `READ_LATER_EMAILS` (exact addresses) and `READ_LATER_DOMAINS` (whole domains incl. subdomains) → always ReadLater. Currently: any `@myfirstskool.com` sender (My First Skool, any local-part; widened from `centre_admin@myfirstskool.com` on 2026-07-06).
- **Explicit sender+subject (hard top gate, `READ_LATER_SUBJECT_RULES`)**: an exact sender whose mail is always ReadLater *for one kind of subject only*. Currently `documents@ocbc.com` + a credit-card e-Statement subject (2026-09-05). The subject is normalized by `normalize_subject()` (lowercased, non-alphanumeric runs → single space) and must match ALL of the rule's patterns — here `\bcards?\b` AND `\be?statements?\b`, so "The e-Statement for your credit card is ready", "Your Credit Card eStatement is available" and "OCBC Credit Card Statement" all fire. Deliberately concept-level: OCBC rewords the line between sends. Subject only, never the body (golden rule). Other mail from `documents@ocbc.com` (dining promos etc.) falls through and still auto-files.
- **Exception (`GOV_AD_SENDERS`)**: gov advertising senders (`intouch@e.cpf.gov.sg` CPF InTouch blasts, `edm@experience.nlb.gov.sg` NLB eDM blasts) → **Auto-filed**, overriding the `.gov.sg`→ReadLater rule
- `.gov.sg` domains in From
- Singapore Pools draw results (see gate 3d); `toto`/`lottery`/`draw result` subjects from other senders
- OCBC **transaction** alerts (sender contains `ocbc`, subject contains `transaction`, e.g. "Card Transaction Alert"): the **first** amount in the body (the charged amount — `SGD38.41 was charged…`) is non-SGD OR > SGD 100 → ReadLater (gate 4b). Never worked before 2026-09-28: the amount regex only matched "38.41 sgd", its SGD branch compared lowercase `sgd` against upper-cased text, and `noreply@notify.ocbc.com` hit the no-reply Auto-filed branch first — all 155 historical alerts auto-filed. Backtest on 40 real bodies: 2 → ReadLater (SGD 141.00, 175.34), 38 stay Auto-filed. Funds-transfer notices and `documents@ocbc.com` e-Statements are not "transaction" subjects and keep their own routing.
- Travel: airline/booking senders or travel words in the subject (`is_travel_email()`), reached only when no earlier Auto-filed check fired, so a no-reply booking confirmation is still Auto-filed (known gap)

## Subject-level rules (gate 4b, 2026-09-28 — ham's decisions)

Matched on `normalize_subject()` (lowercase, punctuation → space, so `sign-in` = `sign in`; NBSP-safe), placed after the ambiguity gate and **above** every Auto-filed return:
- **Security/billing subject → Action**, any sender incl. no-reply (`is_security_subject()`): `SECURITY_KEYWORDS` + `BILLING_KEYWORDS` + `SECURITY_SUBJECT_EXTRA` + `SECURITY_SUBJECT_RE` (new device/login, used to sign in, suspicious sign-in, two-factor / 2-step / authenticator / passkey / recovery / SSH key changes, account locked, failed-payment wordings). `SECURITY_SUBJECT_RE` is skipped for code/passcode/OTP subjects. A `CATEGORY_PROMOTIONS` mail with such a subject goes to **Unsure**.
- Then, only when not `CATEGORY_PROMOTIONS`:
  - **Failed payment in the body** (`BILLING_KEYWORDS` or `BILLING_BODY_RE`, not for one-time codes) → Action (2026-12-27: before this an unsubscribe footer or no-reply address archived it).
  - **Renewal subject → ReadLater**: `RENEWAL_SUBJECT_RE` = `renew…`, or a service noun (contract, subscription, plan, membership, domain, policy, certificate, warranty, coverage, licence) followed by "expir" (a name and "is/will/about to" may sit between). Not for `GOV_AD_SENDERS`, promo-worded subjects, or a person's reply. A bare "expiring" is not enough (game/points promos).
  - **Invoice / bill / appointment subject → ReadLater** (2026-12-30): `KEEP_SUBJECT_RE` (invoices; e-bills, utility/phone bills, "bill is ready"; appointment confirmations/reminders/bookings; confirmed bookings and reservations) from a sender that is not a person and not in `GOV_AD_SENDERS`. For such mail the receipt keywords are not a junk signal in the ambiguity gate. Subject only.
  - **OCBC transaction alert → ReadLater** (see Read Later above).

Backtest over 1,406 real (from, subject) rows: 17 flips, all intended — 12 security alerts (Google, Yahoo, Reddit, Dropbox, Hilton, Ticketmaster) → Action, 5 renewals (GOMO "plan has renewed", Xiaomi "Token Plan Expiry") → ReadLater.

## Explicit Auto-filed sender gate (gate 3a, 2026-12-24 — ham's decision)

Bulk marketing addresses whose mail is always Auto-filed regardless of wording, short-circuited **above** the ambiguity gate and subject-level alert gates (so security words in the body/text cannot escalate them to Unsure or Action). Trigger: `UOB Singapore <marketing@edm.uob.com.sg>` "Scam alert: Beware of phishing emails impersonating UOB (ref: 39832)" — a `CATEGORY_PROMOTIONS` eDM whose body mentions phishing/password/OTP → security keywords ⇒ Unsure. ham: "mark marketing emails from this UOB address as auto-filed in the future."

Currently: `marketing@edm.uob.com.sg` (UOB Singapore eDM marketing). Exact-address match only (extract_email); look-alikes such as `marketing@uob.com.sg` are unaffected. History backtest: 4 stored emails from this address — 3 already Auto-filed, 1 Unsure (the trigger) → flips only the trigger.

## Auto-reply gate (gate 3b, 2026-12-03 — ham's decision)

A machine-generated automatic reply is never actionable. When the subject starts with a marker from `AUTO_REPLY_SUBJECT_RE`, return **Auto-filed** before the ambiguity gate, so a vacation responder that quotes a receipt/action-laden email is never asked about:

- `Automatic reply…`, `Auto-Reply…`, `Autoreply…`, `Automated response…` (hyphen or space, any case)
- `Out of Office…` / `Out of the office…` — only when followed by a separator (`:` `-` `–` `—`) or nothing, so an HR-style subject like "Out of office policy update" is not caught
- `Vacation reply/response/notice…`, `OOO…` at the subject start

Subject-only (golden rule: never read the body as a signal). It sits **below** the VIP, READ_LATER and READ_LATER_SUBJECT hard gates — a VIP's auto-reply still goes to `categorize_vip()` and is never Auto-filed. It sits **above** the ambiguity gate and every Auto-filed path, so the verdict is deterministic and never Unsure. Trigger case: Fullerton Health `ehs@fullertonhealth.com`, subject "Automatic reply: [New Service Order No. SO2026120343000236SE", whose quoted body carried `order no` (receipt signal) + `please`/`asap` (action signal) → was deferred as Unsure.

## Human role inbox gate (gate 3c, 2026-12-04 — ham's decision)

A generic-looking address can still be a real person answering ham. `READ_LATER_AFTER_AUTOREPLY` maps such exact senders → **ReadLater**, unless the mail carries security/billing language (→ Action). It sits **below** the auto-reply gate — machine acknowledgements from the same address still Auto-file, preserving the 2026-12-03 rule — and **above** the ambiguity gate, so a genuine reply never becomes Unsure just because the inherited thread subject carries a receipt word and `Re:`.

Currently: `ehs@fullertonhealth.com` (Fullerton Health EHS Clinical Services, Lexi — the Apple health-screening coordinator). Trigger: two human replies in the "New Service Order No. SO2026120343000236SE / Apple Prestige Health Screening Plan" thread (subjects inherited `order no` → strong Auto-filed signal, `Re:` → soft action signal) were deferred as Unsure; ham had already answered Lexi by email and called them ReadLater.

## Action (Hermes/Action) — leave unread, stay in inbox

- Security/billing keywords (`SECURITY_KEYWORDS` / `BILLING_KEYWORDS`) in subject/snippet/body: `suspicious activity`, `unusual activity`, `login attempt`, `sign in attempt`, `password reset`, `reset your password`, `forgot password`, `change password`, `security alert`, `security notice`, `account locked`, `unrecognized device`; `payment failed`, `payment declined`, `card declined`, `renewal failed`, `unable to process payment`, `billing failure`, `charge failed`, `transaction failed`, `payment not processed`. (Correction 2026-09-28: this doc used to list broader words — `verify`, `login`, `invoice due`, `confirm your account` — that were never in the code; the code's narrower list is intentional.)
- Reply pattern: `Re:`, `Fwd:` or `Aw:` prefix in subject (`Fw:` is not matched)
- Human-sender action language: `please review`, `please check`, `need your`, `action required`, `due today`, `deadline` — **only when `is_human_sender()` is true** (non-human marketing bodies also contain words like "important")
- Any email clearly requiring a response or follow-up

## VIP

Applied on top of Action/ReadLater (never with Auto-filed) for emails from known VIP senders.

## If unsure (Unsure — two-tier ambiguity gate)

Returns `"Unsure"` when a strong Auto-filed signal collides with an Action signal:
- **CRITICAL** (security/billing language) → fires from ANY sender (phishing-looking-like-promo).
- **SOFT** (reply/forward prefix or personal-action phrases) → fires only when `is_human_sender()` is true AND the mail is not `CATEGORY_PROMOTIONS` (Gmail's promo verdict is authoritative).

On Unsure, `main()` leaves the email untouched (unread, in inbox, **no label**) and `send_unsure_query()` posts one batched Discord question. Never guess on genuinely ambiguous mail.
