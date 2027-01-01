# G2 notification pop-up: what it shows

Read this before changing any text meant for Ham's Even G2 glasses. Seen on Ham's glasses and in the Even Hub simulator, 2026-12-31 and 2027-01-01. Re-check after a G2 firmware or Even app update.

## The pop-up

- A title row, "Hermes (#channel, Hermes)", then three body rows of about 45 characters (424 px wide, 27 px each). A longer third row is cut with "…". Newlines are kept.
- Markdown is not stripped: `##`, `**` and raw links show as typed.
- A post that is only a card (embed) pushes as "card title: description".

## What stops a pop-up

- A silent post (flag 4096) never arrives.
- A muted channel does not push, even with an @mention.
- Discord open on the Mac held back phone pushes (seen once).
- From Even's help article, not tested here: the glasses keep only 10 unread notifications, and "Don't disturb other features" hides pop-ups during Navigate or Teleprompt. https://support.evenrealities.com/hc/en-us/articles/14274501482639-Notifications

## Emoji

Even's developer FAQ says emoji cannot be rendered, and the developer docs list none. Some do draw. The font table in `@evenrealities/pretext` (`getAdvW(codepoint) > 0`) lists 95 emoji, but being listed does not mean it draws: many come out as an empty box. All 95, plus ✅ ✨ ❤, were rendered in the simulator.

### Draw as pictures (57), each 24 px wide

```
🌹 🎂 🎈 🎉 👀 👉 👌 👍 👏 💕 💖 💗 💙 💚 💛 💜 💞 💪 💯 🔥
🖤 😀 😁 😂 😄 😅 😆 😉 😊 😋 😍 😎 😏 😐 😒 😔 😘 😚 😢 😩
😭 😳 🙂 🙄 🙏 🤍 🤎 🤔 🤗 🤣 🤦 🤷 🥰 🥳 🥺 ✨ ❤
```

### Show as an empty box (41)

```
🌞 🌸 🎁 🎊 🎶 👇 👈 👋 👑 💀 💋 💐 💓 💔 💥 💩 💰 😃 😇 😈
😌 😑 😜 😞 😡 😬 😱 😴 🙁 🙃 🙈 🙋 🙌 🤞 🤤 🤩 🤪 🤭 🥴 🥵
✅
```

### Show nothing

Every emoji not in the two lists above, including 👎 ⚠ ❌ ❗ ❓ 📬 📅 ⏰ 🚗 🏠 ☀ 🌧 💊 🍔 💳 and the coloured dots 🟢 🟡 🔴. There is no warning sign: use ▲.

## Also worth knowing

- ❤ 💗 💙 💚 💛 💜 🖤 🤍 🤎 all draw as the same outline heart, so colour cannot carry a status.
- The relay removes skin tones and variation selectors: 👍🏻 shows as 👍.
- Symbols seen to draw: ▲ ▼ ★ · – — … ° ›. Even's design guidelines also list other arrows, circles, squares and box-drawing characters.

## How sure

- **On the glasses:** 👍 ✨ 🔥 💯 🎉 👀 👉 💪 ❤ ★ 🎂 drew; 💰 🌞 ✅ were boxes; 👎 ⚠ ❌ ❗ ❓ 📬 📅 ⏰ 🚗 🏠 ☀ 🌧 💊 🍔 💳 showed nothing.
- **Simulator against glasses:** the same result on all 28 items of the numbered emoji test.
- **The rest of the 57 and 41:** simulator only.

## Re-checking

The test tools are on Ham's Mac in `~/even-g2-apps/notif-preview`, which is not part of this repo and not on the Pi.

- `tools/render-emoji.sh all` renders every emoji in the font table and sorts them into picture, box and nothing (`shots/emoji/all.txt`). Ham runs it from their own Terminal: the Claude Code sandbox stops the simulator opening its port.
- A numbered test post in #playground checks the real glasses. The channel must not be muted.

Then update `EMOJI` in `scripts/g2_layouts.py` and the lists above. `scripts/test_g2_relay.py` fails if the two differ.
