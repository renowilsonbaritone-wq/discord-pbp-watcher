# discord-pbp-watcher

Always-on Discord listener for Reno's "Story Telling" play-by-post D&D server.
When a real player posts in a watched category or channel (or a thread under them), or `@`-mentions
the DM PbP account / this listener in any other guild channel, it POSTs a JSON payload to the DM PbP
webhook so DM PbP wakes instantly, with no polling.

The bot stays silent except for one approved exception: it may reply to narrative roll commands and
their **Keep** / **Step Up** buttons. It never posts anything on its own.

## How it works

- Connects to the Discord Gateway with the Message Content Intent.
- Watches every channel currently (or later) created under categories in `WATCH_CATEGORY_NAMES` /
  `WATCH_CATEGORY_IDS` (default: **Simple Adventures**), plus threads under those channels.
  discord.py keeps guild channels and categories in cache, so a new Simple Adventures channel is
  watched automatically with no config edit or restart.
- Also watches every channel ID in `WATCH_CHANNEL_IDS` (default: `#dice`), plus threads under those
  channels.
- In every other guild channel or thread, ignores posts unless a player `@`-mentions a user in
  `MENTION_USERNAMES` / `MENTION_USER_IDS` (default: the DM PbP account `insanities6783`) or, when
  `MENTION_INCLUDE_BOT` is true, this listener bot itself.
- Ignores DMs, other guilds, bots, webhooks (e.g. Tupperbox), system messages, ignored usernames
  (default: the DM account `insanities6783`), and empty messages — even if those posts mention a
  target, so DM PbP never loops.
- POSTs JSON with `Authorization: Bearer <WEBHOOK_SECRET>` (3 attempts, backoff on network/5xx errors).
- Relies on discord.py's automatic reconnects and shuts down cleanly on SIGTERM/SIGINT.
- Never logs the bot token or webhook secret.

## Narrative dice

A narrative roll is one **Destiny** die minus one **Calamity** die. Tiers: 1 = d4, 2 = d6, 3 = d8,
4 = d10, 5 = d12. Dice explode: a maximum face is rolled again and added, repeating while it keeps
hitting max (`6 💥 + 6 💥 + 2 = 14`).

- Positive result: that many Destiny points.
- Negative result: that many Calamity points (shown as a positive count).
- Tie (0): the bot asks the roller to **Keep** the tie or **Step Up**. Step Up rerolls with both dice
  one size larger (capped at d12). If both dice are already d12, only **Keep** is offered. Only the
  original roller, or a user whose username is in `IGNORE_USERNAMES` (the DM account), may press the
  buttons.

Prefix commands work in any guild channel the bot can see, not only watched channels. A finalized
roll (non-tie, or Keep) is POSTed to `WEBHOOK_URL` as `event: "narrative_roll"`. The bot's own
replies are not forwarded as `player_message` events.

Set `ENABLE_DICE=false` to turn the roller off. The listener keeps running.

### Player usage

- Slash: `/narrative` with Destiny and Calamity dropdowns (`Tier 1 (d4)` … `Tier 5 (d12)`).
- Veterans: `!narr 2 1` (Destiny tier, then Calamity tier).
- Also accepted: `!narr d2 - c1`, `/r narr d2 - c1`, and `d2-c1` with any spacing.
- Unknown or out-of-range input gets a short usage hint.

Example: `🎲 @player (Mira) — Destiny d6: **5** − Calamity d4: **2** → **+3 Destiny points**`

## Environment variables

| Variable | Required | Default |
|---|---|---|
| `DISCORD_BOT_TOKEN` | yes | none |
| `WEBHOOK_SECRET` | yes | none |
| `WEBHOOK_URL` | no | `https://api2.cursor.sh/automations/webhook/bff8fc3e-a7c0-51f3-b0da-67979e2d9686` |
| `WATCH_CHANNEL_IDS` | no | `1492204859871723570` (#dice) |
| `WATCH_CATEGORY_NAMES` | no | `Simple Adventures` |
| `WATCH_CATEGORY_IDS` | no | empty |
| `MENTION_USERNAMES` | no | `insanities6783` |
| `MENTION_USER_IDS` | no | empty |
| `MENTION_INCLUDE_BOT` | no | `true` |
| `IGNORE_USERNAMES` | no | `insanities6783` |
| `GUILD_ID` | no | `1130151460361998386` |
| `ENABLE_DICE` | no | `true` |

The process starts as long as at least one watch rule is configured: a channel ID, a category name
or ID, or a mention trigger.

## Webhook payloads

Player posts use `event: "player_message"` with `guild_id`, `channel_id`, `channel_name`,
`parent_channel_id`, `is_thread`, `author_id`, `author_username`, `author_display_name`, `message_id`,
`content`, `attachments` (URLs), `timestamp` (ISO-8601 UTC), `message_url`, `category_name`
(string or `null`), and `trigger_reason` (`watched_channel`, `watched_category`, or `mention`).

Finalized narrative rolls use `event: "narrative_roll"` with guild/channel/thread ids and names,
roller id/username/display_name, Destiny and Calamity die sizes, each die's rolls including
explosions, totals, the signed result, outcome (`destiny`, `calamity`, or `tie`), the step-up chain,
and `message_url`.

## Discord setup

1. Discord Developer Portal -> New Application -> Bot -> Reset Token (store it only in Render env vars).
2. Bot settings -> enable **Message Content Intent**.
3. Re-invite the bot so it can register `/narrative` and reply in channels and threads.

OAuth2 invite URL pattern (client id `1585441009087815723`):

```
https://discord.com/oauth2/authorize?client_id=1585441009087815723&permissions=274877991936&scope=bot%20applications.commands
```

Permissions integer `274877991936` is View Channels + Send Messages + Embed Links + Read Message
History + Send Messages in Threads. Scopes: `bot` and `applications.commands`. Opening that URL and
adding the bot to Story Telling updates the existing membership.

## Run locally

```bash
python -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
python test_bot.py          # unit tests
python bot.py               # needs DISCORD_BOT_TOKEN and WEBHOOK_SECRET in the environment
```

## Deploy (Render Background Worker)

`render.yaml` defines a `worker` named `discord-pbp-watcher` (starter plan). Set `DISCORD_BOT_TOKEN`
and `WEBHOOK_SECRET` in the Render dashboard (they are `sync: false`). Render deploys from `main`.
After merge, sync the Blueprint so `ENABLE_DICE` is present, then re-invite the bot with the URL above.
