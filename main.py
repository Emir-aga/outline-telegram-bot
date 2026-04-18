"""Точка входа Telegram-бота для выдачи Outline VPN-ключей."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from logging.handlers import RotatingFileHandler
from typing import Iterable

from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message
from aiogram.utils.keyboard import InlineKeyboardBuilder

from config import Settings, load_settings
from database import Database, UserRecord
from outline_api import OutlineAPIClient, OutlineAPIError


logger = logging.getLogger(__name__)
router = Router()
# Максимум неверных попыток ввода кодового слова до блокировки.
MAX_PASSPHRASE_ATTEMPTS = 2


class AuthStates(StatesGroup):
    """Состояния сценария авторизации пользователя."""

    # Бот ожидает от пользователя кодовое слово.
    waiting_passphrase = State()


class AdminStates(StatesGroup):
    """Состояния сценариев админ-панели."""

    # Ожидаем ввод user_id для удаления ключа.
    waiting_user_id_for_delete = State()
    # Ожидаем ввод user_id для снятия блокировки.
    waiting_user_id_for_unblock = State()


@dataclass(slots=True)
class AppContext:
    """Общий контекст приложения (конфиг + сервисы)."""

    settings: Settings
    db: Database
    outline: OutlineAPIClient


# Глобальный контейнер зависимостей, инициализируется в run_bot().
APP: AppContext | None = None


def get_app() -> AppContext:
    """Возвращает инициализированный контекст приложения."""
    if APP is None:
        raise RuntimeError("Приложение не инициализировано")
    return APP


def setup_logging(settings: Settings) -> None:
    """Настраивает логирование в файл и консоль."""
    formatter = logging.Formatter(
        fmt="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    file_handler = RotatingFileHandler(
        settings.log_file,
        maxBytes=1_000_000,
        backupCount=5,
        encoding="utf-8",
    )
    file_handler.setFormatter(formatter)

    stream_handler = logging.StreamHandler()
    stream_handler.setFormatter(formatter)

    level = getattr(logging, settings.log_level.upper(), logging.INFO)
    logging.basicConfig(level=level, handlers=[file_handler, stream_handler], force=True)


def is_admin(user_id: int) -> bool:
    """Проверяет, является ли пользователь администратором."""
    return user_id == get_app().settings.admin_id


def user_menu_kb() -> InlineKeyboardBuilder:
    """Создает inline-клавиатуру обычного пользователя."""
    kb = InlineKeyboardBuilder()
    kb.button(text="🔑 Мой ключ", callback_data="user:my_key")
    kb.button(text="📖 Инструкция", callback_data="user:instructions")
    kb.button(text="🆘 Поддержка", callback_data="user:support")
    kb.adjust(1)
    return kb


def admin_menu_kb() -> InlineKeyboardBuilder:
    """Создает inline-клавиатуру админ-панели."""
    kb = InlineKeyboardBuilder()
    kb.button(text="👥 Список пользователей", callback_data="admin:list_users")
    kb.button(text="🗑 Удалить ключ", callback_data="admin:delete_key")
    kb.button(text="🔓 Разблокировать пользователя", callback_data="admin:unblock_user")
    kb.button(text="📊 Статистика", callback_data="admin:stats")
    kb.adjust(1)
    return kb


def chunk_lines(lines: Iterable[str], limit: int = 3600) -> list[str]:
    """Делит длинный список строк на части, чтобы не превышать лимит Telegram."""
    chunks: list[str] = []
    current: list[str] = []
    current_size = 0

    for line in lines:
        if current_size + len(line) + 1 > limit:
            chunks.append("\n".join(current))
            current = [line]
            current_size = len(line)
        else:
            current.append(line)
            current_size += len(line) + 1

    if current:
        chunks.append("\n".join(current))
    return chunks


async def ensure_verified(message: Message, user_id: int) -> bool:
    """Пускает дальше только верифицированных пользователей."""
    db = get_app().db
    if await db.is_user_verified(user_id):
        return True
    await message.answer("Сначала выполните /start и введите кодовое слово.")
    return False


def auth_blocked_text() -> str:
    """Единый текст о блокировке после превышения попыток входа."""
    return (
        "Доступ заблокирован навсегда: превышено число попыток ввода кодового слова."
    )


def build_instruction_text() -> str:
    """Текст пользовательской инструкции по подключению Outline Client."""
    return (
        "Как подключить Outline VPN:\n"
        "1. Установите приложение Outline Client на телефон или ПК.\n"
        "2. Нажмите кнопку «Добавить сервер».\n"
        "3. Скопируйте ключ из сообщения бота.\n"
        "4. Вставьте ключ в Outline Client.\n"
        "5. Подключитесь к серверу.\n\n"
        "Если не получается, используйте кнопку «🆘 Поддержка»."
    )


@router.message(Command("start"))
async def start_handler(message: Message, state: FSMContext) -> None:
    """Стартовая команда: регистрация пользователя и запуск проверки кодового слова."""
    app = get_app()
    user = message.from_user
    if user is None:
        return

    # На каждом /start обновляем данные пользователя (например, username).
    await app.db.add_or_update_user(user.id, user.username)
    # Сбрасываем прошлое FSM-состояние, чтобы сценарий стартовал "с чистого листа".
    await state.clear()

    if await app.db.is_user_verified(user.id):
        await message.answer(
            "Вы уже авторизованы. Откройте меню:",
            reply_markup=user_menu_kb().as_markup(),
        )
        return

    # Проверяем, не заблокирован ли пользователь за превышение попыток входа.
    failed_attempts, is_blocked = await app.db.get_auth_state(user.id)
    if is_blocked or failed_attempts >= MAX_PASSPHRASE_ATTEMPTS:
        await message.answer(auth_blocked_text())
        logger.warning(
            "Заблокированный пользователь %s попытался снова пройти проверку",
            user.id,
        )
        return

    await state.set_state(AuthStates.waiting_passphrase)
    await message.answer("Введите кодовое слово для доступа:")


@router.message(AuthStates.waiting_passphrase)
async def passphrase_handler(message: Message, state: FSMContext) -> None:
    """Обрабатывает ввод кодового слова и считает неудачные попытки."""
    app = get_app()
    user = message.from_user
    if user is None or message.text is None:
        return

    await app.db.add_or_update_user(user.id, user.username)
    failed_attempts, is_blocked = await app.db.get_auth_state(user.id)
    if is_blocked or failed_attempts >= MAX_PASSPHRASE_ATTEMPTS:
        await state.clear()
        await message.answer(auth_blocked_text())
        logger.warning("Заблокированный пользователь %s ввел кодовое слово", user.id)
        return

    if message.text.strip() == app.settings.access_passphrase:
        # Успешная верификация: открываем доступ и сбрасываем FSM.
        await app.db.set_user_verified(user.id, True)
        await state.clear()
        await message.answer(
            "Доступ разрешен. Добро пожаловать!",
            reply_markup=user_menu_kb().as_markup(),
        )
        logger.info("Пользователь %s успешно прошел проверку кодовым словом", user.id)
        return

    current_attempts, blocked = await app.db.mark_auth_failed(
        user.id,
        max_attempts=MAX_PASSPHRASE_ATTEMPTS,
    )

    if blocked:
        # После достижения лимита попыток пользователь блокируется.
        await state.clear()
        await message.answer(auth_blocked_text())
        logger.warning(
            "Пользователь %s заблокирован после %s неудачных попыток",
            user.id,
            current_attempts,
        )
        return

    remaining = MAX_PASSPHRASE_ATTEMPTS - current_attempts
    await message.answer(f"Неверное кодовое слово. Осталось попыток: {remaining}.")
    logger.warning(
        "Пользователь %s ввел неверное кодовое слово (попытка %s из %s)",
        user.id,
        current_attempts,
        MAX_PASSPHRASE_ATTEMPTS,
    )


@router.callback_query(F.data == "user:my_key")
async def my_key_handler(callback: CallbackQuery) -> None:
    """Показывает существующий ключ пользователя или создает новый."""
    app = get_app()
    user = callback.from_user
    msg = callback.message
    if msg is None:
        return

    await callback.answer()
    # Кнопка доступна только после прохождения кодового слова.
    if not await ensure_verified(msg, user.id):
        return

    await app.db.add_or_update_user(user.id, user.username)
    db_user = await app.db.get_user(user.id)
    if db_user and db_user.access_key:
        await msg.answer(
            "Ваш VPN-ключ:\n"
            f"<code>{db_user.access_key}</code>\n\n"
            "Используйте этот ключ в Outline Client."
        )
        return

    try:
        # Запрос к Outline API асинхронный: бот не блокируется и может
        # обслуживать других пользователей, пока ждет ответ от сервера.
        created = await app.outline.create_access_key()
    except OutlineAPIError:
        logger.exception("Ошибка при создании ключа для user_id=%s", user.id)
        await msg.answer("Временная ошибка, попробуйте позже.")
        return

    await app.db.set_access_key(user.id, created.access_url)
    logger.info("Выдан новый ключ user_id=%s outline_id=%s", user.id, created.key_id)
    await msg.answer(
        "Новый VPN-ключ создан:\n"
        f"<code>{created.access_url}</code>\n\n"
        "Сохраните его в надежном месте."
    )


@router.callback_query(F.data == "user:instructions")
async def instructions_handler(callback: CallbackQuery) -> None:
    """Отправляет пошаговую инструкцию по настройке Outline Client."""
    msg = callback.message
    if msg is None:
        return
    await callback.answer()
    if not await ensure_verified(msg, callback.from_user.id):
        return
    await msg.answer(build_instruction_text())


@router.callback_query(F.data == "user:support")
async def support_handler(callback: CallbackQuery) -> None:
    """Отправляет контакт поддержки из настроек."""
    msg = callback.message
    if msg is None:
        return
    await callback.answer()
    if not await ensure_verified(msg, callback.from_user.id):
        return

    contact = get_app().settings.support_contact
    await msg.answer(f"Поддержка: {contact}")


@router.message(Command("admin"))
async def admin_handler(message: Message, state: FSMContext) -> None:
    """Открывает админ-панель (доступ только по ADMIN_ID)."""
    user = message.from_user
    if user is None:
        return
    if not is_admin(user.id):
        await message.answer("Доступно только администратору.")
        return

    await state.clear()
    await message.answer("Админ-панель:", reply_markup=admin_menu_kb().as_markup())


@router.callback_query(F.data == "admin:list_users")
async def admin_list_users_handler(callback: CallbackQuery) -> None:
    """Показывает список всех пользователей из БД."""
    app = get_app()
    msg = callback.message
    if msg is None:
        return
    await callback.answer()
    if not is_admin(callback.from_user.id):
        await msg.answer("Недостаточно прав.")
        return

    users = await app.db.get_all_users()
    if not users:
        await msg.answer("Пользователей пока нет.")
        return

    lines = ["Список пользователей:"]
    for user in users:
        lines.append(format_user_line(user))

    for chunk in chunk_lines(lines):
        await msg.answer(chunk)


@router.callback_query(F.data == "admin:stats")
async def admin_stats_handler(callback: CallbackQuery) -> None:
    """Показывает базовую статистику по пользователям и ключам."""
    app = get_app()
    msg = callback.message
    if msg is None:
        return
    await callback.answer()
    if not is_admin(callback.from_user.id):
        await msg.answer("Недостаточно прав.")
        return

    total = await app.db.count_users()
    with_keys = await app.db.count_users_with_keys()
    await msg.answer(
        "Статистика:\n"
        f"Всего пользователей: {total}\n"
        f"С активным ключом: {with_keys}"
    )


@router.callback_query(F.data == "admin:delete_key")
async def admin_delete_key_prompt_handler(callback: CallbackQuery, state: FSMContext) -> None:
    """Запрашивает у админа user_id для удаления ключа."""
    msg = callback.message
    if msg is None:
        return
    await callback.answer()
    if not is_admin(callback.from_user.id):
        await msg.answer("Недостаточно прав.")
        return

    await state.set_state(AdminStates.waiting_user_id_for_delete)
    await msg.answer("Введите user_id пользователя, у которого нужно удалить ключ:")


@router.message(AdminStates.waiting_user_id_for_delete)
async def admin_delete_key_handler(message: Message, state: FSMContext) -> None:
    """Удаляет ключ пользователя в Outline и очищает ключ в БД."""
    app = get_app()
    admin_user = message.from_user
    if admin_user is None or message.text is None:
        return
    if not is_admin(admin_user.id):
        await message.answer("Недостаточно прав.")
        await state.clear()
        return

    raw_id = message.text.strip()
    if not raw_id.isdigit():
        await message.answer("Некорректный ID. Введите числовой user_id.")
        return

    target_user_id = int(raw_id)
    target_user = await app.db.get_user(target_user_id)
    if target_user is None:
        await message.answer("Пользователь не найден в базе.")
        await state.clear()
        return

    if not target_user.access_key:
        await message.answer("У пользователя нет активного ключа.")
        await state.clear()
        return

    try:
        # В БД хранится accessUrl. Чтобы удалить ключ в Outline, получаем
        # список всех ключей и ищем нужный по этому URL.
        deleted_in_outline = await app.outline.delete_access_key_by_url(
            target_user.access_key
        )
    except OutlineAPIError:
        logger.exception("Ошибка удаления ключа для user_id=%s", target_user_id)
        await message.answer("Временная ошибка, попробуйте позже.")
        return

    await app.db.clear_access_key(target_user_id)
    await state.clear()

    if deleted_in_outline:
        await message.answer(f"Ключ пользователя {target_user_id} удален.")
    else:
        await message.answer(
            "Ключ не найден в Outline, но запись в БД очищена."
        )

    logger.info(
        "Админ %s удалил ключ пользователя %s",
        admin_user.id,
        target_user_id,
    )


@router.callback_query(F.data == "admin:unblock_user")
async def admin_unblock_user_prompt_handler(
    callback: CallbackQuery,
    state: FSMContext,
) -> None:
    """Запрашивает у админа user_id для разблокировки пользователя."""
    msg = callback.message
    if msg is None:
        return
    await callback.answer()
    if not is_admin(callback.from_user.id):
        await msg.answer("Недостаточно прав.")
        return

    await state.set_state(AdminStates.waiting_user_id_for_unblock)
    await msg.answer("Введите user_id пользователя для разблокировки:")


@router.message(AdminStates.waiting_user_id_for_unblock)
async def admin_unblock_user_handler(message: Message, state: FSMContext) -> None:
    """Снимает блокировку входа и сбрасывает счетчик ошибок пользователя."""
    app = get_app()
    admin_user = message.from_user
    if admin_user is None or message.text is None:
        return
    if not is_admin(admin_user.id):
        await message.answer("Недостаточно прав.")
        await state.clear()
        return

    raw_id = message.text.strip()
    if not raw_id.isdigit():
        await message.answer("Некорректный ID. Введите числовой user_id.")
        return

    target_user_id = int(raw_id)
    target_user = await app.db.get_user(target_user_id)
    if target_user is None:
        await message.answer("Пользователь не найден в базе.")
        await state.clear()
        return

    await app.db.unblock_user_auth(target_user_id)
    await state.clear()
    await message.answer(
        f"Пользователь {target_user_id} разблокирован. "
        "Счетчик попыток входа сброшен."
    )
    logger.info("Админ %s разблокировал пользователя %s", admin_user.id, target_user_id)


@router.message(Command("menu"))
async def menu_handler(message: Message) -> None:
    """Показывает пользователю главное меню с inline-кнопками."""
    user = message.from_user
    if user is None:
        return
    if not await ensure_verified(message, user.id):
        return
    await message.answer("Главное меню:", reply_markup=user_menu_kb().as_markup())


@router.message()
async def fallback_message_handler(message: Message) -> None:
    """Обработчик сообщений по умолчанию для подсказок пользователю."""
    user = message.from_user
    if user is None:
        return

    app = get_app()
    if await app.db.is_user_verified(user.id):
        await message.answer(
            "Используйте /menu для открытия кнопок или /admin для админ-панели."
        )
        return

    # Если пользователь заблокирован, сразу показываем причину отказа.
    failed_attempts, is_blocked = await app.db.get_auth_state(user.id)
    if is_blocked or failed_attempts >= MAX_PASSPHRASE_ATTEMPTS:
        await message.answer(auth_blocked_text())
        return

    await message.answer("Для начала работы используйте /start.")


def format_user_line(user: UserRecord) -> str:
    """Форматирует строку пользователя для ответа администратору."""
    username = f"@{user.username}" if user.username else "без username"
    key_status = "есть ключ" if user.access_key else "без ключа"
    verified = "верифицирован" if user.is_verified else "не верифицирован"
    blocked = "заблокирован" if user.is_blocked else "не заблокирован"
    attempts = f"ошибки входа: {user.failed_attempts}"
    return f"{user.user_id} | {username} | {key_status} | {verified} | {blocked} | {attempts}"


async def run_bot() -> None:
    """Инициализирует сервисы и запускает Telegram polling."""
    global APP
    # 1) Загружаем конфиг и поднимаем логирование.
    settings = load_settings()
    setup_logging(settings)

    # 2) Подключаем БД и гарантируем наличие таблиц.
    db = Database(settings.db_path)
    await db.connect()
    await db.init()

    # 3) Готовим клиента Outline API.
    outline = OutlineAPIClient(
        base_url=settings.outline_api_url,
        verify_ssl=settings.outline_verify_ssl,
    )
    # 4) Сохраняем зависимости в общий контекст приложения.
    APP = AppContext(settings=settings, db=db, outline=outline)

    # 5) Создаем Bot/Dispatcher и подключаем роутеры.
    bot = Bot(
        token=settings.bot_token,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )
    dp = Dispatcher()
    dp.include_router(router)

    logger.info("Бот запущен")
    try:
        await dp.start_polling(bot)
    finally:
        await db.close()
        await bot.session.close()
        logger.info("Бот остановлен")


if __name__ == "__main__":
    try:
        # Запуск главной async-функции.
        asyncio.run(run_bot())
    except KeyboardInterrupt:
        logger.info("Остановка по Ctrl+C")
