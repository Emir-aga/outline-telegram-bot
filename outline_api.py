"""Клиент для работы с Outline Management API."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass

import aiohttp


class OutlineAPIError(Exception):
    """Базовая ошибка для проблем при вызове Outline API."""


@dataclass(slots=True)
class OutlineAccessKey:
    """Результат успешного создания ключа в Outline API."""

    # Внутренний id ключа в Outline
    key_id: str
    # Готовый access URL для клиента Outline
    access_url: str


class OutlineAPIClient:
    """Мини-клиент для вызовов Outline Management API."""

    def __init__(
        self,
        base_url: str,
        verify_ssl: bool = False,
        timeout_seconds: int = 15,
    ) -> None:
        # Базовый URL приводим к виду без хвостового "/"
        self.base_url = base_url.rstrip("/")
        # Если False, SSL-проверка будет отключена (часто нужно для self-signed)
        self.verify_ssl = verify_ssl
        # Таймаут на весь HTTP-запрос
        self.timeout = aiohttp.ClientTimeout(total=timeout_seconds)

    async def create_access_key(self) -> OutlineAccessKey:
        """Создает новый ключ доступа в Outline."""
        payload = await self._request("POST", "/access-keys")
        key_id = payload.get("id")
        access_url = payload.get("accessUrl")

        if not key_id or not access_url:
            raise OutlineAPIError("Outline API вернул неполные данные ключа")
        return OutlineAccessKey(key_id=str(key_id), access_url=str(access_url))

    async def list_access_keys(self) -> list[dict]:
        """Возвращает список всех ключей с Outline-сервера."""
        payload = await self._request("GET", "/access-keys")
        keys = payload.get("accessKeys")
        if not isinstance(keys, list):
            raise OutlineAPIError("Outline API вернул некорректный список ключей")
        return keys

    async def delete_access_key(self, key_id: str) -> None:
        """Удаляет ключ по его id."""
        await self._request("DELETE", f"/access-keys/{key_id}")

    async def delete_access_key_by_url(self, access_url: str) -> bool:
        """Ищет ключ по accessUrl и удаляет его, если найден."""
        keys = await self.list_access_keys()
        for item in keys:
            if item.get("accessUrl") == access_url:
                key_id = str(item.get("id"))
                await self.delete_access_key(key_id)
                return True
        return False

    async def _request(
        self,
        method: str,
        endpoint: str,
        json_payload: dict | None = None,
    ) -> dict:
        """
        Универсальный HTTP-вызов Outline API:
        - выполняет запрос,
        - проверяет статус,
        - возвращает JSON-ответ в виде dict.
        """
        url = f"{self.base_url}{endpoint}"
        # Для aiohttp: ssl=False отключает проверку сертификата.
        ssl_ctx = None if self.verify_ssl else False

        try:
            async with aiohttp.ClientSession(timeout=self.timeout) as session:
                async with session.request(
                    method,
                    url,
                    json=json_payload,
                    ssl=ssl_ctx,
                ) as response:
                    data = await self._safe_json(response)
                    if response.status >= 400:
                        details = data if data else await response.text()
                        raise OutlineAPIError(
                            f"Ошибка Outline API {response.status}: {details}"
                        )
                    return data
        except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
            # Поднимаем единый тип ошибки, чтобы код выше обрабатывал ее одинаково.
            raise OutlineAPIError(f"Сетевая ошибка Outline API: {exc}") from exc

    @staticmethod
    async def _safe_json(response: aiohttp.ClientResponse) -> dict:
        """Безопасно читает JSON; при не-JSON/пустом теле возвращает пустой dict."""
        try:
            data = await response.json(content_type=None)
        except (aiohttp.ContentTypeError, ValueError):
            return {}
        if isinstance(data, dict):
            return data
        return {}
