"""Minimal Telegram Bot API client (no SDK, so the bot stays light on a free host)."""

from __future__ import annotations

import json
from typing import Any

import requests


class TelegramError(Exception):
    """Telegram returned ok=false, or the HTTP call failed."""


class TelegramAPI:
    def __init__(self, token: str, base_url: str = "https://api.telegram.org", timeout: int = 90):
        self.token = token
        self.base = f"{base_url}/bot{token}"
        self.file_base = f"{base_url}/file/bot{token}"
        self.timeout = timeout

    # ------------------------------------------------------------------ plumbing

    def call(self, method: str, files: dict | None = None, **params: Any) -> Any:
        data = {k: (json.dumps(v) if isinstance(v, (dict, list)) else v) for k, v in params.items() if v is not None}
        try:
            resp = requests.post(f"{self.base}/{method}", data=data, files=files, timeout=self.timeout)
        except requests.RequestException as exc:
            raise TelegramError(f"network error calling {method}: {exc}") from exc
        try:
            payload = resp.json()
        except ValueError as exc:
            raise TelegramError(f"{method} returned HTTP {resp.status_code}") from exc
        if not payload.get("ok"):
            raise TelegramError(payload.get("description") or f"{method} failed")
        return payload.get("result")

    # ------------------------------------------------------------------ methods

    def get_me(self) -> dict:
        return self.call("getMe")

    def set_webhook(self, url: str, secret_token: str | None = None) -> bool:
        return self.call(
            "setWebhook",
            url=url,
            secret_token=secret_token,
            allowed_updates=["message"],
            drop_pending_updates=False,  # deliver messages that arrived while the service was asleep
        )

    def delete_webhook(self) -> bool:
        return self.call("deleteWebhook", drop_pending_updates=False)

    def get_updates(self, offset: int | None = None, timeout: int = 30) -> list[dict]:
        return self.call("getUpdates", offset=offset, timeout=timeout, allowed_updates=["message"])

    def send_message(self, chat_id: int, text: str, **extra: Any) -> dict:
        return self.call(
            "sendMessage",
            chat_id=chat_id,
            text=text,
            parse_mode="HTML",
            disable_web_page_preview=True,
            **extra,
        )

    def send_document(self, chat_id: int, filename: str, data: bytes, caption: str | None = None,
                      mime: str = "application/octet-stream") -> dict:
        files = {"document": (filename, data, mime)}
        return self.call("sendDocument", files=files, chat_id=chat_id, caption=caption,
                         parse_mode="HTML")

    def download_file(self, file_id: str, max_bytes: int = 20 * 1024 * 1024) -> bytes:
        info = self.call("getFile", file_id=file_id)
        path = info.get("file_path")
        if not path:
            raise TelegramError("Telegram did not return a file path")
        url = f"{self.file_base}/{path}"
        with requests.get(url, stream=True, timeout=self.timeout) as resp:
            if resp.status_code != 200:
                raise TelegramError(f"file download failed: HTTP {resp.status_code}")
            chunks, total = [], 0
            for chunk in resp.iter_content(64 * 1024):
                total += len(chunk)
                if total > max_bytes:
                    raise TelegramError("file is larger than 20 MB")
                chunks.append(chunk)
        return b"".join(chunks)

    def upload_sticker(self, user_id: int, data: bytes, sticker_format: str) -> str:
        files = {"sticker": ("sticker.webp", data, "image/webp")}
        result = self.call("uploadStickerFile", files=files, user_id=user_id,
                           sticker_format=sticker_format)
        return result["file_id"]

    def create_sticker_set(self, user_id: int, name: str, title: str, stickers: list[dict]) -> bool:
        return self.call("createNewStickerSet", user_id=user_id, name=name, title=title,
                         stickers=stickers)
