# Discord Rendering — Email Gmail Triage

See [morning-brief: references/discord-rendering-quirks.md](../../productivity/morning-brief/references/discord-rendering-quirks.md) for the canonical reference.

Key rules already captured there:
- Trailing `\n` at end of message is silently dropped by Discord
- `---` on its own line renders as a horizontal rule separator — use it between sections
- Consecutive blank lines collapse to one; explicit `---` forces visual separation
- Link preview suppression: `embeds: []` + `unfurl_media: false` + `unfurl_links: false` + `disable_web_page_preview: true`

## gmail_report.py: embed card (2026-12-27)

The digest is an embed card, not a plain message. ham reads it on an iPhone:
- End **every** section (and the counts line) with `\n\u2800` (Braille blank). A zero-width space
  (`\u200b`) still looked cramped on iOS.
- Keep numbered `sender`: subject lines; show layout samples in #playground before changing the layout.
- Limits: 1024 per field, 25 fields, 6000 embed characters per message; `card_messages()` pages beyond that.
