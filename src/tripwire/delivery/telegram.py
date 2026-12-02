"""Minimal Telegram Bot API client over httpx (long polling, sendMessage, inline keyboards)."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

import httpx

log = logging.getLogger(__name__)


class TelegramError(RuntimeError):
    def __init__(self, method: str, description: str, code: int | None = None):
        super().__init__(f"{method}: {description}")
        self.code = code
        self.description = description


class TelegramClient:
    def __init__(self, token: str, http: httpx.AsyncClient, *, base_url: str = "https://api.telegram.org"):
        self._url = f"{base_url}/bot{token}/"
        self._http = http

    async def call(self, method: str, payload: dict[str, Any] | None = None, *, timeout: float = 30.0) -> Any:
        for attempt in range(4):
            try:
                response = await self._http.post(self._url + method, json=payload or {}, timeout=timeout)
            except httpx.TransportError as exc:
                if attempt == 3:
                    raise TelegramError(method, f"network error: {type(exc).__name__}") from None
                await asyncio.sleep(2**attempt)
                continue
            data = response.json()
            if data.get("ok"):
                return data.get("result")
            code = data.get("error_code")
            if code == 429:
                retry_after = int(data.get("parameters", {}).get("retry_after", 5))
                log.warning("telegram flood limit", extra={"method": method, "retry_after": retry_after})
                await asyncio.sleep(retry_after + 1)
                continue
            if code and code >= 500 and attempt < 3:
                await asyncio.sleep(2**attempt)
                continue
            raise TelegramError(method, data.get("description", "unknown error"), code)
        raise TelegramError(method, "too many retries")

    async def send_message(
        self,
        chat_id: int,
        text: str,
        *,
        silent: bool = False,
        reply_markup: dict | None = None,
        preview: bool = False,
        reply_to: int | None = None,
    ) -> dict:
        payload: dict[str, Any] = {
            "chat_id": chat_id,
            "text": text,
            "parse_mode": "HTML",
            "disable_notification": silent,
            "link_preview_options": {"is_disabled": not preview},
        }
        if reply_markup:
            payload["reply_markup"] = reply_markup
        if reply_to:
            payload["reply_parameters"] = {"message_id": reply_to, "allow_sending_without_reply": True}
        return await self.call("sendMessage", payload)

    async def edit_message(self, chat_id: int, message_id: int, text: str, reply_markup: dict | None = None) -> Any:
        payload: dict[str, Any] = {
            "chat_id": chat_id,
            "message_id": message_id,
            "text": text,
            "parse_mode": "HTML",
            "link_preview_options": {"is_disabled": True},
        }
        if reply_markup:
            payload["reply_markup"] = reply_markup
        try:
            return await self.call("editMessageText", payload)
        except TelegramError as exc:
            if "message is not modified" in exc.description:
                return None
            raise

    async def answer_callback(self, callback_id: str, text: str = "") -> Any:
        return await self.call("answerCallbackQuery", {"callback_query_id": callback_id, "text": text})

    async def get_updates(self, offset: int | None, timeout: int = 50) -> list[dict]:
        payload: dict[str, Any] = {"timeout": timeout, "allowed_updates": ["message", "callback_query"]}
        if offset is not None:
            payload["offset"] = offset
        return await self.call("getUpdates", payload, timeout=timeout + 10)

    async def send_photo(self, chat_id: int, photo: bytes, caption: str = "", *, reply_markup: dict | None = None,
                         silent: bool = True) -> Any:
        """PNG chart as a photo (multipart upload; caption up to 1024 characters, HTML)."""
        import json

        data: dict[str, str] = {"chat_id": str(chat_id), "caption": caption[:1024], "parse_mode": "HTML",
                                "disable_notification": "true" if silent else "false"}
        if reply_markup:
            data["reply_markup"] = json.dumps(reply_markup)
        for attempt in range(3):
            try:
                response = await self._http.post(self._url + "sendPhoto", data=data,
                                                 files={"photo": ("chart.png", photo, "image/png")}, timeout=60)
            except httpx.TransportError:
                if attempt == 2:
                    raise TelegramError("sendPhoto", "network error") from None
                await asyncio.sleep(2**attempt)
                continue
            result = response.json()
            if result.get("ok"):
                return result.get("result")
            if result.get("error_code") == 429:
                await asyncio.sleep(int(result.get("parameters", {}).get("retry_after", 5)) + 1)
                continue
            raise TelegramError("sendPhoto", result.get("description", "unknown error"), result.get("error_code"))
        raise TelegramError("sendPhoto", "too many retries")

    async def download_file(self, file_id: str, max_bytes: int = 5_000_000) -> bytes:
        """A file the owner sent to the bot (CSV statement). Bot API serves files up to 20 MB."""
        info = await self.call("getFile", {"file_id": file_id})
        if int(info.get("file_size") or 0) > max_bytes:
            raise TelegramError("getFile", f"file larger than {max_bytes // 1_000_000} MB")
        response = await self._http.get(self._url.replace("/bot", "/file/bot", 1) + info["file_path"], timeout=60)
        response.raise_for_status()
        return response.content

    async def get_me(self) -> dict:
        return await self.call("getMe")

    async def set_chat_menu_button(self, chat_id: int, menu_button: dict) -> Any:
        return await self.call("setChatMenuButton", {"chat_id": chat_id, "menu_button": menu_button})

    async def set_my_commands(self, commands: list[tuple[str, str]]) -> Any:
        return await self.call(
            "setMyCommands", {"commands": [{"command": c, "description": d} for c, d in commands]}
        )
