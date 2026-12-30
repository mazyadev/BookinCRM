import asyncio
import logging
import os
from secrets import token_hex

from aiogram import Bot, Dispatcher, F, Router
from aiogram.enums import ChatType
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import CommandStart, ExceptionTypeFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import SimpleEventIsolation
from aiogram.types import CallbackQuery, ErrorEvent, KeyboardButton, Message, ReplyKeyboardMarkup
from aiogram.utils.keyboard import InlineKeyboardBuilder
from dotenv import load_dotenv
from sqlalchemy.exc import SQLAlchemyError

from database import Bookings, database_url
from validation import InputError, ZONE, parse_date, parse_name, parse_phone, parse_slot

SERVICES = {
    "man_haircut": "Мужская стрижка",
    "woman_haircut": "Женская стрижка",
    "color_haircut": "Окрашивание",
}
DATE_PROMPT = "Введите дату в формате ДД.ММ.ГГГГ."
TIME_PROMPT = "Введите время по Москве с начала часа, например 14:00."
dp = Dispatcher(events_isolation=SimpleEventIsolation())
router = Router()
router.message.filter(F.chat.type == ChatType.PRIVATE)
router.callback_query.filter(F.message.chat.type == ChatType.PRIVATE)
dp.include_router(router)


class Form(StatesGroup):
    service = State()
    name = State()
    phone = State()
    day = State()
    time = State()
    confirm = State()


@router.message(CommandStart())
async def start(message: Message, state: FSMContext):
    await state.clear()
    keyboard = [[KeyboardButton(text=text)] for text in
                ("Записаться", "Мои записи", "Связаться с администратором")]
    await message.answer("Выберите действие", reply_markup=ReplyKeyboardMarkup(
        keyboard=keyboard, resize_keyboard=True, input_field_placeholder="Сделайте выбор..."
    ))


def signup_inline_keyboard():
    builder = InlineKeyboardBuilder()
    for key, title in SERVICES.items():
        builder.button(text=title, callback_data=key)
    return builder.adjust(1).as_markup()


@router.message(F.text == "Записаться")
async def cmd_signup(message: Message, state: FSMContext):
    await state.clear()
    await state.set_state(Form.service)
    await message.answer("Выберите услугу", reply_markup=signup_inline_keyboard())


@router.message(F.text == "Связаться с администратором")
async def cmd_admin(message: Message):
    await message.answer(os.environ["ADMIN_CONTACT"])


@router.callback_query(Form.service, F.data.in_(SERVICES))
async def choose_service(callback: CallbackQuery, state: FSMContext):
    await callback.answer()
    service = SERVICES[callback.data]
    await state.update_data(service=service)
    await state.set_state(Form.name)
    await callback.message.edit_text(f"Вы выбрали услугу «{service}». Введите имя.")


def summary(service, name, phone, starts_at):
    return f"{service}\n{starts_at.astimezone(ZONE):%d.%m.%Y в %H:%M} МСК\n{name}, {phone}"


@router.message(Form.name, F.text)
async def enter_name(message: Message, state: FSMContext):
    await state.update_data(name=parse_name(message.text))
    await state.set_state(Form.phone)
    await message.answer("Введите телефон с кодом страны, например +7 900 123-45-67.")


@router.message(Form.phone, F.text)
async def enter_phone(message: Message, state: FSMContext):
    await state.update_data(phone=parse_phone(message.text))
    await state.set_state(Form.day)
    await message.answer(DATE_PROMPT)


@router.message(Form.day, F.text)
async def enter_date(message: Message, state: FSMContext):
    await state.update_data(day=parse_date(message.text.strip()))
    await state.set_state(Form.time)
    await message.answer(TIME_PROMPT)


@router.message(Form.time, F.text)
async def enter_time(message: Message, state: FSMContext):
    data = await state.get_data()
    slot = parse_slot(data["day"], message.text.strip())
    key = token_hex(8)
    await state.update_data(starts_at=slot, key=key)
    await state.set_state(Form.confirm)
    builder = InlineKeyboardBuilder()
    builder.button(text="Подтвердить", callback_data=f"save:{key}")
    builder.button(text="Отказаться", callback_data=f"discard:{key}")
    details = summary(data["service"], data["name"], data["phone"], slot)
    await message.answer(f"Проверьте запись\n{details}", reply_markup=builder.as_markup())


@router.callback_query(Form.confirm, F.data.regexp(r"^(save|discard):"))
async def confirm(callback: CallbackQuery, state: FSMContext, bookings: Bookings):
    data = await state.get_data()
    action, key = callback.data.split(":", 1)
    if key != data["key"]:
        await callback.answer("Эта кнопка устарела.")
        return
    await callback.answer()
    if action == "discard":
        await state.clear()
        await callback.message.edit_text("Запись не создана.")
        return

    try:
        booking = await asyncio.to_thread(
            bookings.create, callback.from_user.id, data["service"], data["name"],
            data["phone"], data["starts_at"]
        )
    except ValueError:
        booking = None
    if booking is None:
        await state.set_state(Form.day)
        await callback.message.edit_text("Время занято или уже прошло. " + DATE_PROMPT)
        return
    await state.clear()
    await notify_admin(callback.bot, booking, "подтверждена")
    await callback.message.edit_text(f"Запись №{booking.id} подтверждена.\n" + describe(booking))


def describe(booking):
    return summary(booking.service, booking.name, booking.phone, booking.starts_at)


async def notify_admin(bot: Bot, booking, action: str):
    try:
        await bot.send_message(
            int(os.environ["ADMIN_CHAT_ID"]),
            f"Запись №{booking.id} {action}.\n" + describe(booking),
        )
    except TelegramAPIError as exc:
        logging.warning("Не доставлено уведомление о записи %s (%s)",
                        booking.id, type(exc).__name__)


@router.message(F.text == "Мои записи")
async def cmd_my_bookings(message: Message, state: FSMContext, bookings: Bookings):
    await state.clear()
    rows = await asyncio.to_thread(bookings.upcoming, message.from_user.id)
    if not rows:
        await message.answer("У вас нет предстоящих записей.")
    for row in rows:
        builder = InlineKeyboardBuilder()
        builder.button(text="Отменить запись", callback_data=f"cancel:{row.id}")
        await message.answer(f"Запись №{row.id}\n" + describe(row),
                             reply_markup=builder.as_markup())


@router.callback_query(F.data.regexp(r"^cancel:[0-9]{1,10}$"))
async def cancel(callback: CallbackQuery, bookings: Bookings):
    await callback.answer()
    booking_id = int(callback.data.split(":")[1])
    booking = await asyncio.to_thread(bookings.cancel, callback.from_user.id, booking_id)
    if booking is None:
        await callback.message.edit_text("Запись уже отменена или недоступна.")
        return
    await notify_admin(callback.bot, booking, "отменена")
    await callback.message.edit_text(f"Запись №{booking.id} отменена.")


@router.message()
async def fallback(message: Message):
    await message.answer("Введите текст или используйте кнопки. Начать заново — /start.")


@router.callback_query()
async def expired(callback: CallbackQuery):
    await callback.answer("Кнопка устарела. Начните заново через /start.")


@router.error(ExceptionTypeFilter(InputError))
async def invalid_input(event: ErrorEvent):
    await event.update.message.answer(str(event.exception))


@router.error(ExceptionTypeFilter(SQLAlchemyError, TelegramAPIError))
async def unavailable(event: ErrorEvent):
    logging.error("Ошибка обработки запроса (%s)", type(event.exception).__name__)
    query = event.update.callback_query
    message = query.message if query else event.update.message
    try:
        await message.answer("Сбой сервиса. Проверьте «Мои записи» перед повторной попыткой.")
    except TelegramAPIError:
        logging.warning("Не удалось отправить сообщение об ошибке.")


async def main():
    load_dotenv()
    for key in ("TOKEN", "ADMIN_CHAT_ID", "ADMIN_CONTACT", "DB_HOST", "DB_PORT",
                "DB_NAME", "DB_USER", "DB_PASSWORD"):
        if not os.getenv(key, "").strip():
            raise SystemExit(f"Заполните {key} в .env")
    if not os.environ["ADMIN_CHAT_ID"].isdecimal() or not int(os.environ["ADMIN_CHAT_ID"]):
        raise SystemExit("ADMIN_CHAT_ID должен быть ID личного чата администратора.")
    if not os.environ["DB_PORT"].isdecimal() or not 1 <= int(os.environ["DB_PORT"]) <= 65535:
        raise SystemExit("Некорректный DB_PORT.")
    bookings = Bookings(database_url())
    try:
        await asyncio.to_thread(bookings.initialize)
        await dp.start_polling(Bot(os.environ["TOKEN"]), bookings=bookings)
    except SQLAlchemyError as exc:
        raise SystemExit(f"Проверьте доступ к PostgreSQL и права на таблицы ({type(exc).__name__}).") from None
    finally:
        bookings.engine.dispose()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    asyncio.run(main())
