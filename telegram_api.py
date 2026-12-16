from __future__ import annotations

from pathlib import Path

import httpx

from .emojis import EmojiConfig


class BotAPIError(RuntimeError):
    pass


class BotAPI:
    def __init__(self, token: str, emoji_config_path: Path):
        self.base = f"https://api.telegram.org/bot{token}"
        self.file_base = f"https://api.telegram.org/file/bot{token}"
        self.emojis = EmojiConfig(emoji_config_path)
        self.client: httpx.AsyncClient | None = None
        self.panel_messages: dict[int, int] = {}

    async def open(self) -> None:
        self.client = httpx.AsyncClient(timeout=httpx.Timeout(60, connect=10, write=30, pool=10))

    async def close(self) -> None:
        if self.client:
            await self.client.aclose()
        self.client = None

    async def call(self, method: str, payload: dict | None = None):
        if not self.client:
            raise BotAPIError("Bot API client is closed")
        try:
            response = await self.client.post(f"{self.base}/{method}", json=payload or {})
            body = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise BotAPIError(f"Telegram {method} request failed") from exc
        if response.status_code != 200 or not isinstance(body, dict) or not body.get("ok"):
            detail = body.get("description", "request rejected") if isinstance(body, dict) else "request rejected"
            raise BotAPIError(f"Telegram {method}: {str(detail)[:200]}")
        return body.get("result")

    async def multipart(self, method: str, fields: dict[str, str], file_field: str, path: Path, filename: str | None = None):
        if not self.client:
            raise BotAPIError("Bot API client is closed")
        try:
            with path.open("rb") as handle:
                response = await self.client.post(
                    f"{self.base}/{method}", data=fields,
                    files={file_field: (filename or path.name, handle, "application/octet-stream")},
                )
            body = response.json()
        except (OSError, httpx.HTTPError, ValueError) as exc:
            raise BotAPIError(f"Telegram {method} upload failed") from exc
        if response.status_code != 200 or not isinstance(body, dict) or not body.get("ok"):
            raise BotAPIError(str(body.get("description", "upload rejected"))[:200])
        return body.get("result")

    async def download(self, file_id: str, destination: Path, max_bytes: int = 32 * 1024 * 1024) -> Path:
        info = await self.call("getFile", {"file_id": file_id})
        remote = str((info or {}).get("file_path", ""))
        if not remote:
            raise BotAPIError("Telegram did not return a file path")
        if not self.client:
            raise BotAPIError("Bot API client is closed")
        destination.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        size = 0
        try:
            async with self.client.stream("GET", f"{self.file_base}/{remote}") as response:
                response.raise_for_status()
                with destination.open("wb") as handle:
                    async for chunk in response.aiter_bytes():
                        size += len(chunk)
                        if size > max_bytes:
                            raise BotAPIError("Session file exceeds 32 MB")
                        handle.write(chunk)
            destination.chmod(0o600)
        except (OSError, httpx.HTTPError) as exc:
            destination.unlink(missing_ok=True)
            raise BotAPIError("Could not download the Telegram file") from exc
        return destination

    async def send(self, chat_id: int, text: str, keyboard: list[list[tuple[str, str]]] | None = None,
                   *, edit_message_id: int | None = None) -> object:
        payload: dict = {"chat_id": chat_id, "text": self.emojis.render_text(text), "parse_mode": "HTML", "disable_web_page_preview": True}
        plain_payload: dict = {"chat_id": chat_id, "text": text, "parse_mode": "HTML", "disable_web_page_preview": True}
        if keyboard is not None:
            payload["reply_markup"] = {"inline_keyboard": [[self.emojis.button(label, data) for label, data in row] for row in keyboard]}
            plain_payload["reply_markup"] = {"inline_keyboard": [[
                ({"text": label, "copy_text": {"text": data.removeprefix("copytext:")}}
                 if data.startswith("copytext:") else
                 {"text": label, "url": data.removeprefix("url:")}
                 if data.startswith("url:") else {"text": label, "callback_data": data})
                for label, data in row] for row in keyboard]}

        async def compatible_call(method: str, body: dict):
            try:
                return await self.call(method, body)
            except BotAPIError:
                # A bad/unavailable premium emoji or a client/API rollout mismatch
                # must never make the bot unusable. Retry once with plain emojis and
                # unstyled buttons while preserving the requested action.
                fallback = dict(plain_payload)
                if "message_id" in body: fallback["message_id"] = body["message_id"]
                return await self.call(method, fallback)
        # Only inline-button navigation explicitly supplies an edit target.
        # Commands and new operations must create a fresh message instead of
        # unexpectedly rewriting the last panel in the chat.
        target_message = edit_message_id
        if target_message:
            payload["message_id"] = target_message
            try:
                result = await compatible_call("editMessageText", payload)
                if isinstance(result, dict) and result.get("message_id"):
                    self.panel_messages[chat_id] = int(result["message_id"])
                return result
            except BotAPIError as exc:
                if "message is not modified" in str(exc): return {}
                # Old/photo/inaccessible panel messages cannot be edited. Fall back
                # to one new canonical panel instead of breaking navigation.
                payload.pop("message_id", None)
        result = await compatible_call("sendMessage", payload)
        if keyboard is not None and isinstance(result, dict) and result.get("message_id"):
            self.panel_messages[chat_id] = int(result["message_id"])
        return result

    async def answer(self, callback_id: str, text: str = "", *, alert: bool = False) -> None:
        await self.call("answerCallbackQuery", {"callback_query_id": callback_id, "text": text[:200], "show_alert": alert})

    async def delete(self, chat_id: int, message_id: int) -> None:
        try:
            await self.call("deleteMessage", {"chat_id": chat_id, "message_id": message_id})
        except BotAPIError:
            pass
