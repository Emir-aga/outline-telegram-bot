"""Загрузка конфигурации приложения из .env."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv


@dataclass(slots=True)
class Settings:
    """Единый объект с настройками приложения."""

    # Токен Telegram-бота от BotFather
    bot_token: str
    # Полный URL Outline Management API
    outline_api_url: str
    # Telegram user_id администратора
    admin_id: int
    # Кодовое слово для первичной верификации пользователя
    access_passphrase: str
    # Путь к SQLite-файлу
    db_path: str = "data/bot.db"
    # Путь к файлу логов
    log_file: str = "logs/bot.log"
    # Уровень логирования (INFO, WARNING, ERROR и т.д.)
    log_level: str = "INFO"
    # Контакт для кнопки "Поддержка"
    support_contact: str = "@admin"
    # Нужно ли строго проверять SSL-сертификат Outline API
    outline_verify_ssl: bool = False


def _require_env(name: str) -> str:
    """Возвращает обязательную переменную окружения или бросает ошибку."""
    value = os.getenv(name, "").strip()
    if not value:
        raise ValueError(f"Переменная окружения {name} обязательна")
    return value


def _as_bool(name: str, default: bool = False) -> bool:
    """Преобразует строковую переменную окружения в bool."""
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _ensure_parent_dir(file_path: str) -> None:
    """Создает родительскую директорию, если ее еще нет."""
    Path(file_path).parent.mkdir(parents=True, exist_ok=True)


def load_settings() -> Settings:
    """
    Загружает настройки из `.env`, валидирует обязательные поля
    и подготавливает директории под БД и логи.
    """
    load_dotenv()

    settings = Settings(
        bot_token=_require_env("BOT_TOKEN"),
        outline_api_url=_require_env("OUTLINE_API_URL"),
        admin_id=int(_require_env("ADMIN_ID")),
        access_passphrase=_require_env("ACCESS_PASSPHRASE"),
        db_path=os.getenv("DB_PATH", "data/bot.db"),
        log_file=os.getenv("LOG_FILE", "logs/bot.log"),
        log_level=os.getenv("LOG_LEVEL", "INFO").upper(),
        support_contact=os.getenv("SUPPORT_CONTACT", "@admin"),
        outline_verify_ssl=_as_bool("OUTLINE_API_VERIFY_SSL", default=False),
    )

    # Готовим директории заранее, чтобы не упасть при первом запуске.
    _ensure_parent_dir(settings.db_path)
    _ensure_parent_dir(settings.log_file)
    return settings
