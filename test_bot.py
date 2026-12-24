"""Unit tests for bot.py (stdlib unittest)."""

import os
import unittest
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import patch

import discord
from aiohttp import web

import bot


DICE_ID = 1492204859871723570
TESTING_CHANNEL_ID = 1585395240007630928
CATEGORY_ID = 1492200000000000001
OTHER_CATEGORY_ID = 1492200000000000002
WATCH = {DICE_ID}
WATCH_CATEGORIES = {"simple adventures"}
WATCH_CATEGORY_IDS: set[int] = set()
IGNORE = {"insanities6783"}
MENTION_USERS = {"insanities6783"}
GUILD = 1130151460361998386
THREAD_ID = 1585400000000000001
BOT_USER_ID = 9001


def user(name="playerone", bot_flag=False, display=None, uid=42):
    return SimpleNamespace(id=uid, name=name, display_name=display or name.title(), bot=bot_flag)


def category(cid=CATEGORY_ID, name="Simple Adventures"):
    return SimpleNamespace(id=cid, name=name, type=discord.ChannelType.category)


def text_channel(cid=DICE_ID, name="dice", cat=None, category_id=None, guild=None):
    cat_id = category_id if category_id is not None else (cat.id if cat is not None else None)
    return SimpleNamespace(
        id=cid,
        name=name,
        type=discord.ChannelType.text,
        parent_id=None,
        category=cat,
        category_id=cat_id,
        guild=guild,
    )


def thread(tid=THREAD_ID, parent=DICE_ID, name="Scene 1: Cold Coin and Warm Fire",
           parent_channel=None, guild=None):
    return SimpleNamespace(
        id=tid,
        name=name,
        type=discord.ChannelType.public_thread,
        parent_id=parent,
        parent=parent_channel,
        owner_id=1,
        guild=guild,
    )


def guild_with_channels(*channels):
    by_id = {ch.id: ch for ch in channels}

    def get_channel(cid):
        return by_id.get(cid)

    return SimpleNamespace(id=GUILD, get_channel=get_channel)


BOT_USER = user(name="pbp-watcher", uid=BOT_USER_ID, display="PbP Watcher")


def message(channel=None, author=None, content="I open the door.", guild_id=GUILD,
            webhook_id=None, mtype=discord.MessageType.default, attachments=(), mid=999,
            mentions=(), guild=None):
    channel = channel if channel is not None else text_channel()
    if guild is None:
        guild = SimpleNamespace(id=guild_id) if guild_id is not None else None
    elif guild_id is None:
        guild = None
    return SimpleNamespace(
        id=mid,
        channel=channel,
        author=author or user(),
        content=content,
        guild=guild,
        webhook_id=webhook_id,
        type=mtype,
        attachments=[SimpleNamespace(url=u) for u in attachments],
        mentions=list(mentions),
        created_at=datetime(2026, 12, 23, 22, 32, 0, tzinfo=timezone.utc),
        jump_url=f"https://discord.com/channels/{guild_id}/{channel.id}/{mid}",
    )


FILTER_KW = dict(
    watch_category_names=WATCH_CATEGORIES,
    watch_category_ids=WATCH_CATEGORY_IDS,
    mention_usernames=MENTION_USERS,
    mention_user_ids=set(),
    mention_include_bot=True,
    bot_user=BOT_USER,
)


def fwd(msg, **overrides):
    kw = dict(FILTER_KW)
    kw.update(overrides)
    return bot.should_forward(msg, WATCH, IGNORE, GUILD, **kw)


def reason(msg, **overrides):
    kw = dict(FILTER_KW)
    kw.update(overrides)
    return bot.ignore_reason(msg, WATCH, IGNORE, GUILD, **kw)


def trigger(msg, **overrides):
    kw = dict(
        watch_category_names=WATCH_CATEGORIES,
        watch_category_ids=WATCH_CATEGORY_IDS,
        mention_usernames=MENTION_USERS,
        mention_user_ids=set(),
        mention_include_bot=True,
        bot_user=BOT_USER,
    )
    kw.update(overrides)
    return bot.forward_trigger(msg, WATCH, **kw)


class FilterTests(unittest.TestCase):
    def test_watched_channel_forwarded(self):
        self.assertTrue(fwd(message()))
        self.assertEqual(trigger(message()), "watched_channel")

    def test_watched_thread_forwarded(self):
        self.assertTrue(fwd(message(channel=thread())))
        self.assertEqual(trigger(message(channel=thread())), "watched_channel")

    def test_dice_channel_and_thread_forwarded(self):
        dice = text_channel(cid=DICE_ID, name="dice")
        self.assertTrue(fwd(message(channel=dice)))
        self.assertEqual(trigger(message(channel=dice)), "watched_channel")
        dice_thread = thread(parent=DICE_ID, name="rolls", parent_channel=dice)
        self.assertTrue(fwd(message(channel=dice_thread)))
        self.assertEqual(trigger(message(channel=dice_thread)), "watched_channel")

    def test_bot_ignored(self):
        self.assertFalse(fwd(message(author=user(bot_flag=True))))
        self.assertEqual(reason(message(author=user(bot_flag=True))), "bot")

    def test_webhook_ignored(self):
        m = message(author=user(name="Tupperbox"), webhook_id=123)
        self.assertFalse(fwd(m))
        self.assertEqual(reason(m), "webhook")

    def test_ignored_username_case_insensitive(self):
        for n in ("insanities6783", "Insanities6783", "INSANITIES6783"):
            self.assertFalse(fwd(message(author=user(name=n))), n)

    def test_system_message_ignored(self):
        for mt in (discord.MessageType.pins_add, discord.MessageType.new_member,
                   discord.MessageType.thread_created, discord.MessageType.channel_name_change):
            self.assertFalse(fwd(message(mtype=mt)), mt)

    def test_reply_allowed(self):
        self.assertTrue(fwd(message(mtype=discord.MessageType.reply)))

    def test_empty_message_ignored(self):
        self.assertFalse(fwd(message(content="")))
        self.assertFalse(fwd(message(content="   \n\t ")))

    def test_attachment_only_forwarded(self):
        self.assertTrue(fwd(message(content="", attachments=["https://cdn.discordapp.com/a.png"])))

    def test_unwatched_channel_ignored(self):
        self.assertFalse(fwd(message(channel=text_channel(cid=111, name="general"))))
        self.assertEqual(reason(message(channel=text_channel(cid=111, name="general"))), "unwatched_channel")

    def test_thread_under_unwatched_parent_ignored(self):
        self.assertFalse(fwd(message(channel=thread(parent=111))))

    def test_non_thread_with_watched_channel_parent_id_ignored(self):
        # A normal channel whose category ID happens to equal a watched channel ID is not a thread.
        ch = SimpleNamespace(
            id=222, name="other", type=discord.ChannelType.text, parent_id=DICE_ID,
            category=None, category_id=DICE_ID,
        )
        self.assertFalse(fwd(message(channel=ch)))

    def test_dm_ignored(self):
        self.assertFalse(fwd(message(guild_id=None)))

    def test_other_guild_ignored(self):
        self.assertFalse(fwd(message(guild_id=5)))
        self.assertTrue(bot.should_forward(
            message(guild_id=5), WATCH, IGNORE, None, **FILTER_KW
        ))


class CategoryWatchTests(unittest.TestCase):
    def test_channel_in_watched_category_by_name(self):
        ch = text_channel(cid=TESTING_CHANNEL_ID, name="testing-of-ai-disregard", cat=category())
        self.assertTrue(fwd(message(channel=ch)))
        self.assertEqual(trigger(message(channel=ch)), "watched_category")

    def test_future_channel_under_category_watched(self):
        # A channel created later under Simple Adventures is watched from cache with no config change.
        ch = text_channel(cid=333, name="new-adventure-table", cat=category())
        self.assertTrue(fwd(message(channel=ch)))
        self.assertEqual(trigger(message(channel=ch)), "watched_category")

    def test_category_name_case_insensitive(self):
        for name in ("Simple Adventures", "simple adventures", "SIMPLE ADVENTURES"):
            ch = text_channel(cid=444, name="table", cat=category(name=name))
            self.assertTrue(fwd(message(channel=ch)), name)

    def test_category_id_match(self):
        ch = text_channel(
            cid=555, name="other-name-table",
            cat=category(cid=CATEGORY_ID, name="Renamed Category"),
        )
        self.assertFalse(fwd(message(channel=ch)))
        self.assertTrue(fwd(message(channel=ch), watch_category_ids={CATEGORY_ID}))
        self.assertEqual(
            trigger(message(channel=ch), watch_category_ids={CATEGORY_ID}),
            "watched_category",
        )

    def test_thread_under_watched_category_channel(self):
        parent = text_channel(cid=TESTING_CHANNEL_ID, name="testing-of-ai-disregard", cat=category())
        th = thread(parent=TESTING_CHANNEL_ID, parent_channel=parent)
        self.assertTrue(fwd(message(channel=th)))
        self.assertEqual(trigger(message(channel=th)), "watched_category")

    def test_thread_parent_resolved_via_guild_cache(self):
        parent = text_channel(cid=TESTING_CHANNEL_ID, name="testing-of-ai-disregard", cat=category())
        g = guild_with_channels(parent, category())
        th = thread(parent=TESTING_CHANNEL_ID, parent_channel=None, guild=g)
        self.assertTrue(fwd(message(channel=th, guild=g)))
        self.assertEqual(trigger(message(channel=th, guild=g)), "watched_category")

    def test_channel_category_resolved_via_guild_cache(self):
        cat = category()
        g = guild_with_channels(cat)
        ch = text_channel(cid=666, name="cached-table", cat=None, category_id=CATEGORY_ID, guild=g)
        self.assertTrue(fwd(message(channel=ch, guild=g)))

    def test_other_category_not_watched_without_mention(self):
        ch = text_channel(cid=777, name="off-topic", cat=category(cid=OTHER_CATEGORY_ID, name="Out of Character"))
        self.assertFalse(fwd(message(channel=ch)))

    def test_watched_channel_takes_precedence_over_category(self):
        ch = text_channel(cid=DICE_ID, name="dice", cat=category())
        self.assertEqual(trigger(message(channel=ch)), "watched_channel")


class MentionWatchTests(unittest.TestCase):
    def general(self):
        return text_channel(cid=111, name="general")

    def test_unwatched_channel_without_mention_ignored(self):
        self.assertFalse(fwd(message(channel=self.general())))

    def test_mention_dm_username_in_unwatched_channel(self):
        dm = user(name="insanities6783", uid=1, display="#1 AI Overlord Stan!")
        m = message(channel=self.general(), mentions=[dm], content="@insanities6783 help")
        self.assertTrue(fwd(m))
        self.assertEqual(trigger(m), "mention")

    def test_mention_dm_username_case_insensitive(self):
        dm = user(name="Insanities6783", uid=1)
        self.assertTrue(fwd(message(channel=self.general(), mentions=[dm])))

    def test_mention_dm_user_id(self):
        dm = user(name="someone-else", uid=4242)
        m = message(channel=self.general(), mentions=[dm])
        self.assertFalse(fwd(m))
        self.assertTrue(fwd(m, mention_user_ids={4242}))
        self.assertEqual(trigger(m, mention_user_ids={4242}), "mention")

    def test_mention_listener_bot(self):
        m = message(channel=self.general(), mentions=[BOT_USER], content="@pbp-watcher ping")
        self.assertTrue(fwd(m))
        self.assertEqual(trigger(m), "mention")

    def test_mention_listener_bot_disabled(self):
        m = message(channel=self.general(), mentions=[BOT_USER])
        self.assertFalse(fwd(m, mention_include_bot=False))

    def test_mention_in_unwatched_thread(self):
        parent = text_channel(cid=111, name="general")
        th = thread(parent=111, name="side chat", parent_channel=parent)
        dm = user(name="insanities6783", uid=1)
        m = message(channel=th, mentions=[dm])
        self.assertTrue(fwd(m))
        self.assertEqual(trigger(m), "mention")

    def test_bots_webhooks_ignored_usernames_ignored_even_with_mentions(self):
        dm = user(name="insanities6783", uid=1)
        general = self.general()
        bot_msg = message(channel=general, author=user(bot_flag=True), mentions=[dm, BOT_USER])
        self.assertFalse(fwd(bot_msg))
        self.assertEqual(reason(bot_msg), "bot")

        hook = message(channel=general, author=user(name="Tupperbox"), webhook_id=99, mentions=[dm])
        self.assertFalse(fwd(hook))
        self.assertEqual(reason(hook), "webhook")

        dm_post = message(channel=general, author=user(name="insanities6783"), mentions=[dm, BOT_USER])
        self.assertFalse(fwd(dm_post))
        self.assertEqual(reason(dm_post), "ignored_username")

    def test_empty_mention_ignored(self):
        dm = user(name="insanities6783", uid=1)
        self.assertFalse(fwd(message(channel=self.general(), content="", mentions=[dm])))
        self.assertEqual(reason(message(channel=self.general(), content="", mentions=[dm])), "empty")

    def test_unrelated_mention_ignored(self):
        other = user(name="alice", uid=7)
        self.assertFalse(fwd(message(channel=self.general(), mentions=[other])))


class PayloadTests(unittest.TestCase):
    def test_channel_payload_exact(self):
        m = message(author=user(name="alice", display="Alice", uid=7), attachments=["https://cdn/x.png"], mid=555)
        self.assertEqual(bot.build_payload(m, "watched_channel"), {
            "event": "player_message",
            "guild_id": "1130151460361998386",
            "channel_id": str(DICE_ID),
            "channel_name": "dice",
            "parent_channel_id": None,
            "is_thread": False,
            "author_id": "7",
            "author_username": "alice",
            "author_display_name": "Alice",
            "message_id": "555",
            "content": "I open the door.",
            "attachments": ["https://cdn/x.png"],
            "timestamp": "2026-12-23T22:32:00+00:00",
            "message_url": f"https://discord.com/channels/1130151460361998386/{DICE_ID}/555",
            "category_name": None,
            "trigger_reason": "watched_channel",
        })

    def test_thread_payload(self):
        p = bot.build_payload(message(channel=thread(), mid=556), "watched_channel")
        self.assertTrue(p["is_thread"])
        self.assertEqual(p["channel_id"], str(THREAD_ID))
        self.assertEqual(p["channel_name"], "Scene 1: Cold Coin and Warm Fire")
        self.assertEqual(p["parent_channel_id"], str(DICE_ID))
        self.assertEqual(p["trigger_reason"], "watched_channel")

    def test_category_name_and_trigger_reason(self):
        ch = text_channel(cid=TESTING_CHANNEL_ID, name="testing-of-ai-disregard", cat=category())
        p = bot.build_payload(message(channel=ch), "watched_category")
        self.assertEqual(p["category_name"], "Simple Adventures")
        self.assertEqual(p["trigger_reason"], "watched_category")

        parent = text_channel(cid=TESTING_CHANNEL_ID, name="testing-of-ai-disregard", cat=category())
        th = thread(parent=TESTING_CHANNEL_ID, parent_channel=parent)
        tp = bot.build_payload(message(channel=th), "watched_category")
        self.assertEqual(tp["category_name"], "Simple Adventures")
        self.assertTrue(tp["is_thread"])

        dm = user(name="insanities6783", uid=1)
        general = text_channel(cid=111, name="general", cat=category(cid=OTHER_CATEGORY_ID, name="Out of Character"))
        mp = bot.build_payload(message(channel=general, mentions=[dm]), "mention")
        self.assertEqual(mp["category_name"], "Out of Character")
        self.assertEqual(mp["trigger_reason"], "mention")

    def test_payload_keys(self):
        self.assertEqual(set(bot.build_payload(message(), "watched_channel")), {
            "event", "guild_id", "channel_id", "channel_name", "parent_channel_id", "is_thread",
            "author_id", "author_username", "author_display_name", "message_id", "content",
            "attachments", "timestamp", "message_url", "category_name", "trigger_reason",
        })


class ConfigTests(unittest.TestCase):
    def test_csv_parsing(self):
        self.assertEqual(bot.parse_id_set(" 1, 2 ,,3"), {1, 2, 3})
        self.assertEqual(bot.parse_username_set("Insanities6783, @Bob"), {"insanities6783", "bob"})
        self.assertEqual(bot.parse_name_set("Simple Adventures, Other"), {"simple adventures", "other"})
        self.assertTrue(bot.parse_bool("true", default=False))
        self.assertFalse(bot.parse_bool("false", default=True))
        self.assertTrue(bot.parse_bool("", default=True))

    def test_defaults(self):
        env = {
            "DISCORD_BOT_TOKEN": "",
            "WEBHOOK_SECRET": "",
            "WATCH_CHANNEL_IDS": "",
            "WATCH_CATEGORY_NAMES": "",
            "WATCH_CATEGORY_IDS": "",
            "MENTION_USERNAMES": "",
            "MENTION_USER_IDS": "",
            "MENTION_INCLUDE_BOT": "",
            "IGNORE_USERNAMES": "",
            "GUILD_ID": "",
        }
        with patch.dict(os.environ, env, clear=False):
            cfg = bot.Config()
        self.assertEqual(cfg.watch_channel_ids, {DICE_ID})
        self.assertEqual(cfg.watch_category_names, {"simple adventures"})
        self.assertEqual(cfg.watch_category_ids, set())
        self.assertEqual(cfg.mention_usernames, {"insanities6783"})
        self.assertEqual(cfg.mention_user_ids, set())
        self.assertTrue(cfg.mention_include_bot)
        self.assertTrue(cfg.has_watch_rule())

    def test_has_watch_rule_requires_at_least_one_rule(self):
        cfg = bot.Config()
        cfg.watch_channel_ids = set()
        cfg.watch_category_names = set()
        cfg.watch_category_ids = set()
        cfg.mention_usernames = set()
        cfg.mention_user_ids = set()
        cfg.mention_include_bot = False
        self.assertFalse(cfg.has_watch_rule())
        cfg.mention_include_bot = True
        self.assertTrue(cfg.has_watch_rule())
        cfg.mention_include_bot = False
        cfg.watch_category_names = {"simple adventures"}
        self.assertTrue(cfg.has_watch_rule())


class WebhookTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.received = []
        self.statuses = []

        async def handler(request):
            self.received.append({
                "headers": dict(request.headers),
                "json": await request.json(),
            })
            status = self.statuses.pop(0) if self.statuses else 200
            return web.Response(status=status)

        app = web.Application()
        app.router.add_post("/hook", handler)
        self.runner = web.AppRunner(app)
        await self.runner.setup()
        site = web.TCPSite(self.runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        self.url = f"http://127.0.0.1:{port}/hook"
        import aiohttp
        self.session = aiohttp.ClientSession()

    async def asyncTearDown(self):
        await self.session.close()
        await self.runner.cleanup()

    async def test_success_headers(self):
        payload = bot.build_payload(message(), "watched_channel")
        ok = await bot.post_webhook(self.session, self.url, "s3cret", payload, backoff=(0, 0))
        self.assertTrue(ok)
        self.assertEqual(len(self.received), 1)
        h = self.received[0]["headers"]
        self.assertEqual(h["Authorization"], "Bearer s3cret")
        self.assertTrue(h["Content-Type"].startswith("application/json"))
        self.assertEqual(self.received[0]["json"], payload)

    async def test_retries_5xx_then_succeeds(self):
        self.statuses = [500, 503]
        ok = await bot.post_webhook(self.session, self.url, "x", bot.build_payload(message(), "watched_channel"), backoff=(0, 0))
        self.assertTrue(ok)
        self.assertEqual(len(self.received), 3)

    async def test_gives_up_after_3(self):
        self.statuses = [500, 500, 500, 200]
        ok = await bot.post_webhook(self.session, self.url, "x", bot.build_payload(message(), "watched_channel"), backoff=(0, 0))
        self.assertFalse(ok)
        self.assertEqual(len(self.received), 3)

    async def test_no_retry_on_4xx(self):
        self.statuses = [401]
        ok = await bot.post_webhook(self.session, self.url, "x", bot.build_payload(message(), "watched_channel"), backoff=(0, 0))
        self.assertFalse(ok)
        self.assertEqual(len(self.received), 1)

    async def test_network_error_retries(self):
        ok = await bot.post_webhook(self.session, "http://127.0.0.1:9/none", "x", bot.build_payload(message(), "watched_channel"), backoff=(0, 0))
        self.assertFalse(ok)


if __name__ == "__main__":
    unittest.main(verbosity=2)
