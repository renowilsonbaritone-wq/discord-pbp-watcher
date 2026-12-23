"""Unit tests for bot.py (stdlib unittest)."""

import asyncio
import unittest
from datetime import datetime, timezone
from types import SimpleNamespace

import discord
from aiohttp import web

import bot


WATCH = {1585395240007630928}
IGNORE = {"insanities6783"}
GUILD = 1130151460361998386
THREAD_ID = 1585400000000000001


def user(name="playerone", bot_flag=False, display=None, uid=42):
    return SimpleNamespace(id=uid, name=name, display_name=display or name.title(), bot=bot_flag)


def text_channel(cid=1585395240007630928, name="testing-of-ai-disregard"):
    return SimpleNamespace(id=cid, name=name, type=discord.ChannelType.text, parent_id=None)


def thread(tid=THREAD_ID, parent=1585395240007630928, name="Scene 1: Cold Coin and Warm Fire"):
    return SimpleNamespace(id=tid, name=name, type=discord.ChannelType.public_thread,
                           parent_id=parent, owner_id=1)


def message(channel=None, author=None, content="I open the door.", guild_id=GUILD,
            webhook_id=None, mtype=discord.MessageType.default, attachments=(), mid=999):
    channel = channel if channel is not None else text_channel()
    guild = SimpleNamespace(id=guild_id) if guild_id is not None else None
    return SimpleNamespace(
        id=mid,
        channel=channel,
        author=author or user(),
        content=content,
        guild=guild,
        webhook_id=webhook_id,
        type=mtype,
        attachments=[SimpleNamespace(url=u) for u in attachments],
        created_at=datetime(2026, 12, 23, 22, 32, 0, tzinfo=timezone.utc),
        jump_url=f"https://discord.com/channels/{guild_id}/{channel.id}/{mid}",
    )


def fwd(msg):
    return bot.should_forward(msg, WATCH, IGNORE, GUILD)


class FilterTests(unittest.TestCase):
    def test_watched_channel_forwarded(self):
        self.assertTrue(fwd(message()))

    def test_watched_thread_forwarded(self):
        self.assertTrue(fwd(message(channel=thread())))

    def test_bot_ignored(self):
        self.assertFalse(fwd(message(author=user(bot_flag=True))))
        self.assertEqual(bot.ignore_reason(message(author=user(bot_flag=True)), WATCH, IGNORE, GUILD), "bot")

    def test_webhook_ignored(self):
        m = message(author=user(name="Tupperbox"), webhook_id=123)
        self.assertFalse(fwd(m))
        self.assertEqual(bot.ignore_reason(m, WATCH, IGNORE, GUILD), "webhook")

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

    def test_thread_under_unwatched_parent_ignored(self):
        self.assertFalse(fwd(message(channel=thread(parent=111))))

    def test_non_thread_with_watched_category_parent_ignored(self):
        # A normal channel inside a category whose ID happens to be watched is not a thread.
        ch = SimpleNamespace(id=222, name="other", type=discord.ChannelType.text, parent_id=1585395240007630928)
        self.assertFalse(fwd(message(channel=ch)))

    def test_dm_ignored(self):
        self.assertFalse(fwd(message(guild_id=None)))

    def test_other_guild_ignored(self):
        self.assertFalse(fwd(message(guild_id=5)))
        self.assertTrue(bot.should_forward(message(guild_id=5), WATCH, IGNORE, None))


class PayloadTests(unittest.TestCase):
    def test_channel_payload_exact(self):
        m = message(author=user(name="alice", display="Alice", uid=7), attachments=["https://cdn/x.png"], mid=555)
        self.assertEqual(bot.build_payload(m), {
            "event": "player_message",
            "guild_id": "1130151460361998386",
            "channel_id": "1585395240007630928",
            "channel_name": "testing-of-ai-disregard",
            "parent_channel_id": None,
            "is_thread": False,
            "author_id": "7",
            "author_username": "alice",
            "author_display_name": "Alice",
            "message_id": "555",
            "content": "I open the door.",
            "attachments": ["https://cdn/x.png"],
            "timestamp": "2026-12-23T22:32:00+00:00",
            "message_url": "https://discord.com/channels/1130151460361998386/1585395240007630928/555",
        })

    def test_thread_payload(self):
        p = bot.build_payload(message(channel=thread(), mid=556))
        self.assertTrue(p["is_thread"])
        self.assertEqual(p["channel_id"], str(THREAD_ID))
        self.assertEqual(p["channel_name"], "Scene 1: Cold Coin and Warm Fire")
        self.assertEqual(p["parent_channel_id"], "1585395240007630928")

    def test_payload_keys(self):
        self.assertEqual(set(bot.build_payload(message())), {
            "event", "guild_id", "channel_id", "channel_name", "parent_channel_id", "is_thread",
            "author_id", "author_username", "author_display_name", "message_id", "content",
            "attachments", "timestamp", "message_url",
        })


class ConfigTests(unittest.TestCase):
    def test_csv_parsing(self):
        self.assertEqual(bot.parse_id_set(" 1, 2 ,,3"), {1, 2, 3})
        self.assertEqual(bot.parse_username_set("Insanities6783, @Bob"), {"insanities6783", "bob"})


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
        payload = bot.build_payload(message())
        ok = await bot.post_webhook(self.session, self.url, "s3cret", payload, backoff=(0, 0))
        self.assertTrue(ok)
        self.assertEqual(len(self.received), 1)
        h = self.received[0]["headers"]
        self.assertEqual(h["Authorization"], "Bearer s3cret")
        self.assertTrue(h["Content-Type"].startswith("application/json"))
        self.assertEqual(self.received[0]["json"], payload)

    async def test_retries_5xx_then_succeeds(self):
        self.statuses = [500, 503]
        ok = await bot.post_webhook(self.session, self.url, "x", bot.build_payload(message()), backoff=(0, 0))
        self.assertTrue(ok)
        self.assertEqual(len(self.received), 3)

    async def test_gives_up_after_3(self):
        self.statuses = [500, 500, 500, 200]
        ok = await bot.post_webhook(self.session, self.url, "x", bot.build_payload(message()), backoff=(0, 0))
        self.assertFalse(ok)
        self.assertEqual(len(self.received), 3)

    async def test_no_retry_on_4xx(self):
        self.statuses = [401]
        ok = await bot.post_webhook(self.session, self.url, "x", bot.build_payload(message()), backoff=(0, 0))
        self.assertFalse(ok)
        self.assertEqual(len(self.received), 1)

    async def test_network_error_retries(self):
        ok = await bot.post_webhook(self.session, "http://127.0.0.1:9/none", "x", bot.build_payload(message()), backoff=(0, 0))
        self.assertFalse(ok)


if __name__ == "__main__":
    unittest.main(verbosity=2)
