"""Read-only Discord -> webhook listener for Reno's play-by-post game.

Watches the Simple Adventures category (including channels created later and
their threads), configured channel IDs such as #dice, and @-mentions of the DM
PbP account or this listener in every other guild channel. POSTs a JSON payload
to WEBHOOK_URL when a real player post matches a watch rule. This bot never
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
DEFAULT_WATCH_CHANNEL_IDS = "1492204859871723570"  # #dice
DEFAULT_WATCH_CATEGORY_NAMES = "Simple Adventures"
DEFAULT_WATCH_CATEGORY_IDS = ""
DEFAULT_MENTION_USERNAMES = "insanities6783"
DEFAULT_MENTION_USER_IDS = ""
DEFAULT_MENTION_INCLUDE_BOT = "true"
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
TRUE_VALUES = {"1", "true", "yes", "on"}
FALSE_VALUES = {"0", "false", "no", "off"}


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
            log.warning("Ignoring invalid ID in config: %r", part)
    return ids


def parse_username_set(value: Optional[str]) -> set[str]:
    return {name.lstrip("@").lower() for name in parse_csv(value)}


def parse_name_set(value: Optional[str]) -> set[str]:
    """Case-insensitive names (categories, etc.)."""
    return {name.lower() for name in parse_csv(value)}


def parse_bool(value: Optional[str], default: bool = False) -> bool:
    if value is None:
        return default
    raw = str(value).strip().lower()
    if not raw:
        return default
    if raw in TRUE_VALUES:
        return True
    if raw in FALSE_VALUES:
        return False
    log.warning("Ignoring invalid boolean in config: %r; using default %s", value, default)
    return default


def _env_or_default(name: str, default: str) -> str:
    return os.environ.get(name, "").strip() or default


class Config:
    def __init__(self) -> None:
        self.token = os.environ.get("DISCORD_BOT_TOKEN", "").strip()
        self.webhook_url = os.environ.get("WEBHOOK_URL", "").strip() or DEFAULT_WEBHOOK_URL
        self.webhook_secret = os.environ.get("WEBHOOK_SECRET", "").strip()
        self.watch_channel_ids = parse_id_set(
            _env_or_default("WATCH_CHANNEL_IDS", DEFAULT_WATCH_CHANNEL_IDS)
        )
        self.watch_category_names = parse_name_set(
            _env_or_default("WATCH_CATEGORY_NAMES", DEFAULT_WATCH_CATEGORY_NAMES)
        )
        self.watch_category_ids = parse_id_set(
            os.environ.get("WATCH_CATEGORY_IDS", DEFAULT_WATCH_CATEGORY_IDS).strip()
        )
        self.mention_usernames = parse_username_set(
            _env_or_default("MENTION_USERNAMES", DEFAULT_MENTION_USERNAMES)
        )
        self.mention_user_ids = parse_id_set(
            os.environ.get("MENTION_USER_IDS", DEFAULT_MENTION_USER_IDS).strip()
        )
        self.mention_include_bot = parse_bool(
            os.environ.get("MENTION_INCLUDE_BOT", DEFAULT_MENTION_INCLUDE_BOT),
            default=True,
        )
        self.ignore_usernames = parse_username_set(
            _env_or_default("IGNORE_USERNAMES", DEFAULT_IGNORE_USERNAMES)
        )
        guild_raw = _env_or_default("GUILD_ID", DEFAULT_GUILD_ID)
        guild_ids = parse_id_set(guild_raw)
        self.guild_id: Optional[int] = next(iter(guild_ids), None) if guild_ids else None

    def missing_required(self) -> list[str]:
        missing = []
        if not self.token:
            missing.append("DISCORD_BOT_TOKEN")
        if not self.webhook_secret:
            missing.append("WEBHOOK_SECRET")
        return missing

    def has_watch_rule(self) -> bool:
        """True when at least one channel, category, or mention trigger is configured."""
        return bool(
            self.watch_channel_ids
            or self.watch_category_names
            or self.watch_category_ids
            or self.mention_usernames
            or self.mention_user_ids
            or self.mention_include_bot
        )


# --------------------------------------------------------------------------- #
# Pure filtering / payload helpers (unit tested)
# --------------------------------------------------------------------------- #

def _safe_getattr(obj: Any, name: str, default: Any = None) -> Any:
    if obj is None:
        return default
    try:
        return getattr(obj, name, default)
    except Exception:  # noqa: BLE001 - discord.py raises if a thread parent is uncached
        return default


def is_thread_channel(channel: Any) -> bool:
    if isinstance(channel, discord.Thread):
        return True
    return _safe_getattr(channel, "type", None) in THREAD_CHANNEL_TYPES


def _guild_channel(guild: Any, channel_id: Optional[int]) -> Any:
    if guild is None or channel_id is None:
        return None
    getter = getattr(guild, "get_channel", None)
    if not callable(getter):
        return None
    try:
        return getter(channel_id)
    except Exception:  # noqa: BLE001
        return None


def resolve_thread_parent(channel: Any, guild: Any = None) -> Any:
    """Return a thread's parent channel from cache when available."""
    parent = _safe_getattr(channel, "parent", None)
    if parent is not None:
        return parent
    parent_id = _safe_getattr(channel, "parent_id", None)
    guild = guild or _safe_getattr(channel, "guild", None)
    return _guild_channel(guild, parent_id)


def channel_category(channel: Any, guild: Any = None) -> tuple[Optional[str], Optional[int]]:
    """Return (category_name, category_id) for a channel or a thread's parent."""
    if channel is None:
        return None, None

    target = channel
    if is_thread_channel(channel):
        parent = resolve_thread_parent(channel, guild)
        if parent is not None:
            target = parent
        else:
            # Last resort: discord.py Thread.category proxies the parent, but
            # raises if the parent is uncached. _safe_getattr swallows that.
            category = _safe_getattr(channel, "category", None)
            category_id = _safe_getattr(channel, "category_id", None)
            name = _safe_getattr(category, "name", None) if category is not None else None
            cid = _safe_getattr(category, "id", None) if category is not None else category_id
            return name, cid

    category = _safe_getattr(target, "category", None)
    category_id = _safe_getattr(target, "category_id", None)
    if category is None and category_id is not None:
        lookup_guild = (
            guild
            or _safe_getattr(target, "guild", None)
            or _safe_getattr(channel, "guild", None)
        )
        category = _guild_channel(lookup_guild, category_id)

    name = _safe_getattr(category, "name", None) if category is not None else None
    cid = _safe_getattr(category, "id", None) if category is not None else category_id
    return name, cid


def is_watched_channel(channel: Any, watch_channel_ids: Iterable[int]) -> bool:
    """True if the channel is watched, or is a thread whose parent is watched."""
    watch = set(watch_channel_ids)
    if channel is None:
        return False
    if _safe_getattr(channel, "id", None) in watch:
        return True
    if is_thread_channel(channel) and _safe_getattr(channel, "parent_id", None) in watch:
        return True
    return False


def is_watched_category(
    channel: Any,
    watch_category_names: Iterable[str],
    watch_category_ids: Iterable[int],
    guild: Any = None,
) -> bool:
    """True if the channel (or a thread's parent) sits in a watched category."""
    names = {n.lower() for n in watch_category_names}
    ids = set(watch_category_ids)
    if not names and not ids:
        return False
    category_name, category_id = channel_category(channel, guild)
    if category_id is not None and category_id in ids:
        return True
    if category_name and category_name.lower() in names:
        return True
    return False


def is_mention_trigger(
    message: Any,
    mention_usernames: Iterable[str],
    mention_user_ids: Iterable[int],
    mention_include_bot: bool = False,
    bot_user: Any = None,
) -> bool:
    """True if the message @-mentions a configured user or this listener bot."""
    names = {n.lower() for n in mention_usernames}
    ids = set(mention_user_ids)
    bot_id = _safe_getattr(bot_user, "id", None) if mention_include_bot else None
    mentions = _safe_getattr(message, "mentions", None) or []
    for mentioned in mentions:
        mentioned_id = _safe_getattr(mentioned, "id", None)
        mentioned_name = str(_safe_getattr(mentioned, "name", "") or "").lower()
        if mentioned_id is not None and mentioned_id in ids:
            return True
        if mentioned_name and mentioned_name in names:
            return True
        if mention_include_bot and bot_user is not None:
            if mentioned is bot_user:
                return True
            if bot_id is not None and mentioned_id == bot_id:
                return True
    return False


def forward_trigger(
    message: Any,
    watch_channel_ids: Iterable[int],
    watch_category_names: Iterable[str] = (),
    watch_category_ids: Iterable[int] = (),
    mention_usernames: Iterable[str] = (),
    mention_user_ids: Iterable[int] = (),
    mention_include_bot: bool = False,
    bot_user: Any = None,
) -> Optional[str]:
    """Return why a message matches a watch rule, or None if it matches none."""
    channel = _safe_getattr(message, "channel", None)
    guild = _safe_getattr(message, "guild", None)
    if is_watched_channel(channel, watch_channel_ids):
        return "watched_channel"
    if is_watched_category(channel, watch_category_names, watch_category_ids, guild):
        return "watched_category"
    if is_mention_trigger(
        message, mention_usernames, mention_user_ids, mention_include_bot, bot_user
    ):
        return "mention"
    return None


def ignore_reason(
    message: Any,
    watch_channel_ids: Iterable[int],
    ignore_usernames: Iterable[str],
    guild_id: Optional[int] = None,
    *,
    watch_category_names: Iterable[str] = (),
    watch_category_ids: Iterable[int] = (),
    mention_usernames: Iterable[str] = (),
    mention_user_ids: Iterable[int] = (),
    mention_include_bot: bool = False,
    bot_user: Any = None,
) -> Optional[str]:
    """Return why a message should be ignored, or None if it should be forwarded."""
    guild = _safe_getattr(message, "guild", None)
    if guild is None:
        return "dm"
    if guild_id is not None and _safe_getattr(guild, "id", None) != guild_id:
        return "other_guild"

    author = message.author
    if _safe_getattr(author, "bot", False):
        return "bot"
    if _safe_getattr(message, "webhook_id", None) is not None:
        return "webhook"

    msg_type = _safe_getattr(message, "type", discord.MessageType.default)
    if msg_type not in ALLOWED_MESSAGE_TYPES:
        return "system_message"

    ignored = {u.lower() for u in ignore_usernames}
    if str(_safe_getattr(author, "name", "")).lower() in ignored:
        return "ignored_username"

    content = _safe_getattr(message, "content", "") or ""
    attachments = _safe_getattr(message, "attachments", None) or []
    if not content.strip() and not attachments:
        return "empty"

    if forward_trigger(
        message,
        watch_channel_ids,
        watch_category_names,
        watch_category_ids,
        mention_usernames,
        mention_user_ids,
        mention_include_bot,
        bot_user,
    ) is None:
        return "unwatched_channel"

    return None


def should_forward(
    message: Any,
    watch_channel_ids: Iterable[int],
    ignore_usernames: Iterable[str],
    guild_id: Optional[int] = None,
    *,
    watch_category_names: Iterable[str] = (),
    watch_category_ids: Iterable[int] = (),
    mention_usernames: Iterable[str] = (),
    mention_user_ids: Iterable[int] = (),
    mention_include_bot: bool = False,
    bot_user: Any = None,
) -> bool:
    return ignore_reason(
        message,
        watch_channel_ids,
        ignore_usernames,
        guild_id,
        watch_category_names=watch_category_names,
        watch_category_ids=watch_category_ids,
        mention_usernames=mention_usernames,
        mention_user_ids=mention_user_ids,
        mention_include_bot=mention_include_bot,
        bot_user=bot_user,
    ) is None


def _iso_utc(dt: Any) -> str:
    if dt is None:
        return ""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat()


def build_payload(message: Any, trigger_reason: Optional[str] = None) -> dict[str, Any]:
    channel = message.channel
    is_thread = is_thread_channel(channel)
    parent_id = _safe_getattr(channel, "parent_id", None) if is_thread else None
    guild = message.guild
    author = message.author
    category_name, _ = channel_category(channel, guild)
    return {
        "event": "player_message",
        "guild_id": str(guild.id) if guild is not None else None,
        "channel_id": str(channel.id),
        "channel_name": _safe_getattr(channel, "name", "") or "",
        "parent_channel_id": str(parent_id) if parent_id is not None else None,
        "is_thread": is_thread,
        "author_id": str(author.id),
        "author_username": author.name,
        "author_display_name": _safe_getattr(author, "display_name", None) or author.name,
        "message_id": str(message.id),
        "content": message.content or "",
        "attachments": [a.url for a in (message.attachments or [])],
        "timestamp": _iso_utc(message.created_at),
        "message_url": message.jump_url,
        "category_name": category_name,
        "trigger_reason": trigger_reason,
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

    def _filter_kwargs(self) -> dict[str, Any]:
        cfg = self.config
        return {
            "watch_category_names": cfg.watch_category_names,
            "watch_category_ids": cfg.watch_category_ids,
            "mention_usernames": cfg.mention_usernames,
            "mention_user_ids": cfg.mention_user_ids,
            "mention_include_bot": cfg.mention_include_bot,
            "bot_user": self.user,
        }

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
        cfg = self.config
        log.info(
            "Connected to Discord as %s (id %s). Watching channels %s (+ their threads), "
            "categories %s / ids %s, mention usernames %s / ids %s, include bot mentions=%s; "
            "ignoring usernames %s.",
            user, _safe_getattr(user, "id", "?"),
            sorted(cfg.watch_channel_ids),
            sorted(cfg.watch_category_names),
            sorted(cfg.watch_category_ids),
            sorted(cfg.mention_usernames),
            sorted(cfg.mention_user_ids),
            cfg.mention_include_bot,
            sorted(cfg.ignore_usernames),
        )

    async def on_resumed(self) -> None:
        log.info("Discord session resumed after reconnect.")

    async def on_disconnect(self) -> None:
        log.warning("Disconnected from Discord Gateway; discord.py will reconnect automatically.")

    async def on_message(self, message: discord.Message) -> None:
        cfg = self.config
        kwargs = self._filter_kwargs()
        reason = ignore_reason(
            message, cfg.watch_channel_ids, cfg.ignore_usernames, cfg.guild_id, **kwargs
        )
        if reason is not None:
            return
        trigger = forward_trigger(
            message,
            cfg.watch_channel_ids,
            cfg.watch_category_names,
            cfg.watch_category_ids,
            cfg.mention_usernames,
            cfg.mention_user_ids,
            cfg.mention_include_bot,
            self.user,
        )
        payload = build_payload(message, trigger)
        log.info(
            "Player message %s in #%s (thread=%s, trigger=%s) from %s; forwarding.",
            payload["message_id"], payload["channel_name"], payload["is_thread"],
            payload["trigger_reason"], payload["author_username"],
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
    if not config.has_watch_rule():
        log.error(
            "No watch rules configured. Set WATCH_CHANNEL_IDS, WATCH_CATEGORY_NAMES, "
            "WATCH_CATEGORY_IDS, MENTION_USERNAMES, MENTION_USER_IDS, or MENTION_INCLUDE_BOT."
        )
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
