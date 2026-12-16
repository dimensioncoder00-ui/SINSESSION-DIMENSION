from __future__ import annotations

import json
import re
from pathlib import Path


# One canonical key per icon. Keep fallback glyphs here so the editable JSON only
# contains custom emoji IDs and can never accidentally change bot copy.
EMOJIS: dict[str, str] = {
    "warning_emojid": "⚠️",
    "lock_emojid": "🔒",
    "add_emojid": "➕",
    "sessions_emojid": "🗂",
    "security_emojid": "🛡",
    "help_emojid": "❓",
    "settings_emojid": "⚙️",
    "web_emojid": "🌐",
    "compass_emojid": "🧭",
    "twofa_emojid": "🔐",
    "folder_emojid": "📁",
    "phone_emojid": "📱",
    "bot_emojid": "🤖",
    "success_emojid": "✅",
    "user_emojid": "👤",
    "health_emojid": "🩺",
    "export_emojid": "📤",
    "delete_emojid": "🗑",
    "remove_emojid": "➖",
    "users_emojid": "👥",
    "broadcast_emojid": "📣",
    "expired_emojid": "⌛",
    "package_emojid": "📦",
    "plug_emojid": "🔌",
    "copy_emojid": "📋",
    "chat_emojid": "💬",
    "reply_emojid": "↩️",
    "link_emojid": "🔗",
    "age_emojid": "📆",
    "limits_emojid": "🚦",
    "key_emojid": "🔑",
    "logout_emojid": "🚪",
    "owner_emojid": "👑",
    "send_emojid": "✉️",
    "edit_emojid": "✏️",
    "pin_emojid": "📌",
}


class EmojiConfig:
    def __init__(self, path: Path):
        self.path = path
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ValueError(f"Invalid emoji config: {path}") from exc
        if not isinstance(raw, dict):
            raise ValueError("emoji_config.json must contain a JSON object")
        unknown = set(raw) - set(EMOJIS)
        if unknown:
            raise ValueError(f"Unknown emoji config key(s): {', '.join(sorted(unknown))}")
        self.ids: dict[str, str] = {}
        for key in EMOJIS:
            value = str(raw.get(key, "") or "").strip()
            if value and not re.fullmatch(r"[0-9]{5,30}", value):
                raise ValueError(f"{key} must be blank or a numeric custom emoji ID")
            self.ids[key] = value
        self._fallback_to_key = {fallback: key for key, fallback in EMOJIS.items()}

    def render_text(self, text: str) -> str:
        """Upgrade configured plain emojis to HTML custom-emoji entities."""
        rendered = text
        # Longest first handles variation-selector forms before any shorter glyph.
        for fallback in sorted(self._fallback_to_key, key=len, reverse=True):
            emoji_id = self.ids[self._fallback_to_key[fallback]]
            if emoji_id:
                rendered = rendered.replace(
                    fallback,
                    f'<tg-emoji emoji-id="{emoji_id}">{fallback}</tg-emoji>',
                )
        return rendered

    def button(self, label: str, callback_data: str) -> dict[str, object]:
        result = {"text": label, "style": self._style(label, callback_data)}
        if callback_data.startswith("copytext:"):
            result["copy_text"] = {"text": callback_data.removeprefix("copytext:")}
        elif callback_data.startswith("url:"):
            result["url"] = callback_data.removeprefix("url:")
        else:
            result["callback_data"] = callback_data
        for fallback in sorted(self._fallback_to_key, key=len, reverse=True):
            if not label.startswith(fallback):
                continue
            emoji_id = self.ids[self._fallback_to_key[fallback]]
            if emoji_id:
                # Bot API renders the icon before text, so remove the fallback only
                # when a configured custom icon will replace it.
                result["text"] = label[len(fallback):].lstrip()
                result["icon_custom_emoji_id"] = emoji_id
            break
        return result

    @staticmethod
    def _style(label: str, callback_data: str) -> str:
        lowered = label.casefold()
        danger_words = ("delete", "remove", "revoke", "terminate", "disable", "cancel", "back", "‹")
        if callback_data.startswith(("del:", "delask:", "devrm:", "admin:revoke")) \
                or any(word in lowered for word in danger_words):
            return "danger"
        success_words = ("add", "grant", "enable", "yes", "check", "save", "copy")
        if callback_data.startswith(("add", "method:", "health:", "admin:grant", "qrpoll", "chats:",
                                     "sessionregions", "list:", "bulkhealth", "multiexport", "export:")) \
                or any(word in lowered for word in success_words):
            return "success"
        return "primary"
