"""Discord -> webhook listener for Reno's play-by-post game, plus narrative dice.

Watches the Simple Adventures category (including channels created later and
their threads), configured channel IDs such as #dice, and @-mentions of the DM
PbP account or this listener in every other guild channel. POSTs a JSON payload
to WEBHOOK_URL when a real player post matches a watch rule.

The bot stays silent except for one approved exception: it may reply to
narrative roll commands and their Keep / Step Up buttons. It never posts on
its own. Secrets are read from environment variables only and are never logged.
"""

from __future__ import annotations

import asyncio
import logging
import os
import random
import re
import signal
import sys
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Iterable, Optional, Union

import aiohttp
import discord
from discord import app_commands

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
DEFAULT_ENABLE_DICE = "true"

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
        self.enable_dice = parse_bool(
            os.environ.get("ENABLE_DICE", DEFAULT_ENABLE_DICE),
            default=True,
        )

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
# Narrative dice (pure helpers, unit tested)
# --------------------------------------------------------------------------- #

TIER_TO_SIZE = {1: 4, 2: 6, 3: 8, 4: 10, 5: 12}
SIZE_TO_TIER = {size: tier for tier, size in TIER_TO_SIZE.items()}
DIE_SIZES = (4, 6, 8, 10, 12)
MAX_EXPLOSIONS = 100
NARRATIVE_USAGE = (
    "Usage: `/narrative`, `!narr 2 1`, `!narr d2 - c1`, `/r narr d2 - c1`, or `d2-c1`. "
    "Tiers are 1–5 (d4, d6, d8, d10, d12)."
)
TIE_BUTTON_DENIED = "Only the roller can choose."
TIE_PROMPT_INACTIVE = "This roll prompt is no longer active."
DICE_DISABLED_MESSAGE = "The narrative dice roller is turned off."

_BANG_NARR_RE = re.compile(r"^!narr(?:\s+(.*))?$", re.IGNORECASE | re.DOTALL)
_SLASH_R_NARR_RE = re.compile(r"^/r\s+narr(?:\s+(.*))?$", re.IGNORECASE | re.DOTALL)
_BARE_DN_CN_RE = re.compile(r"^d\s*\d+\s*-\s*c\s*\d+$", re.IGNORECASE)
_DN_CN_PAIR_RE = re.compile(
    r"^d\s*(\d+)\s*-\s*c\s*(\d+)$",
    re.IGNORECASE,
)
_NARR_ARGS_RE = re.compile(
    r"^(?:d\s*)?(\d+)\s*-?\s*(?:c\s*)?(\d+)$",
    re.IGNORECASE,
)


def tier_to_size(tier: int) -> int:
    try:
        return TIER_TO_SIZE[int(tier)]
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError(f"invalid narrative tier: {tier!r}") from exc


def size_to_tier(size: int) -> int:
    try:
        return SIZE_TO_TIER[int(size)]
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError(f"invalid narrative die size: {size!r}") from exc


def _valid_tier(value: int) -> bool:
    return value in TIER_TO_SIZE


def parse_narrative_command(content: Optional[str]) -> Union[tuple[int, int], str, None]:
    """Parse a narrative roll command.

    Returns (destiny_tier, calamity_tier), the string ``\"hint\"`` when the
    message looks like a command but is invalid, or None when it is not a command.
    """
    if content is None:
        return None
    text = content.strip()
    if not text:
        return None

    bang = _BANG_NARR_RE.fullmatch(text)
    slash = _SLASH_R_NARR_RE.fullmatch(text)
    if bang or slash:
        args = ((bang or slash).group(1) or "").strip()
        if not args:
            return "hint"
        pair = _NARR_ARGS_RE.fullmatch(args) or _DN_CN_PAIR_RE.fullmatch(args)
        if pair is None:
            return "hint"
        destiny, calamity = int(pair.group(1)), int(pair.group(2))
        if _valid_tier(destiny) and _valid_tier(calamity):
            return destiny, calamity
        return "hint"

    if _BARE_DN_CN_RE.fullmatch(text):
        pair = _DN_CN_PAIR_RE.fullmatch(text)
        if pair is None:
            return "hint"
        destiny, calamity = int(pair.group(1)), int(pair.group(2))
        if _valid_tier(destiny) and _valid_tier(calamity):
            return destiny, calamity
        return "hint"

    return None


def roll_exploding(size: int, rng: Any) -> list[int]:
    """Roll one die, exploding (reroll and add) while it shows its maximum face."""
    if size not in DIE_SIZES:
        raise ValueError(f"invalid die size: {size!r}")
    faces: list[int] = []
    for _ in range(MAX_EXPLOSIONS):
        face = int(rng.randint(1, size))
        faces.append(face)
        if face != size:
            return faces
    log.warning("Stopped exploding d%s after %d max faces.", size, MAX_EXPLOSIONS)
    return faces


def format_die_faces(faces: list[int]) -> str:
    if not faces:
        return "0"
    if len(faces) == 1:
        return str(faces[0])
    parts = [f"{face} 💥" for face in faces[:-1]]
    parts.append(str(faces[-1]))
    return f"{' + '.join(parts)} = {sum(faces)}"


def _format_die_clause(label: str, size: int, faces: list[int]) -> str:
    work = format_die_faces(faces)
    if len(faces) == 1:
        return f"{label} d{size}: **{work}**"
    return f"{label} d{size}: {work}"


@dataclass
class NarrativeRoll:
    destiny_size: int
    calamity_size: int
    destiny_rolls: list[int]
    calamity_rolls: list[int]
    destiny_total: int = 0
    calamity_total: int = 0
    result: int = 0
    outcome: str = "tie"
    destiny_points: int = 0
    calamity_points: int = 0

    def __post_init__(self) -> None:
        self.destiny_total = sum(self.destiny_rolls)
        self.calamity_total = sum(self.calamity_rolls)
        self.result = self.destiny_total - self.calamity_total
        if self.result > 0:
            self.outcome = "destiny"
            self.destiny_points = self.result
            self.calamity_points = 0
        elif self.result < 0:
            self.outcome = "calamity"
            self.destiny_points = 0
            self.calamity_points = -self.result
        else:
            self.outcome = "tie"
            self.destiny_points = 0
            self.calamity_points = 0

    def chain_entry(self) -> dict[str, Any]:
        return {
            "destiny_size": self.destiny_size,
            "calamity_size": self.calamity_size,
            "destiny_rolls": list(self.destiny_rolls),
            "calamity_rolls": list(self.calamity_rolls),
            "destiny_total": self.destiny_total,
            "calamity_total": self.calamity_total,
            "result": self.result,
        }


def resolve_narrative_roll(destiny_size: int, calamity_size: int, rng: Any) -> NarrativeRoll:
    return NarrativeRoll(
        destiny_size=destiny_size,
        calamity_size=calamity_size,
        destiny_rolls=roll_exploding(destiny_size, rng),
        calamity_rolls=roll_exploding(calamity_size, rng),
    )


def roll_from_faces(
    destiny_size: int,
    calamity_size: int,
    destiny_rolls: list[int],
    calamity_rolls: list[int],
) -> NarrativeRoll:
    return NarrativeRoll(
        destiny_size=destiny_size,
        calamity_size=calamity_size,
        destiny_rolls=list(destiny_rolls),
        calamity_rolls=list(calamity_rolls),
    )


def step_up_size(size: int) -> int:
    if size not in DIE_SIZES:
        raise ValueError(f"invalid die size: {size!r}")
    if size >= 12:
        return 12
    return DIE_SIZES[DIE_SIZES.index(size) + 1]


def step_up_sizes(destiny_size: int, calamity_size: int) -> tuple[int, int]:
    return step_up_size(destiny_size), step_up_size(calamity_size)


def can_step_up(destiny_size: int, calamity_size: int) -> bool:
    return not (destiny_size >= 12 and calamity_size >= 12)


def _outcome_phrase(roll: NarrativeRoll, *, kept: bool = False) -> str:
    if roll.outcome == "destiny":
        noun = "point" if roll.destiny_points == 1 else "points"
        return f"**+{roll.destiny_points} Destiny {noun}**"
    if roll.outcome == "calamity":
        noun = "point" if roll.calamity_points == 1 else "points"
        return f"**{roll.calamity_points} Calamity {noun}**"
    if kept:
        return "**Tie** (kept, no points)"
    return "**Tie**"


def _tie_summary(roll: NarrativeRoll) -> str:
    destiny = format_die_faces(roll.destiny_rolls)
    calamity = format_die_faces(roll.calamity_rolls)
    return f"Tie (d{roll.destiny_size} − d{roll.calamity_size}: {destiny} − {calamity})"


def format_narrative_result(
    roller_mention: str,
    display_name: Optional[str],
    roll: NarrativeRoll,
    *,
    chain: Optional[list[NarrativeRoll]] = None,
    stepped_up: bool = False,
    kept: bool = False,
    prompt_tie: bool = False,
) -> str:
    who = roller_mention
    if display_name:
        who = f"{roller_mention} ({display_name})"
    current = (
        f"{_format_die_clause('Destiny', roll.destiny_size, roll.destiny_rolls)} − "
        f"{_format_die_clause('Calamity', roll.calamity_size, roll.calamity_rolls)} → "
        f"{_outcome_phrase(roll, kept=kept)}"
    )
    parts: list[str] = []
    for prior in chain or []:
        parts.append(_tie_summary(prior))
        parts.append("Stepped up")
    if stepped_up and not chain:
        parts.append("Stepped up")
    parts.append(current)
    line = f"🎲 {who} — " + " → ".join(parts)
    if prompt_tie and roll.outcome == "tie" and not kept:
        if can_step_up(roll.destiny_size, roll.calamity_size):
            line += "\nKeep this result, or step up both dice?"
        else:
            line += "\nBoth dice are already d12. Keep this tie?"
    return line


def can_press_tie_button(
    user_id: int,
    username: str,
    roller_id: int,
    ignore_usernames: Iterable[str],
) -> bool:
    if int(user_id) == int(roller_id):
        return True
    ignored = {name.lower() for name in ignore_usernames}
    return str(username or "").lower() in ignored


@dataclass
class TiePromptState:
    roller_id: int
    destiny_size: int
    calamity_size: int
    destiny_rolls: list[int]
    calamity_rolls: list[int]
    chain: list[NarrativeRoll] = field(default_factory=list)

    def current_roll(self) -> NarrativeRoll:
        return roll_from_faces(
            self.destiny_size, self.calamity_size, self.destiny_rolls, self.calamity_rolls
        )


def _encode_faces(faces: list[int]) -> str:
    return ".".join(str(face) for face in faces)


def _decode_faces(token: str) -> Optional[list[int]]:
    if not token:
        return None
    if token.startswith("t") and token[1:].isdigit():
        return [int(token[1:])]
    faces: list[int] = []
    for part in token.split("."):
        if not part.isdigit():
            return None
        faces.append(int(part))
    return faces or None


def _encode_chain_step(roll: NarrativeRoll, *, totals_only: bool = False) -> str:
    if totals_only:
        destiny = f"t{roll.destiny_total}"
        calamity = f"t{roll.calamity_total}"
    else:
        destiny = _encode_faces(roll.destiny_rolls)
        calamity = _encode_faces(roll.calamity_rolls)
    return f"{roll.destiny_size}x{roll.calamity_size}.{destiny}-{calamity}"


def _decode_chain_step(token: str) -> Optional[NarrativeRoll]:
    match = re.fullmatch(r"(\d+)x(\d+)\.([0-9.t]+)-([0-9.t]+)", token)
    if match is None:
        return None
    destiny_size = int(match.group(1))
    calamity_size = int(match.group(2))
    destiny_rolls = _decode_faces(match.group(3))
    calamity_rolls = _decode_faces(match.group(4))
    if destiny_rolls is None or calamity_rolls is None:
        return None
    if destiny_size not in DIE_SIZES or calamity_size not in DIE_SIZES:
        return None
    return roll_from_faces(destiny_size, calamity_size, destiny_rolls, calamity_rolls)


def _custom_id_body(state: TiePromptState, *, chain_totals: bool, current_totals: bool) -> str:
    if current_totals:
        destiny = f"t{sum(state.destiny_rolls)}"
        calamity = f"t{sum(state.calamity_rolls)}"
    else:
        destiny = _encode_faces(state.destiny_rolls)
        calamity = _encode_faces(state.calamity_rolls)
    chain = "_".join(_encode_chain_step(step, totals_only=chain_totals) for step in state.chain)
    return (
        f"{state.roller_id}:{state.destiny_size}x{state.calamity_size}:"
        f"{destiny}:{calamity}:{chain}"
    )


def encode_tie_custom_id(action: str, state: TiePromptState) -> str:
    flag = "k" if action == "keep" else "s" if action == "step" else ""
    if not flag:
        raise ValueError(f"invalid tie action: {action!r}")
    for chain_totals, current_totals in ((False, False), (True, False), (True, True)):
        custom_id = f"nr:{flag}:{_custom_id_body(state, chain_totals=chain_totals, current_totals=current_totals)}"
        if len(custom_id) <= 100:
            return custom_id
    # Last resort: drop the chain faces entirely but keep sizes via totals-only steps.
    custom_id = f"nr:{flag}:{_custom_id_body(state, chain_totals=True, current_totals=True)}"
    return custom_id[:100]


def decode_tie_custom_id(custom_id: Optional[str]) -> Optional[tuple[str, TiePromptState]]:
    if not custom_id:
        return None
    match = re.fullmatch(
        r"nr:([ks]):(\d+):(\d+)x(\d+):([0-9.t]+):([0-9.t]+):(.*)",
        custom_id,
    )
    if match is None:
        return None
    action = "keep" if match.group(1) == "k" else "step"
    roller_id = int(match.group(2))
    destiny_size = int(match.group(3))
    calamity_size = int(match.group(4))
    destiny_rolls = _decode_faces(match.group(5))
    calamity_rolls = _decode_faces(match.group(6))
    if destiny_rolls is None or calamity_rolls is None:
        return None
    if destiny_size not in DIE_SIZES or calamity_size not in DIE_SIZES:
        return None
    chain: list[NarrativeRoll] = []
    raw_chain = match.group(7)
    if raw_chain:
        for token in raw_chain.split("_"):
            step = _decode_chain_step(token)
            if step is None:
                return None
            chain.append(step)
    state = TiePromptState(
        roller_id=roller_id,
        destiny_size=destiny_size,
        calamity_size=calamity_size,
        destiny_rolls=destiny_rolls,
        calamity_rolls=calamity_rolls,
        chain=chain,
    )
    return action, state


def _channel_ids_and_names(channel: Any, guild: Any) -> dict[str, Any]:
    is_thread = is_thread_channel(channel)
    parent_id = _safe_getattr(channel, "parent_id", None) if is_thread else None
    parent = resolve_thread_parent(channel, guild) if is_thread else None
    channel_id = _safe_getattr(channel, "id", None)
    channel_name = _safe_getattr(channel, "name", "") or ""
    if is_thread:
        parent_name = _safe_getattr(parent, "name", None) if parent is not None else None
        return {
            "channel_id": str(parent_id) if parent_id is not None else str(channel_id),
            "channel_name": parent_name or channel_name,
            "parent_channel_id": str(parent_id) if parent_id is not None else None,
            "is_thread": True,
            "thread_id": str(channel_id) if channel_id is not None else None,
            "thread_name": channel_name,
        }
    return {
        "channel_id": str(channel_id) if channel_id is not None else None,
        "channel_name": channel_name,
        "parent_channel_id": None,
        "is_thread": False,
        "thread_id": None,
        "thread_name": None,
    }


def build_narrative_payload(
    *,
    message: Any = None,
    roll: NarrativeRoll,
    chain: Optional[list[NarrativeRoll]] = None,
    reply_id: Any,
    reply_url: str,
    guild: Any = None,
    channel: Any = None,
    roller: Any = None,
) -> dict[str, Any]:
    guild = guild if guild is not None else _safe_getattr(message, "guild", None)
    channel = channel if channel is not None else _safe_getattr(message, "channel", None)
    roller = roller if roller is not None else _safe_getattr(message, "author", None)
    location = _channel_ids_and_names(channel, guild)
    created = datetime.now(timezone.utc)
    return {
        "event": "narrative_roll",
        "guild_id": str(guild.id) if guild is not None else None,
        "guild_name": _safe_getattr(guild, "name", None),
        "channel_id": location["channel_id"],
        "channel_name": location["channel_name"],
        "parent_channel_id": location["parent_channel_id"],
        "is_thread": location["is_thread"],
        "thread_id": location["thread_id"],
        "thread_name": location["thread_name"],
        "roller_id": str(_safe_getattr(roller, "id", "")),
        "roller_username": _safe_getattr(roller, "name", "") or "",
        "roller_display_name": (
            _safe_getattr(roller, "display_name", None)
            or _safe_getattr(roller, "name", "")
            or ""
        ),
        "destiny_size": roll.destiny_size,
        "calamity_size": roll.calamity_size,
        "destiny_rolls": list(roll.destiny_rolls),
        "calamity_rolls": list(roll.calamity_rolls),
        "destiny_total": roll.destiny_total,
        "calamity_total": roll.calamity_total,
        "result": roll.result,
        "outcome": roll.outcome,
        "destiny_points": roll.destiny_points,
        "calamity_points": roll.calamity_points,
        "step_up_chain": [step.chain_entry() for step in (chain or [])],
        "message_id": str(reply_id),
        "message_url": reply_url,
        "timestamp": _iso_utc(created),
    }


def narrative_tier_choices() -> list[app_commands.Choice[int]]:
    return [
        app_commands.Choice(name=f"Tier {tier} (d{size})", value=tier)
        for tier, size in TIER_TO_SIZE.items()
    ]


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

def _prompt_is_open(message: Any) -> bool:
    components = _safe_getattr(message, "components", None) or []
    for row in components:
        children = _safe_getattr(row, "children", None) or []
        for child in children:
            custom_id = str(_safe_getattr(child, "custom_id", "") or "")
            disabled = bool(_safe_getattr(child, "disabled", False))
            if custom_id.startswith("nr:") and not disabled:
                return True
    return False


class NarrativeTieButton(discord.ui.DynamicItem[discord.ui.Button], template=r"nr:(?P<flag>[ks]):(?P<body>.+)"):
    """Persistent Keep / Step Up button. Roll state lives in custom_id."""

    def __init__(
        self,
        flag: str,
        body: str,
        *,
        disabled: bool = False,
    ) -> None:
        keep = flag == "k"
        super().__init__(
            discord.ui.Button(
                label="Keep" if keep else "Step Up",
                style=discord.ButtonStyle.secondary if keep else discord.ButtonStyle.primary,
                custom_id=f"nr:{flag}:{body}",
                disabled=disabled,
            )
        )
        self.flag = flag
        self.body = body

    @classmethod
    async def from_custom_id(
        cls,
        interaction: discord.Interaction,
        item: discord.ui.Button,
        match: re.Match[str],
        /,
    ) -> "NarrativeTieButton":
        return cls(match["flag"], match["body"], disabled=bool(item.disabled))

    async def callback(self, interaction: discord.Interaction) -> None:
        client = interaction.client
        handler = getattr(client, "handle_tie_button", None)
        if not callable(handler):
            if not interaction.response.is_done():
                await interaction.response.send_message(TIE_PROMPT_INACTIVE, ephemeral=True)
            return
        await handler(interaction, "keep" if self.flag == "k" else "step", f"nr:{self.flag}:{self.body}")


def build_tie_view(state: TiePromptState, *, disabled: bool = False) -> discord.ui.View:
    view = discord.ui.View(timeout=None)
    keep_id = encode_tie_custom_id("keep", state)
    view.add_item(NarrativeTieButton("k", keep_id.split(":", 2)[2], disabled=disabled))
    if can_step_up(state.destiny_size, state.calamity_size):
        step_id = encode_tie_custom_id("step", state)
        view.add_item(NarrativeTieButton("s", step_id.split(":", 2)[2], disabled=disabled))
    if disabled:
        for item in view.children:
            item.disabled = True  # type: ignore[attr-defined]
    return view


class WatcherClient(discord.Client):
    def __init__(self, config: Config, rng: Any = None) -> None:
        intents = discord.Intents.default()
        intents.guilds = True
        intents.messages = True
        intents.message_content = True
        super().__init__(intents=intents)
        self.config = config
        self.session: Optional[aiohttp.ClientSession] = None
        self._pending: set[asyncio.Task[Any]] = set()
        self.tree = app_commands.CommandTree(self)
        self.rng = rng if rng is not None else random.SystemRandom()
        self._tie_locks: set[int] = set()
        self._resolved_ties: set[int] = set()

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

    def _register_narrative_command(self) -> None:
        if self.config.guild_id is None:
            return
        guild = discord.Object(id=self.config.guild_id)
        choices = narrative_tier_choices()

        @self.tree.command(
            name="narrative",
            description="Roll a Destiny die minus a Calamity die.",
            guild=guild,
        )
        @app_commands.describe(
            destiny="Destiny die tier",
            calamity="Calamity die tier",
        )
        @app_commands.choices(destiny=choices, calamity=choices)
        async def narrative(
            interaction: discord.Interaction,
            destiny: int,
            calamity: int,
        ) -> None:
            await self._handle_narrative_slash(interaction, int(destiny), int(calamity))

    async def setup_hook(self) -> None:
        self.session = aiohttp.ClientSession()
        self.add_dynamic_items(NarrativeTieButton)
        self._register_narrative_command()
        if self.config.guild_id is not None:
            guild = discord.Object(id=self.config.guild_id)
            try:
                synced = await self.tree.sync(guild=guild)
                log.info("Synced %d guild application command(s).", len(synced))
            except discord.HTTPException as exc:
                log.warning(
                    "Could not sync guild application commands (%s). "
                    "Re-invite the bot with the applications.commands scope.",
                    type(exc).__name__,
                )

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
            "ignoring usernames %s; narrative dice=%s.",
            user, _safe_getattr(user, "id", "?"),
            sorted(cfg.watch_channel_ids),
            sorted(cfg.watch_category_names),
            sorted(cfg.watch_category_ids),
            sorted(cfg.mention_usernames),
            sorted(cfg.mention_user_ids),
            cfg.mention_include_bot,
            sorted(cfg.ignore_usernames),
            cfg.enable_dice,
        )

    async def on_resumed(self) -> None:
        log.info("Discord session resumed after reconnect.")

    async def on_disconnect(self) -> None:
        log.warning("Disconnected from Discord Gateway; discord.py will reconnect automatically.")

    async def on_message(self, message: discord.Message) -> None:
        await self._maybe_handle_narrative_message(message)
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

    def _narrative_author_ok(self, author: Any, webhook_id: Any = None) -> bool:
        if author is None:
            return False
        if _safe_getattr(author, "bot", False):
            return False
        if webhook_id is not None:
            return False
        return True

    def _in_configured_guild(self, guild: Any) -> bool:
        if guild is None:
            return False
        if self.config.guild_id is not None and _safe_getattr(guild, "id", None) != self.config.guild_id:
            return False
        return True

    async def _maybe_handle_narrative_message(self, message: discord.Message) -> None:
        if not self.config.enable_dice:
            return
        if not self._in_configured_guild(message.guild):
            return
        if not self._narrative_author_ok(message.author, message.webhook_id):
            return
        msg_type = _safe_getattr(message, "type", discord.MessageType.default)
        if msg_type not in ALLOWED_MESSAGE_TYPES:
            return
        parsed = parse_narrative_command(message.content or "")
        if parsed is None:
            return
        if parsed == "hint":
            await self._safe_reply(message, NARRATIVE_USAGE)
            return
        destiny_tier, calamity_tier = parsed
        await self._execute_narrative_roll(
            destiny_size=tier_to_size(destiny_tier),
            calamity_size=tier_to_size(calamity_tier),
            guild=message.guild,
            channel=message.channel,
            roller=message.author,
            source_message=message,
        )

    async def _handle_narrative_slash(
        self,
        interaction: discord.Interaction,
        destiny_tier: int,
        calamity_tier: int,
    ) -> None:
        if not self._in_configured_guild(interaction.guild):
            await interaction.response.send_message("This command only works in the configured server.", ephemeral=True)
            return
        if not self.config.enable_dice:
            await interaction.response.send_message(DICE_DISABLED_MESSAGE, ephemeral=True)
            return
        if not self._narrative_author_ok(interaction.user):
            await interaction.response.send_message("Only players can roll narrative dice.", ephemeral=True)
            return
        if not (_valid_tier(destiny_tier) and _valid_tier(calamity_tier)):
            await interaction.response.send_message(NARRATIVE_USAGE, ephemeral=True)
            return
        await self._execute_narrative_roll(
            destiny_size=tier_to_size(destiny_tier),
            calamity_size=tier_to_size(calamity_tier),
            guild=interaction.guild,
            channel=interaction.channel,
            roller=interaction.user,
            interaction=interaction,
        )

    async def _execute_narrative_roll(
        self,
        *,
        destiny_size: int,
        calamity_size: int,
        guild: Any,
        channel: Any,
        roller: Any,
        source_message: Any = None,
        interaction: Optional[discord.Interaction] = None,
        chain: Optional[list[NarrativeRoll]] = None,
        edit_message: Any = None,
        stepped_up: bool = False,
    ) -> None:
        roll = resolve_narrative_roll(destiny_size, calamity_size, self.rng)
        chain = list(chain or [])
        mention = f"<@{_safe_getattr(roller, 'id', '')}>"
        display = _safe_getattr(roller, "display_name", None) or _safe_getattr(roller, "name", None)
        prompt_tie = roll.outcome == "tie"
        content = format_narrative_result(
            mention,
            display,
            roll,
            chain=chain,
            stepped_up=stepped_up,
            prompt_tie=prompt_tie,
        )
        view: Optional[discord.ui.View] = None
        if prompt_tie:
            state = TiePromptState(
                roller_id=int(roller.id),
                destiny_size=roll.destiny_size,
                calamity_size=roll.calamity_size,
                destiny_rolls=list(roll.destiny_rolls),
                calamity_rolls=list(roll.calamity_rolls),
                chain=chain,
            )
            view = build_tie_view(state)
        allowed = discord.AllowedMentions(everyone=False, roles=False, users=[roller] if roller is not None else False)
        sent = await self._send_or_edit_roll(
            content=content,
            view=view,
            allowed=allowed,
            source_message=source_message,
            interaction=interaction,
            edit_message=edit_message,
            channel=channel,
        )
        if sent is None:
            return
        if roll.outcome != "tie":
            await self._forward_narrative_roll(
                roll=roll,
                chain=chain,
                guild=guild,
                channel=channel,
                roller=roller,
                reply=sent,
            )

    async def _send_or_edit_roll(
        self,
        *,
        content: str,
        view: Optional[discord.ui.View],
        allowed: discord.AllowedMentions,
        source_message: Any,
        interaction: Optional[discord.Interaction],
        edit_message: Any,
        channel: Any,
    ) -> Any:
        kwargs: dict[str, Any] = {
            "content": content,
            "allowed_mentions": allowed,
        }
        if view is not None:
            kwargs["view"] = view
        elif edit_message is not None:
            kwargs["view"] = discord.ui.View(timeout=None)
        try:
            if edit_message is not None:
                await edit_message.edit(**kwargs)
                return edit_message
            if interaction is not None:
                if interaction.response.is_done():
                    return await interaction.followup.send(**kwargs)
                await interaction.response.send_message(**kwargs)
                return await interaction.original_response()
            if source_message is not None:
                return await source_message.reply(**kwargs)
            if channel is not None:
                return await channel.send(**kwargs)
        except discord.HTTPException as exc:
            log.warning("Could not send narrative roll reply (%s).", type(exc).__name__)
        return None

    async def handle_tie_button(
        self,
        interaction: discord.Interaction,
        action: str,
        custom_id: str,
    ) -> None:
        if not self.config.enable_dice:
            await self._ephemeral(interaction, DICE_DISABLED_MESSAGE)
            return
        decoded = decode_tie_custom_id(custom_id)
        if decoded is None:
            await self._ephemeral(interaction, TIE_PROMPT_INACTIVE)
            return
        decoded_action, state = decoded
        if decoded_action != action:
            await self._ephemeral(interaction, TIE_PROMPT_INACTIVE)
            return
        user = interaction.user
        if not can_press_tie_button(
            _safe_getattr(user, "id", 0),
            str(_safe_getattr(user, "name", "") or ""),
            state.roller_id,
            self.config.ignore_usernames,
        ):
            await self._ephemeral(interaction, TIE_BUTTON_DENIED)
            return
        message = interaction.message
        message_id = _safe_getattr(message, "id", None)
        if message_id is not None and (message_id in self._resolved_ties or message_id in self._tie_locks):
            await self._ephemeral(interaction, TIE_PROMPT_INACTIVE)
            return
        if message is None or not _prompt_is_open(message):
            await self._ephemeral(interaction, TIE_PROMPT_INACTIVE)
            return
        if action == "step" and not can_step_up(state.destiny_size, state.calamity_size):
            await self._ephemeral(interaction, TIE_PROMPT_INACTIVE)
            return

        if message_id is not None:
            self._tie_locks.add(message_id)
        try:
            await interaction.response.defer()
            if action == "keep":
                await self._finalize_keep(interaction, state, message)
            else:
                await self._perform_step_up(interaction, state, message)
        finally:
            if message_id is not None:
                self._tie_locks.discard(message_id)

    async def _finalize_keep(
        self,
        interaction: discord.Interaction,
        state: TiePromptState,
        message: Any,
    ) -> None:
        roll = state.current_roll()
        roller = await self._resolve_roller(interaction, state.roller_id)
        mention = f"<@{state.roller_id}>"
        display = _safe_getattr(roller, "display_name", None) or _safe_getattr(roller, "name", None)
        content = format_narrative_result(
            mention, display, roll, chain=state.chain, kept=True,
        )
        view = build_tie_view(state, disabled=True)
        try:
            await message.edit(content=content, view=view, allowed_mentions=discord.AllowedMentions.none())
        except discord.HTTPException as exc:
            log.warning("Could not finalize kept tie (%s).", type(exc).__name__)
            return
        message_id = _safe_getattr(message, "id", None)
        if message_id is not None:
            self._resolved_ties.add(message_id)
        await self._forward_narrative_roll(
            roll=roll,
            chain=state.chain,
            guild=interaction.guild,
            channel=interaction.channel,
            roller=roller,
            reply=message,
        )

    async def _perform_step_up(
        self,
        interaction: discord.Interaction,
        state: TiePromptState,
        message: Any,
    ) -> None:
        prior = state.current_roll()
        new_destiny, new_calamity = step_up_sizes(state.destiny_size, state.calamity_size)
        roller = await self._resolve_roller(interaction, state.roller_id)
        await self._execute_narrative_roll(
            destiny_size=new_destiny,
            calamity_size=new_calamity,
            guild=interaction.guild,
            channel=interaction.channel,
            roller=roller,
            chain=[*state.chain, prior],
            edit_message=message,
            stepped_up=True,
        )
        message_id = _safe_getattr(message, "id", None)
        refreshed = message
        channel = interaction.channel
        fetch = getattr(channel, "fetch_message", None) if channel is not None else None
        if callable(fetch) and message_id is not None:
            try:
                refreshed = await fetch(message_id)
            except Exception:  # noqa: BLE001
                refreshed = message
        if message_id is not None and not _prompt_is_open(refreshed):
            self._resolved_ties.add(message_id)

    async def _resolve_roller(self, interaction: discord.Interaction, roller_id: int) -> Any:
        guild = interaction.guild
        if guild is not None:
            member = guild.get_member(roller_id)
            if member is not None:
                return member
        user = interaction.client.get_user(roller_id)
        if user is not None:
            return user
        if _safe_getattr(interaction.user, "id", None) == roller_id:
            return interaction.user
        return SimpleUser(roller_id)

    async def _ephemeral(self, interaction: discord.Interaction, text: str) -> None:
        try:
            if interaction.response.is_done():
                await interaction.followup.send(text, ephemeral=True)
            else:
                await interaction.response.send_message(text, ephemeral=True)
        except discord.HTTPException as exc:
            log.warning("Could not send ephemeral narrative response (%s).", type(exc).__name__)

    async def _safe_reply(self, message: discord.Message, text: str) -> None:
        try:
            await message.reply(text, mention_author=False, allowed_mentions=discord.AllowedMentions.none())
        except discord.HTTPException as exc:
            log.warning("Could not send narrative usage hint (%s).", type(exc).__name__)

    async def _forward_narrative_roll(
        self,
        *,
        roll: NarrativeRoll,
        chain: list[NarrativeRoll],
        guild: Any,
        channel: Any,
        roller: Any,
        reply: Any,
    ) -> None:
        reply_id = _safe_getattr(reply, "id", "")
        reply_url = _safe_getattr(reply, "jump_url", "") or ""
        payload = build_narrative_payload(
            roll=roll,
            chain=chain,
            reply_id=reply_id,
            reply_url=reply_url,
            guild=guild,
            channel=channel,
            roller=roller,
        )
        log.info(
            "Narrative roll %s in #%s by %s outcome=%s; forwarding.",
            payload["message_id"], payload["channel_name"], payload["roller_username"], payload["outcome"],
        )
        task = asyncio.create_task(self._forward(payload))
        self._pending.add(task)
        task.add_done_callback(self._pending.discard)

    async def _forward(self, payload: dict[str, Any]) -> None:
        if self.session is None or self.session.closed:
            self.session = aiohttp.ClientSession()
        await post_webhook(self.session, self.config.webhook_url, self.config.webhook_secret, payload)


class SimpleUser:
    def __init__(self, uid: int) -> None:
        self.id = uid
        self.name = str(uid)
        self.display_name = str(uid)
        self.bot = False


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
