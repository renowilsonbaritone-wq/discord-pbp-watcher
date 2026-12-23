# discord-pbp-watcher

Tiny, always-on, **read-only** Discord listener for Reno's "Story Telling" play-by-post D&D server.
When a real player posts in a watched channel (or a thread under it), it POSTs a JSON payload to
the DM PbP webhook so DM PbP wakes instantly, with no polling.

This bot never sends messages to Discord.

## How it works

- Connects to the Discord Gateway with the Message Content Intent.
- Watches every channel ID in `WATCH_CHANNEL_IDS`, plus every thread whose parent is one of those channels.
- Ignores DMs, other guilds, bots, webhooks (e.g. Tupperbox), system messages, ignored usernames
  (default: the DM account `insanities6783`), and empty messages.
- POSTs JSON with `Authorization: Bearer <WEBHOOK_SECRET>` (3 attempts, backoff on network/5xx errors).
- Relies on discord.py's automatic reconnects and shuts down cleanly on SIGTERM/SIGINT.
- Never logs the bot token or webhook secret.

## Environment variables

| Variable | Required | Default |
|---|---|---|
| `DISCORD_BOT_TOKEN` | yes | none |
| `WEBHOOK_SECRET` | yes | none |
| `WEBHOOK_URL` | no | `https://api2.cursor.sh/automations/webhook/bff8fc3e-a7c0-51f3-b0da-67979e2d9686` |
| `WATCH_CHANNEL_IDS` | no | `1585395240007630928` (#testing-of-ai-disregard) |
| `IGNORE_USERNAMES` | no | `insanities6783` |
| `GUILD_ID` | no | `1130151460361998386` |

## Webhook payload

`event` ("player_message"), `guild_id`, `channel_id`, `channel_name`, `parent_channel_id`,
`is_thread`, `author_id`, `author_username`, `author_display_name`, `message_id`, `content`,
`attachments` (URLs), `timestamp` (ISO-8601 UTC), `message_url`.

## Discord setup

1. Discord Developer Portal -> New Application -> Bot -> Reset Token (store it only in Render env vars).
2. Bot settings -> enable **Message Content Intent**.
3. OAuth2 -> URL Generator -> scope `bot`, permissions **View Channels** + **Read Message History** -> open the URL and add the bot to Story Telling.

## Run locally

```bash
python -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
python test_bot.py          # unit tests
python bot.py               # needs DISCORD_BOT_TOKEN and WEBHOOK_SECRET in the environment
```

## Deploy (Render Background Worker)

`render.yaml` defines a `worker` named `discord-pbp-watcher` (starter plan). Set `DISCORD_BOT_TOKEN`
and `WEBHOOK_SECRET` in the Render dashboard (they are `sync: false`).
