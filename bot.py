"""Read-only Discord -> webhook listener for Reno's play-by-post game.

Watches configured channels (and threads under them) on the Discord Gateway and
POSTs a JSON payload to WEBHOOK_URL when a real player posts. This bot never
sends anything to Discord. Secrets are read from environment variables only and
are never logged.
"""

from __future__ import annotations

import asyncio
import logging
import os
import signal
import sys
from datetime import timezone
from typing import Any, Iterable, Optional

import aiohttp
import discord

log = logging.getLogger("discord-pbp-watcher")

DEFAULT_WEBHOOK_URL = "https://api2.cursor.sh/automations/webhook/bff8fc3e-a7c0-51f3-b0da-67979e2d9686"
DEFAULT_WATCH_CHANNEL_IDS = "1585395240007630928"
DEFAULT_IGNORE_USERNAMES = "insanities6783"
DEFAULT_GUILD_ID = "1130151460361998386"

MAX_ATTEMPTS = 3
BACKOFF_SECONDS = (1.0, 3.0)  # delay before attempt 2 and attempt 3
REQUEST_TIMEOUT_SECONDS = 15

ALLOWED_MESSAGE_TYPES = {discord.MessageType.default, discord.MessageType.reply}
THREAD_CHANNEL_TYPES = {
    discord.ChannelType.public_thread,
    discord.ChannelType.private_thread,
    discord.ChannelType.news_thread,
}


# --------------------------------------------------------------------------- #
# Config
# --------------------------------------------------------------------------- #

def parse_csv(value: Optional[str]) -> list[str]:
    """Split a comma-separated string into trimmed, non-empty parts."""
    if not value:
        return []
    return [part.strip() for part in value.split(",") if part.strip()]


def parse_id_set(value: Optional[str]) -> set[int]:
    ids: set[int] = set()
    for part in parse_csv(value):
        try:
            ids.add(int(part))
        except ValueError:
            log.warning("Ignoring invalid channel/guild ID in config: %r", part)
    return ids


def parse_username_set(value: Optional[str]) -> set[str]:
    return {name.lstrip("@").lower() for name in parse_csv(value)}


class Config:
    def __init__(self) -> None:
        self.token = os.environ.get("DISCORD_BOT_TOKEN", "").strip()
        self.webhook_url = os.environ.get("WEBHOOK_URL", "").strip() or DEFAULT_WEBHOOK_URL
        self.webhook_secret = os.environ.get("WEBHOOK_SECRET", "").strip()
        self.watch_channel_ids = parse_id_set(
            os.environ.get("WATCH_CHANNEL_IDS", "").strip() or DEFAULT_WATCH_CHANNEL_IDS
        )
        self.ignore_usernames = parse_username_set(
            os.environ.get("IGNORE_USERNAMES", "").strip() or DEFAULT_IGNORE_USERNAMES
        )
        guild_raw = os.environ.get("GUILD_ID", "").strip() or DEFAULT_GUILD_ID
        guild_ids = parse_id_set(guild_raw)
        self.guild_id: Optional[int] = next(iter(guild_ids), None) if guild_ids else None

    def missing_required(self) -> list[str]:
        missing = []
        if not self.token:
            missing.append("DISCORD_BOT_TOKEN")
        if not self.webhook_secret:
            missing.append("WEBHOOK_SECRET")
        return missing


# --------------------------------------------------------------------------- #
# Pure filtering / payload helpers (unit tested)
# --------------------------------------------------------------------------- #

def is_thread_channel(channel: Any) -> bool:
    if isinstance(channel, discord.Thread):
        return True
    return getattr(channel, "type", None) in THREAD_CHANNEL_TYPES


def is_watched_channel(channel: Any, watch_channel_ids: Iterable[int]) -> bool:
    """True if the channel is watched, or is a thread whose parent is watched."""
    watch = set(watch_channel_ids)
    if channel is None:
        return False
    if getattr(channel, "id", None) in watch:
        return True
    if is_thread_channel(channel) and getattr(channel, "parent_id", None) in watch:
        return True
    return False


def ignore_reason(
    message: Any,
    watch_channel_ids: Iterable[int],
    ignore_usernames: Iterable[str],
    guild_id: Optional[int] = None,
) -> Optional[str]:
    """Return why a message should be ignored, or None if it should be forwarded."""
    guild = getattr(message, "guild", None)
    if guild is None:
        return "dm"
    if guild_id is not None and getattr(guild, "id", None) != guild_id:
        return "other_guild"

    author = message.author
    if getattr(author, "bot", False):
        return "bot"
    if getattr(message, "webhook_id", None) is not None:
        return "webhook"

    msg_type = getattr(message, "type", discord.MessageType.default)
    if msg_type not in ALLOWED_MESSAGE_TYPES:
        return "system_message"

    ignored = {u.lower() for u in ignore_usernames}
    if str(getattr(author, "name", "")).lower() in ignored:
        return "ignored_username"

    if not is_watched_channel(getattr(message, "channel", None), watch_channel_ids):
        return "unwatched_channel"

    content = getattr(message, "content", "") or ""
    attachments = getattr(message, "attachments", None) or []
    if not content.strip() and not attachments:
        return "empty"

    return None


def should_forward(
    message: Any,
    watch_channel_ids: Iterable[int],
    ignore_usernames: Iterable[str],
    guild_id: Optional[int] = None,
) -> bool:
    return ignore_reason(message, watch_channel_ids, ignore_usernames, guild_id) is None


def _iso_utc(dt: Any) -> str:
    if dt is None:
        return ""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat()


def build_payload(message: Any) -> dict[str, Any]:
    channel = message.channel
    is_thread = is_thread_channel(channel)
    parent_id = getattr(channel, "parent_id", None) if is_thread else None
    guild = message.guild
    author = message.author
    return {
        "event": "player_message",
        "guild_id": str(guild.id) if guild is not None else None,
        "channel_id": str(channel.id),
        "channel_name": getattr(channel, "name", "") or "",
        "parent_channel_id": str(parent_id) if parent_id is not None else None,
        "is_thread": is_thread,
        "author_id": str(author.id),
        "author_username": author.name,
        "author_display_name": getattr(author, "display_name", None) or author.name,
        "message_id": str(message.id),
        "content": message.content or "",
        "attachments": [a.url for a in (message.attachments or [])],
        "timestamp": _iso_utc(message.created_at),
        "message_url": message.jump_url,
    }


# --------------------------------------------------------------------------- #
# HTTP forwarding
# --------------------------------------------------------------------------- #

async def post_webhook(
    session: aiohttp.ClientSession,
    url: str,
    secret: str,
    payload: dict[str, Any],
    *,
    max_attempts: int = MAX_ATTEMPTS,
    backoff: tuple[float, ...] = BACKOFF_SECONDS,
) -> bool:
    """POST payload; retry network errors and 5xx up to max_attempts. Never logs secrets."""
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {secret}",
    }
    timeout = aiohttp.ClientTimeout(total=REQUEST_TIMEOUT_SECONDS)
    msg_id = payload.get("message_id")
    for attempt in range(1, max_attempts + 1):
        retryable = True
        try:
            async with session.post(url, json=payload, headers=headers, timeout=timeout) as resp:
                if 200 <= resp.status < 300:
                    log.info("Forwarded message %s (HTTP %s, attempt %d)", msg_id, resp.status, attempt)
                    return True
                retryable = resp.status >= 500
                log.warning(
                    "Webhook returned HTTP %s for message %s (attempt %d/%d)",
                    resp.status, msg_id, attempt, max_attempts,
                )
        except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
            log.warning(
                "Webhook request failed for message %s (attempt %d/%d): %s",
                msg_id, attempt, max_attempts, type(exc).__name__,
            )
        if not retryable or attempt == max_attempts:
            break
        await asyncio.sleep(backoff[min(attempt - 1, len(backoff) - 1)])
    log.error("Giving up forwarding message %s", msg_id)
    return False


# --------------------------------------------------------------------------- #
# Discord client
# --------------------------------------------------------------------------- #

class WatcherClient(discord.Client):
    def __init__(self, config: Config) -> None:
        intents = discord.Intents.default()
        intents.guilds = True
        intents.messages = True
        intents.message_content = True
        super().__init__(intents=intents)
        self.config = config
        self.session: Optional[aiohttp.ClientSession] = None
        self._pending: set[asyncio.Task[Any]] = set()

    async def setup_hook(self) -> None:
        self.session = aiohttp.ClientSession()

    async def close(self) -> None:
        if self._pending:
            await asyncio.gather(*self._pending, return_exceptions=True)
        await super().close()
        if self.session is not None and not self.session.closed:
            await self.session.close()

    async def on_ready(self) -> None:
        user = self.user
        log.info(
            "Connected to Discord as %s (id %s). Watching channels %s (+ their threads); ignoring usernames %s.",
            user, getattr(user, "id", "?"),
            sorted(self.config.watch_channel_ids),
            sorted(self.config.ignore_usernames),
        )

    async def on_resumed(self) -> None:
        log.info("Discord session resumed after reconnect.")

    async def on_disconnect(self) -> None:
        log.warning("Disconnected from Discord Gateway; discord.py will reconnect automatically.")

    async def on_message(self, message: discord.Message) -> None:
        cfg = self.config
        reason = ignore_reason(message, cfg.watch_channel_ids, cfg.ignore_usernames, cfg.guild_id)
        if reason is not None:
            return
        payload = build_payload(message)
        log.info(
            "Player message %s in #%s (thread=%s) from %s; forwarding.",
            payload["message_id"], payload["channel_name"], payload["is_thread"], payload["author_username"],
        )
        task = asyncio.create_task(self._forward(payload))
        self._pending.add(task)
        task.add_done_callback(self._pending.discard)

    async def _forward(self, payload: dict[str, Any]) -> None:
        if self.session is None or self.session.closed:
            self.session = aiohttp.ClientSession()
        await post_webhook(self.session, self.config.webhook_url, self.config.webhook_secret, payload)


async def run(config: Config) -> None:
    client = WatcherClient(config)
    loop = asyncio.get_running_loop()
    stop = asyncio.Event()

    def _request_stop(sig_name: str) -> None:
        log.info("Received %s; shutting down.", sig_name)
        stop.set()

    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, _request_stop, sig.name)
        except NotImplementedError:  # pragma: no cover - non-Unix
            pass

    async with client:
        runner = asyncio.create_task(client.start(config.token, reconnect=True))
        stopper = asyncio.create_task(stop.wait())
        done, _ = await asyncio.wait({runner, stopper}, return_when=asyncio.FIRST_COMPLETED)
        stopper.cancel()
        if runner in done:
            # Propagate login/connection errors (e.g. bad token, intents disabled).
            runner.result()
        await client.close()
        if not runner.done():
            runner.cancel()
            try:
                await runner
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
    log.info("Shutdown complete.")


def main() -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        stream=sys.stdout,
    )
    # Keep library loggers from being overly chatty; they never see our secrets anyway.
    logging.getLogger("discord.http").setLevel(logging.WARNING)

    config = Config()
    missing = config.missing_required()
    if missing:
        log.error("Missing required environment variable(s): %s", ", ".join(missing))
        return 1
    if not config.watch_channel_ids:
        log.error("WATCH_CHANNEL_IDS is empty; nothing to watch.")
        return 1

    try:
        asyncio.run(run(config))
    except discord.LoginFailure:
        log.error("Discord login failed: DISCORD_BOT_TOKEN is invalid.")
        return 1
    except discord.PrivilegedIntentsRequired:
        log.error("Enable the Message Content Intent for this bot in the Discord Developer Portal.")
        return 1
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
