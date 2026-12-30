import os
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from threading import Barrier
from unittest.mock import AsyncMock, Mock, patch
from uuid import uuid4

from aiogram import Bot
from aiogram.exceptions import TelegramNetworkError
from aiogram.types import Update
from sqlalchemy import text
from sqlalchemy.exc import OperationalError

from bot import dp
from database import Bookings
from models import Booking
from validation import ZONE, InputError, parse_date, parse_name, parse_phone, parse_slot


def tomorrow():
    return (datetime.now(ZONE) + timedelta(days=1)).replace(
        hour=14, minute=0, second=0, microsecond=0
    )


class ValidationTests(unittest.TestCase):
    def test_contacts(self):
        self.assertEqual(parse_name(" Анна-Мария "), "Анна-Мария")
        self.assertEqual(parse_phone("+7 (900) 123-45-67"), "+79001234567")

    def test_invalid_fields(self):
        for parser, value in [(parse_name, "123"), (parse_phone, "123"),
                              (parse_date, "31.02.2099"), (parse_date, "01.01.2000")]:
            with self.subTest(value=value), self.assertRaises(InputError):
                parser(value)

    def test_slots(self):
        day = tomorrow().date()
        self.assertEqual(parse_slot(day, "14:00"), tomorrow())
        for value in ("14:30", "24:00", "abc"):
            with self.assertRaises(InputError):
                parse_slot(day, value)


class DialogTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.bot = Bot("100:fake")
        self.bot.session = AsyncMock()
        self.repo = Mock()
        self.user = {"id": 123, "is_bot": False, "first_name": "Test"}
        self.message = {"message_id": 1, "date": 1700000000, "from": self.user,
                        "chat": {"id": 123, "type": "private"}}
        self.row = Booking(id=42, service="Мужская стрижка", name="Иван",
                           phone="+79001234567", starts_at=tomorrow())
        self.repo.create.return_value = self.row
        self.repo.cancel.return_value = self.row
        self.repo.upcoming.return_value = [self.row]
        env = patch.dict(os.environ, ADMIN_CHAT_ID="999")
        env.start()
        self.addCleanup(env.stop)
        await self.send("/start")

    async def send(self, value, button=False):
        if button:
            payload = {"callback_query": {"id": "1", "from": self.user, "data": value,
                                          "message": self.message, "chat_instance": "1"}}
        else:
            payload = {"message": dict(self.message, text=value)}
        await dp.feed_update(self.bot, Update(update_id=1, **payload), bookings=self.repo)
        return self.bot.session.call_args.args[1]

    async def form(self):
        await self.send("Записаться")
        await self.send("man_haircut", True)
        await self.send("Иван")
        error = await self.send("123")
        self.assertIn("телефон", error.text)
        await self.send("+79001234567")
        await self.send(tomorrow().strftime("%d.%m.%Y"))
        preview = await self.send("14:00")
        self.repo.create.assert_not_called()
        return preview.reply_markup.inline_keyboard[0][0].callback_data

    async def test_confirmation_and_cancellation(self):
        key = await self.form()
        await self.send("save:old", True)
        self.repo.create.assert_not_called()
        result = await self.send(key, True)
        self.assertIn("подтверждена", result.text)
        await self.send(key, True)
        self.repo.create.assert_called_once_with(123, self.row.service, "Иван",
                                                 self.row.phone, self.row.starts_at)
        listing = await self.send("Мои записи")
        self.repo.upcoming.assert_called_once_with(123)
        await self.send(listing.reply_markup.inline_keyboard[0][0].callback_data, True)
        self.repo.cancel.assert_called_once_with(123, 42)
        alerts = [call.args[1].text for call in self.bot.session.call_args_list
                  if getattr(call.args[1], "chat_id", None) == 999]
        self.assertEqual(len(alerts), 2)
        self.assertIn("отменена", alerts[-1])

    async def test_discard(self):
        key = await self.form()
        await self.send(key.replace("save:", "discard:"), True)
        self.repo.create.assert_not_called()

    async def test_conflict(self):
        self.repo.create.return_value = None
        self.assertIn("занято", (await self.send(await self.form(), True)).text)

    async def test_database_failure(self):
        self.repo.upcoming.side_effect = OperationalError(None, None, Exception())
        with self.assertLogs(level="ERROR"):
            self.assertIn("Сбой", (await self.send("Мои записи")).text)

    async def test_notification_failure(self):
        key = await self.form()
        self.bot.session.side_effect = [True, TelegramNetworkError(method=Mock(), message="offline"), True]
        with self.assertLogs(level='WARNING'):
            result = await self.send(key, True)
        self.assertIn("подтверждена", result.text)


@unittest.skipUnless(os.getenv("TEST_DATABASE_URL"), "Set TEST_DATABASE_URL for PostgreSQL")
class PostgresTests(unittest.TestCase):
    def test_concurrent_booking_and_ownership(self):
        repo = Bookings(os.environ["TEST_DATABASE_URL"])
        schema = "test_" + uuid4().hex
        self.addCleanup(repo.engine.dispose)
        with repo.engine.begin() as conn:
            conn.execute(text(f"CREATE SCHEMA {schema}"))
        try:
            repo.engine.update_execution_options(schema_translate_map={None: schema})
            repo.initialize()
            barrier = Barrier(2)
            slot = tomorrow()

            def reserve(uid):
                barrier.wait(timeout=10)
                return repo.create(uid, "Стрижка", "Иван", "+79001234567", slot)

            with ThreadPoolExecutor(2) as pool:
                rows = list(pool.map(reserve, [1, 2]))
            self.assertEqual(rows.count(None), 1)
            row = rows[0] or rows[1]
            other = 3 - row.user_id
            self.assertEqual(repo.upcoming(other), [])
            self.assertIsNone(repo.cancel(other, row.id))
            self.assertEqual(repo.upcoming(row.user_id)[0].id, row.id)
            self.assertIsNotNone(repo.cancel(row.user_id, row.id))
            self.assertIsNone(repo.cancel(row.user_id, row.id))
            self.assertEqual(repo.upcoming(row.user_id), [])
            self.assertIsNotNone(repo.create(other, "Окрашивание", "Анна", "+79001234567", slot))
        finally:
            with repo.engine.begin() as conn:
                conn.execute(text(f"DROP SCHEMA {schema} CASCADE"))
