# Evening Weather Forecast Workflow

> **🔄 As of 2026-05-31 this runs as a `no_agent` cron script: `~/.hermes/scripts/evening_weather.py` (job `c967008ca121`).** No LLM agent; skill not loaded at runtime. The script fetches the 24hr + 2hr forecasts, formats per the spec below, and prints to stdout — cron auto-delivers it to #alerts. **`evening_weather.py` is the source of truth.** The `send_message` / double-delivery notes below are historical (agent-mode) context.

Evening weather-only cron sent to Discord at 10pm SGT every Mon/Tue/Wed (job `c967008ca121`).

## Current Config (as of 2026-09-29)

| Field | Value |
|-------|-------|
| Cron ID | `c967008ca121` |
| Schedule | `0 22 * * 1,2,3` (10pm SGT Mon/Tue/Wed) |
| deliver | `discord:1499972245437550602` — cron system auto-delivers; do NOT call `send_message` |
| Mode | `no_agent` → `~/.hermes/scripts/evening_weather.py` (no LLM; the job's prompt/skill fields are not used) |

## Discord Delivery — Correct Pattern (historical, agent-mode era)

**Use `deliver: "discord:channel"` + no Discord API calls in the prompt.** The cron system auto-delivers the agent's final text to Discord. The agent outputs only the formatted report and terminates — no `send_message`, no `requests.post`, no HTTP status echo.

**⚠️ `send_message` is NOT available in the Discord platform toolset.** Only platform-level actions exist: `search_members`, `fetch_messages`, `create_thread`. Any cron prompt that calls `send_message` will fail with `Unknown action: send_message`.

**Why `deliver=local` alone is insufficient:** If you set `deliver=local` and tell the agent to call `send_message` explicitly, the tool call fails because `send_message` doesn't exist in the `discord` platform toolset. The report is never delivered. Fix: use `deliver=discord:channel` (auto-delivery) and remove all explicit Discord API calls from the prompt.

**Double-delivery still possible** if you have BOTH `deliver=discord:` AND an explicit `send_message`/`requests.post` call in the same session. Prevention: never call Discord APIs inside the prompt when using auto-delivery.

## Message Format (v1.16.0)

Short layout the user approved on 2026-12-27. They skim it, so **don't add lines or words without asking them**.

```
## <icon> Dry commute tomorrow          | ## <icon> Showers on tomorrow's commute | ## ❔ No forecast for tomorrow's commute
🏠 Tonight: <icon> <2-hr nowcast>
🏠 Morning: <icon> <forecast>           (🏢 when the office end is worse)
🏢 Afternoon: <icon> <forecast>
🌡️ <low>–<high>°C
-# Forecast: …                          ← only if something is missing or stale
-# Tonight: …                           ← only if the nowcast is missing, expired or from another area
```

- **Heading:** wet if the 06:00–12:00 block is wet at home (east) **or** the office (destination region, south for Innovis). "Dry" only when both are known — a missing forecast never reads as dry.
- **Blocks** are picked by `timePeriod.start` (tomorrow 06:00 and 12:00; after midnight, today's), never by index and never from `general`, which spans 6pm → 6pm and was "Thundery Showers" on most evenings.
- **Missing data:** Morning/Afternoon/temperature rows are omitted and a `-#` line says why. Tonight shows ❔ while any other forecast row is present.
- **Stalled feed:** a bulletin over 8 h old gives no temperature and `-# Forecast: NEA last updated …`; an expired nowcast shows ❔.
- Fetching, icons (`wx_icon`/`wx_emoji`) and destinations are imported from `morning_commute.py` in the same folder.

## Bug History

### 2026-05-20 — send_message unavailable → switched to auto-delivery

| # | Symptom | Root Cause | Fix |
|---|---------|------------|-----|
| 1 | Forecast never sent (May 18) | `send_message` tool does not exist in `discord` platform toolset — only `search_members`, `fetch_messages`, `create_thread` exist; tool call failed with `Unknown action: send_message` | Changed `deliver` from `local` to `discord:1499972245437550602`; removed all `send_message` references from prompt |

### 2026-05-13 — All 4 bugs fixed

| # | Symptom | Root Cause | Fix |
|---|---------|------------|-----|
| 1 | Sent twice | `deliver=discord:` + `send_message` both fired | Changed `deliver` to `local` |
| 2 | ☀️ in header | No rule forcing 🌙; "sunny" forecast mapped to ☀️ | Added: "header always 🌙 regardless of forecast" |
| 3 | 🏧 for light rain | "light rain" (two words) not in mapping; agent internal emoji picked 🏧 | Added `"light rain" → 🌦️` with priority note |
| 4 | "Sent to Discord (HTTP 200)" in output | Agent echoed send_message return value in response text | Added: "after send_message, output NOTHING else" |

**Lesson (updated)**: Any cron that (a) has `deliver=discord:` AND an explicit `send_message`/`requests.post` call will double-deliver. But if you use `deliver=local` + `send_message` in the prompt, it silently fails because `send_message` is not available in the Discord toolset. The correct pattern: `deliver=discord:channel` + no Discord API calls in the prompt.
