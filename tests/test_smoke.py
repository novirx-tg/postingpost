"""Smoke tests for the core bot logic (no network access required).

Run with:
    python -m unittest discover -s tests -v
"""

import json
import os
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from aiogram import Bot
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.base import BaseSession
from aiogram.enums import ParseMode
from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import Chat, Message

from database import Database
from handlers.common import telegram_text_length
from handlers.post_creator import parse_buttons, parse_reactions, show_preview
from migrations import migrate
from services.post_service import send_post
from services.table_service import convert_markdown_tables_in_text, parse_markdown_table, render_table


class FakeSession(BaseSession):
    """Captures Bot API calls and returns fake Telegram messages."""

    def __init__(self):
        super().__init__()
        self.api = None
        self.requests = []
        self._next_id = 100

    async def close(self):
        pass

    async def make_request(self, bot, method, timeout=None):
        self.requests.append(method)
        chat_id = getattr(method, "chat_id", 1)
        if type(method).__name__ == "SendMediaGroup":
            return [
                Message(message_id=self._new_id(), date=datetime.now(), chat=Chat(id=chat_id, type="private"))
                for _ in method.media
            ]
        return Message(message_id=self._new_id(), date=datetime.now(), chat=Chat(id=chat_id, type="private"))

    async def stream_content(self, *args, **kwargs):
        yield b""

    def _new_id(self):
        self._next_id += 1
        return self._next_id


class FakeMessage(SimpleNamespace):
    async def answer(self, text, **kwargs):
        self.answers.append(text)


async def _make_bot():
    session = FakeSession()
    bot = Bot(
        "123456:TEST_TOKEN",
        session=session,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )
    return bot, session


class ParserTests(unittest.TestCase):
    def test_parse_buttons(self):
        self.assertEqual(
            parse_buttons("Кнопка - https://example.com"),
            [[{"text": "Кнопка", "url": "https://example.com"}]],
        )
        self.assertEqual(
            parse_buttons("Купить - https://shop.com - green"),
            [[{"text": "Купить", "url": "https://shop.com", "style": "success"}]],
        )
        self.assertEqual(
            parse_buttons("copy:Промокод:SALE2026"),
            [[{"text": "Промокод", "copy_text": "SALE2026"}]],
        )
        self.assertEqual(
            parse_buttons("Промокод - copy:SALE2026"),
            [[{"text": "Промокод", "copy_text": "SALE2026"}]],
        )
        row = parse_buttons("One - https://a.com | Two - https://b.com - red")[0]
        self.assertEqual(len(row), 2)
        self.assertEqual(row[1]["style"], "danger")

        for bad in ("просто текст", "copy:only", "http://x.com", "A" * 70 + " - https://x.com"):
            with self.assertRaises(ValueError):
                parse_buttons(bad)

    def test_parse_reactions(self):
        self.assertEqual(parse_reactions("👍 👎 🔥"), ["👍", "👎", "🔥"])
        self.assertEqual(len(parse_reactions(" ".join(["👍"] * 20))), 8)
        # ZWJ emoji are longer than 6 code points and must survive.
        self.assertEqual(parse_reactions("👨‍👩‍👧‍👦"), ["👨‍👩‍👧‍👦"])
        with self.assertRaises(ValueError):
            parse_reactions("   ")

    def test_tables(self):
        rows = [["Товар", "Цена"], ["Яблоки", "100"], ["Груши", "150"]]
        self.assertIn("┌", render_table(rows, "box"))
        self.assertEqual(
            parse_markdown_table("| a | b |\n|---|---|\n| 1 | 2 |"),
            [["a", "b"], ["1", "2"]],
        )
        converted = convert_markdown_tables_in_text(
            "Текст\n\n| a | b |\n|---|---|\n| <x> | 2 |\n\nКонец",
            style="box",
            format_html=True,
        )
        self.assertIn("<pre><code>", converted)
        self.assertIn("&lt;x&gt;", converted)


class DatabaseTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp.name, "test.db")
        await migrate(self.db_path)
        self.db = Database(self.db_path)
        await self.db.connect()

    async def asyncTearDown(self):
        await self.db.close()
        self.tmp.cleanup()

    async def test_foreign_keys_and_sent_kinds(self):
        # No prior /start: add_channel must create the user row itself.
        await self.db.add_channel(-100, "Chan", "chan", 42)
        self.assertEqual((await self.db.get_channels_by_user(42))[0]["title"], "Chan")

        post_id = await self.db.create_post(
            user_id=42, channel_id=-100, content_type="text", text="Hi"
        )
        await self.db.update_post(post_id, status="posted")
        await self.db.add_sent_post(-100, 5, post_id, message_kind="keyboard")
        sent = await self.db.get_sent_messages_by_post_id(post_id)
        self.assertEqual(sent[0]["message_kind"], "keyboard")

    async def test_votes_toggle(self):
        await self.db.add_user(1, "u", "U")
        await self.db.add_channel(-100, "C", "c", 1)
        post_id = await self.db.create_post(
            user_id=1,
            channel_id=-100,
            content_type="text",
            text="Hi",
            reactions_json=json.dumps(["👍", "🔥"]),
        )
        self.assertEqual(await self.db.add_vote(post_id, 1, "👍"), {"👍": 1, "🔥": 0})
        self.assertEqual(await self.db.add_vote(post_id, 1, "👍"), {"👍": 0, "🔥": 0})
        self.assertEqual(await self.db.add_vote(post_id, 1, "🔥"), {"👍": 0, "🔥": 1})

    async def test_legacy_schema_migration(self):
        # A legacy DB with schema_migrations=1 must be upgraded to the current version.
        tmp = tempfile.TemporaryDirectory()
        path = os.path.join(tmp.name, "legacy.db")
        conn = sqlite3.connect(path)
        conn.executescript(
            """
            CREATE TABLE schema_migrations (version INTEGER);
            INSERT INTO schema_migrations VALUES (1);
            CREATE TABLE users (user_id INTEGER PRIMARY KEY, username TEXT, first_name TEXT);
            CREATE TABLE channels (channel_id INTEGER PRIMARY KEY, title TEXT, username TEXT);
            CREATE TABLE user_channels (user_id INTEGER, channel_id INTEGER, PRIMARY KEY (user_id, channel_id));
            CREATE TABLE posts (post_id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER, channel_id INTEGER,
                content_type TEXT, text TEXT, media_file_id TEXT, buttons_json TEXT, reactions_json TEXT,
                message_effect_id TEXT, parse_mode TEXT, status TEXT, scheduled_at TIMESTAMP, created_at TIMESTAMP);
            CREATE TABLE sent_posts (channel_id INTEGER, message_id INTEGER, post_id INTEGER, PRIMARY KEY (channel_id, message_id));
            CREATE TABLE votes (post_id INTEGER, user_id INTEGER, reaction TEXT, PRIMARY KEY (post_id, user_id));
            """
        )
        conn.close()
        await migrate(path)
        await migrate(path)  # must be idempotent

        conn = sqlite3.connect(path)
        version = conn.execute("SELECT v FROM schema_version").fetchone()[0]
        columns = [row[1] for row in conn.execute("PRAGMA table_info(sent_posts)")]
        conn.close()
        tmp.cleanup()

        self.assertEqual(version, 5)
        self.assertIn("message_kind", columns)


class PreviewTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.bot, self.session = await _make_bot()
        self.state = FSMContext(storage=MemoryStorage(), key=("1", "1", "1"))
        self.message = FakeMessage(bot=self.bot, chat=SimpleNamespace(id=1), answers=[])

    async def asyncTearDown(self):
        await self.bot.session.close()

    def _requests(self, name):
        return [request for request in self.session.requests if type(request).__name__ == name]

    async def test_preview_escapes_title_and_truncates_text(self):
        long_text = "x" * 5000
        await self.state.update_data(
            channel_id=-100,
            channel_title="A <b> B",
            content_type="text",
            text=long_text,
            html_text=long_text,
            raw_text=long_text,
        )
        await show_preview(self.message, self.state)

        sent = self._requests("SendMessage")[-1]
        self.assertIn("&lt;b&gt;", sent.text)
        self.assertLessEqual(telegram_text_length(sent.text), 4096)
        self.assertIn("сокращён", sent.text)

    async def test_preview_album_limits_and_cleanup(self):
        await self.state.update_data(
            channel_id=-100,
            channel_title="Chan",
            content_type="media_group",
            text="Hello",
            html_text="Hello",
            raw_text="Hello",
            album_media=[{"media_type": "photo", "file_id": f"P{i}"} for i in range(12)],
        )
        await show_preview(self.message, self.state)

        groups = self._requests("SendMediaGroup")
        self.assertEqual(len(groups[-1].media), 10)
        data = await self.state.get_data()
        old_ids = data["preview_album_message_ids"]
        self.assertEqual(len(old_ids), 10)

        self.session.requests.clear()
        await show_preview(self.message, self.state)
        deleted = {request.message_id for request in self._requests("DeleteMessage")}
        self.assertTrue(set(old_ids).issubset(deleted))


class SendTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp.name, "test.db")
        await migrate(self.db_path)
        self.db = Database(self.db_path)
        await self.db.connect()
        self.bot, self.session = await _make_bot()
        await self.db.add_user(1, "u", "U")
        await self.db.add_channel(-1001, "C", "c", 1)

    async def asyncTearDown(self):
        await self.db.close()
        await self.bot.session.close()
        self.tmp.cleanup()

    async def test_album_attaches_buttons_to_first_item(self):
        buttons = json.dumps([[{"text": "Site", "url": "https://example.com"}]])
        post_id = await self.db.create_post(
            user_id=1,
            channel_id=-1001,
            content_type="media_group",
            text="Cap",
            buttons_json=buttons,
        )
        await self.db.add_post_media(post_id, "photo", "P1", 0)
        await self.db.add_post_media(post_id, "photo", "P2", 1)

        ok, error = await send_post(self.bot, self.db, post_id, -1001)
        self.assertTrue(ok, error)
        self.assertEqual(
            [type(request).__name__ for request in self.session.requests],
            ["SendMediaGroup", "EditMessageReplyMarkup"],
        )
        sent = await self.db.get_sent_messages_by_post_id(post_id)
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0]["message_kind"], "content")

    async def test_single_item_album_becomes_single_photo(self):
        post_id = await self.db.create_post(
            user_id=1, channel_id=-1001, content_type="media_group", text="Cap"
        )
        await self.db.add_post_media(post_id, "photo", "P1", 0)

        ok, error = await send_post(self.bot, self.db, post_id, -1001)
        self.assertTrue(ok, error)
        self.assertEqual([type(request).__name__ for request in self.session.requests], ["SendPhoto"])

    async def test_empty_text_and_unpaid_media_validation(self):
        empty_post = await self.db.create_post(
            user_id=1, channel_id=-1001, content_type="text", text=""
        )
        ok, error = await send_post(self.bot, self.db, empty_post, -1001)
        self.assertFalse(ok)
        self.assertIn("текст", error.lower())

        paid_post = await self.db.create_post(
            user_id=1, channel_id=-1001, content_type="text", text="x", star_count=5
        )
        ok, error = await send_post(self.bot, self.db, paid_post, -1001)
        self.assertFalse(ok)
        self.assertIn("платн", error.lower())


if __name__ == "__main__":
    unittest.main()
