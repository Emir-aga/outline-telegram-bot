"""Работа с SQLite в async-режиме."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

import aiosqlite


@dataclass(slots=True)
class UserRecord:
    """Структура одной записи пользователя из таблицы users."""

    # Telegram user_id
    user_id: int
    # Username в Telegram (может отсутствовать)
    username: str | None
    # Access URL ключа Outline (может быть пустым)
    access_key: str | None
    # Дата первого сохранения пользователя
    created_at: str
    # Прошел ли пользователь проверку кодовым словом
    is_verified: bool
    # Количество неверных попыток ввода кодового слова
    failed_attempts: int
    # Статус блокировки после превышения лимита попыток
    is_blocked: bool


class Database:
    """Простой async-слой доступа к SQLite для бота."""

    def __init__(self, db_path: str) -> None:
        self.db_path = db_path
        # Соединение создается отдельно в connect()
        self._conn: aiosqlite.Connection | None = None
        # Лок нужен, чтобы избежать конфликтов параллельных запросов к SQLite
        self._lock = asyncio.Lock()

    async def connect(self) -> None:
        """Открывает подключение к SQLite и настраивает row_factory."""
        Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = await aiosqlite.connect(self.db_path)
        self._conn.row_factory = aiosqlite.Row

    async def close(self) -> None:
        """Закрывает соединение с БД."""
        if self._conn is not None:
            await self._conn.close()
            self._conn = None

    async def init(self) -> None:
        """Создает таблицу users и применяет простые миграции схемы."""
        conn = self._require_conn()
        async with self._lock:
            await conn.execute(
                """
                CREATE TABLE IF NOT EXISTS users (
                    user_id INTEGER PRIMARY KEY,
                    username TEXT,
                    access_key TEXT,
                    created_at TEXT NOT NULL,
                    is_verified INTEGER NOT NULL DEFAULT 0,
                    failed_attempts INTEGER NOT NULL DEFAULT 0,
                    is_blocked INTEGER NOT NULL DEFAULT 0
                )
                """
            )
            await self._migrate_schema()
            await conn.commit()

    async def _migrate_schema(self) -> None:
        """Добавляет недостающие колонки в уже существующей таблице."""
        conn = self._require_conn()
        cur = await conn.execute("PRAGMA table_info(users)")
        rows = await cur.fetchall()
        columns = {row["name"] for row in rows}

        if "failed_attempts" not in columns:
            await conn.execute(
                "ALTER TABLE users ADD COLUMN failed_attempts INTEGER NOT NULL DEFAULT 0"
            )
        if "is_blocked" not in columns:
            await conn.execute(
                "ALTER TABLE users ADD COLUMN is_blocked INTEGER NOT NULL DEFAULT 0"
            )

    async def add_or_update_user(self, user_id: int, username: str | None) -> None:
        """Создает пользователя при первом входе или обновляет username."""
        conn = self._require_conn()
        now_utc = datetime.now(timezone.utc).isoformat(timespec="seconds")
        async with self._lock:
            await conn.execute(
                """
                INSERT INTO users (user_id, username, created_at)
                VALUES (?, ?, ?)
                ON CONFLICT(user_id)
                DO UPDATE SET username=excluded.username
                """,
                (user_id, username, now_utc),
            )
            await conn.commit()

    async def get_user(self, user_id: int) -> UserRecord | None:
        """Возвращает пользователя по user_id или None."""
        conn = self._require_conn()
        async with self._lock:
            cur = await conn.execute("SELECT * FROM users WHERE user_id = ?", (user_id,))
            row = await cur.fetchone()
        if row is None:
            return None
        return self._row_to_user(row)

    async def is_user_verified(self, user_id: int) -> bool:
        """Проверяет флаг прохождения кодового слова."""
        conn = self._require_conn()
        async with self._lock:
            cur = await conn.execute(
                "SELECT is_verified FROM users WHERE user_id = ?",
                (user_id,),
            )
            row = await cur.fetchone()
        if row is None:
            return False
        return bool(row["is_verified"])

    async def set_user_verified(self, user_id: int, value: bool) -> None:
        """Устанавливает флаг верификации и сбрасывает счетчик ошибок входа."""
        conn = self._require_conn()
        async with self._lock:
            await conn.execute(
                """
                UPDATE users
                SET is_verified = ?, failed_attempts = 0
                WHERE user_id = ?
                """,
                (1 if value else 0, user_id),
            )
            await conn.commit()

    async def get_auth_state(self, user_id: int) -> tuple[int, bool]:
        """Возвращает количество ошибок входа и статус блокировки."""
        conn = self._require_conn()
        async with self._lock:
            cur = await conn.execute(
                """
                SELECT failed_attempts, is_blocked
                FROM users
                WHERE user_id = ?
                """,
                (user_id,),
            )
            row = await cur.fetchone()
        if row is None:
            return 0, False
        return int(row["failed_attempts"]), bool(row["is_blocked"])

    async def mark_auth_failed(
        self,
        user_id: int,
        max_attempts: int,
    ) -> tuple[int, bool]:
        """Увеличивает число неудачных попыток и блокирует при достижении лимита."""
        conn = self._require_conn()
        async with self._lock:
            await conn.execute(
                """
                UPDATE users
                SET failed_attempts = failed_attempts + 1
                WHERE user_id = ?
                """,
                (user_id,),
            )

            cur = await conn.execute(
                "SELECT failed_attempts FROM users WHERE user_id = ?",
                (user_id,),
            )
            row = await cur.fetchone()
            attempts = int(row["failed_attempts"]) if row else 0
            # Блокируем пользователя после достижения лимита.
            blocked = attempts >= max_attempts

            if blocked:
                await conn.execute(
                    "UPDATE users SET is_blocked = 1 WHERE user_id = ?",
                    (user_id,),
                )
            await conn.commit()
        return attempts, blocked

    async def unblock_user_auth(self, user_id: int) -> bool:
        """Снимает блокировку и обнуляет счетчик попыток пользователя."""
        conn = self._require_conn()
        async with self._lock:
            cur = await conn.execute(
                """
                SELECT failed_attempts, is_blocked
                FROM users
                WHERE user_id = ?
                """,
                (user_id,),
            )
            row = await cur.fetchone()
            if row is None:
                return False

            await conn.execute(
                """
                UPDATE users
                SET failed_attempts = 0, is_blocked = 0
                WHERE user_id = ?
                """,
                (user_id,),
            )
            await conn.commit()
            return True

    async def set_access_key(self, user_id: int, access_key: str) -> None:
        """Сохраняет VPN-ключ пользователя в БД."""
        conn = self._require_conn()
        async with self._lock:
            await conn.execute(
                "UPDATE users SET access_key = ? WHERE user_id = ?",
                (access_key, user_id),
            )
            await conn.commit()

    async def clear_access_key(self, user_id: int) -> None:
        """Удаляет VPN-ключ пользователя из БД (ставит NULL)."""
        conn = self._require_conn()
        async with self._lock:
            await conn.execute(
                "UPDATE users SET access_key = NULL WHERE user_id = ?",
                (user_id,),
            )
            await conn.commit()

    async def get_all_users(self) -> list[UserRecord]:
        """Возвращает список всех пользователей для админ-панели."""
        conn = self._require_conn()
        async with self._lock:
            cur = await conn.execute(
                "SELECT * FROM users ORDER BY created_at DESC, user_id DESC"
            )
            rows = await cur.fetchall()
        return [self._row_to_user(row) for row in rows]

    async def count_users(self) -> int:
        """Считает общее количество пользователей."""
        conn = self._require_conn()
        async with self._lock:
            cur = await conn.execute("SELECT COUNT(*) AS cnt FROM users")
            row = await cur.fetchone()
        return int(row["cnt"]) if row else 0

    async def count_users_with_keys(self) -> int:
        """Считает количество пользователей с активными ключами."""
        conn = self._require_conn()
        async with self._lock:
            cur = await conn.execute(
                "SELECT COUNT(*) AS cnt FROM users WHERE access_key IS NOT NULL"
            )
            row = await cur.fetchone()
        return int(row["cnt"]) if row else 0

    def _require_conn(self) -> aiosqlite.Connection:
        """Возвращает активное соединение с БД или бросает ошибку."""
        if self._conn is None:
            raise RuntimeError("Соединение с БД не инициализировано")
        return self._conn

    @staticmethod
    def _row_to_user(row: aiosqlite.Row) -> UserRecord:
        """Преобразует строку SQLite в dataclass UserRecord."""
        keys = set(row.keys())
        return UserRecord(
            user_id=int(row["user_id"]),
            username=row["username"],
            access_key=row["access_key"],
            created_at=row["created_at"],
            is_verified=bool(row["is_verified"]),
            failed_attempts=int(row["failed_attempts"]) if "failed_attempts" in keys else 0,
            is_blocked=bool(row["is_blocked"]) if "is_blocked" in keys else False,
        )
