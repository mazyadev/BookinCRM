import re
from datetime import date, datetime
from zoneinfo import ZoneInfo

ZONE = ZoneInfo("Europe/Moscow")


class InputError(ValueError):
    pass


def parse_name(value: str) -> str:
    name = " ".join(value.split())
    if not 2 <= len(name) <= 80 or not all(
        part.isalpha() for part in re.split("[- '’]", name)
    ):
        raise InputError("Введите имя от 2 до 80 символов буквами.")
    return name


def parse_phone(value: str) -> str:
    compact = re.sub(r"[ ()-]", "", value)
    if not re.fullmatch(r"\+[1-9][0-9]{9,14}", compact):
        raise InputError("Укажите телефон с кодом страны, например +7 900 123-45-67.")
    return compact


def parse_date(value: str) -> date:
    try:
        day = datetime.strptime(value, "%d.%m.%Y").date()
    except ValueError:
        raise InputError("Введите существующую дату в формате ДД.ММ.ГГГГ.") from None
    if day < datetime.now(ZONE).date():
        raise InputError("Эта дата уже прошла. Введите другую.")
    return day


def parse_slot(day: date, value: str) -> datetime:
    if not re.fullmatch(r"([01][0-9]|2[0-3]):00", value):
        raise InputError("Введите время с начала часа, например 14:00 (МСК).")
    slot = datetime.combine(day, datetime.strptime(value, "%H:%M").time(), ZONE)
    if slot <= datetime.now(ZONE):
        raise InputError("Это время уже прошло. Выберите будущий час.")
    return slot
