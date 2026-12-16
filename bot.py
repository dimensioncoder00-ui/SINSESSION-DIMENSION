from __future__ import annotations

import asyncio
import contextlib
import html
import logging
import re
import shutil
import time
import uuid
import zipfile
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from .config import Config
from .qr_image import save_qr_png
from .session_service import SessionError, SessionService
from .store import Access, Store
from .telegram_api import BotAPI, BotAPIError


def esc(value) -> str:
    return html.escape(str(value or ""), quote=False)


def preview(value, limit: int = 240) -> str:
    text = str(value or "").strip()
    if len(text) <= limit:
        return text
    head = text[:max(1, limit - 1)].rsplit(" ", 1)[0] or text[:max(1, limit - 1)]
    return head.rstrip() + "…"


TWO_DIGIT_CALLING_CODES = frozenset({
    "20", "27", "30", "31", "32", "33", "34", "36", "39", "40", "41", "43", "44", "45", "46", "47", "48", "49",
    "51", "52", "53", "54", "55", "56", "57", "58", "60", "61", "62", "63", "64", "65", "66", "81", "82", "84", "86",
    "90", "91", "92", "93", "94", "95", "98",
})

CALLING_CODE_LABELS = {
    "+1": "United States / Canada", "+7": "Russia / Kazakhstan", "+20": "Egypt", "+27": "South Africa",
    "+30": "Greece", "+31": "Netherlands", "+32": "Belgium", "+33": "France", "+34": "Spain", "+36": "Hungary",
    "+39": "Italy", "+40": "Romania", "+41": "Switzerland", "+43": "Austria", "+44": "United Kingdom", "+45": "Denmark",
    "+46": "Sweden", "+47": "Norway", "+48": "Poland", "+49": "Germany", "+51": "Peru", "+52": "Mexico",
    "+53": "Cuba", "+54": "Argentina", "+55": "Brazil", "+56": "Chile", "+57": "Colombia", "+58": "Venezuela",
    "+60": "Malaysia", "+61": "Australia", "+62": "Indonesia", "+63": "Philippines", "+64": "New Zealand",
    "+65": "Singapore", "+66": "Thailand", "+81": "Japan", "+82": "South Korea", "+84": "Vietnam", "+86": "China",
    "+90": "Türkiye", "+91": "India", "+92": "Pakistan", "+93": "Afghanistan", "+94": "Sri Lanka", "+95": "Myanmar",
    "+98": "Iran", "+212": "Morocco", "+213": "Algeria", "+216": "Tunisia", "+218": "Libya", "+234": "Nigeria",
    "+251": "Ethiopia", "+254": "Kenya", "+255": "Tanzania", "+256": "Uganda", "+351": "Portugal", "+352": "Luxembourg",
    "+353": "Ireland", "+354": "Iceland", "+355": "Albania", "+356": "Malta", "+357": "Cyprus", "+358": "Finland",
    "+359": "Bulgaria", "+370": "Lithuania", "+371": "Latvia", "+372": "Estonia", "+380": "Ukraine", "+381": "Serbia",
    "+385": "Croatia", "+386": "Slovenia", "+420": "Czechia", "+421": "Slovakia", "+880": "Bangladesh",
    "+886": "Taiwan", "+960": "Maldives", "+961": "Lebanon", "+962": "Jordan", "+963": "Syria", "+964": "Iraq",
    "+965": "Kuwait", "+966": "Saudi Arabia", "+971": "United Arab Emirates", "+972": "Israel", "+973": "Bahrain",
    "+974": "Qatar", "+975": "Bhutan", "+976": "Mongolia", "+977": "Nepal", "+992": "Tajikistan", "+993": "Turkmenistan",
    "+994": "Azerbaijan", "+995": "Georgia", "+996": "Kyrgyzstan", "+998": "Uzbekistan", "unknown": "Phone unavailable",
}


def calling_code(phone: str | None) -> str:
    digits = re.sub(r"\D", "", str(phone or ""))
    if not digits:
        return "unknown"
    if digits[0] in {"1", "7"}:
        return "+" + digits[0]
    if len(digits) >= 2 and digits[:2] in TWO_DIGIT_CALLING_CODES:
        return "+" + digits[:2]
    return "+" + digits[:3]


def region_label(code: str) -> str:
    return CALLING_CODE_LABELS.get(code, f"Region {code}")


IST = ZoneInfo("Asia/Kolkata")


def stamp(value: int | None) -> str:
    if value is None:
        return "Lifetime"
    return datetime.fromtimestamp(value, IST).strftime("%d %b %Y, %I:%M %p IST")


def datetime_ist(value: datetime, *, seconds: bool = False) -> str:
    pattern = "%d %b %Y, %I:%M:%S %p IST" if seconds else "%d %b %Y, %I:%M %p IST"
    if value.tzinfo is None: value = value.replace(tzinfo=UTC)
    return value.astimezone(IST).strftime(pattern)


@dataclass
class Flow:
    stage: str
    data: dict = field(default_factory=dict)
    touched: float = field(default_factory=time.monotonic)


class SessionManagerBot:
    def __init__(self, config: Config, *, api: BotAPI | None = None):
        self.config = config
        self.api = api or BotAPI(config.bot_token, config.emoji_config_path)
        self.store = Store(config.database_path, config.admin_ids)
        self.sessions = SessionService(config.api_id, config.api_hash, config.sessions_root, self.store)
        self.flows: dict[int, Flow] = {}
        self.qr_watchers: dict[int, asyncio.Task] = {}
        self.qr_locks: dict[int, asyncio.Lock] = {}
        self.dialog_cache: dict[tuple[int, int], tuple[float, list[dict]]] = {}
        self.membership_cache: dict[int, tuple[float, bool]] = {}
        self.user_update_locks: dict[int, asyncio.Lock] = {}
        self.update_tasks: set[asyncio.Task] = set()
        self.device_monitor_task: asyncio.Task | None = None
        self.offset = 0
        self.running = False

    async def start(self) -> str:
        self.store.initialize(); await self.api.open()
        me = await self.api.call("getMe")
        await self.api.call("setMyName", {"name": "Session Manager by Dimension"})
        webhook = await self.api.call("getWebhookInfo")
        if isinstance(webhook, dict) and webhook.get("url"):
            await self.api.call("deleteWebhook", {"drop_pending_updates": False})
        await self.api.call("setMyCommands", {"commands": [
            {"command": "start", "description": "Open session manager"},
            {"command": "sessions", "description": "Manage your sessions"},
            {"command": "add", "description": "Add a Telegram session"},
            {"command": "help", "description": "Help and security guidance"},
            {"command": "cancel", "description": "Cancel the current operation"},
        ]})
        self.running = True
        self.device_monitor_task = asyncio.create_task(self._device_monitor_loop())
        return str((me or {}).get("username", "unknown"))

    async def close(self) -> None:
        self.running = False
        for task in self.qr_watchers.values(): task.cancel()
        self.qr_watchers.clear()
        current = asyncio.current_task()
        for task in list(self.update_tasks):
            if task is not current: task.cancel()
        if self.device_monitor_task and self.device_monitor_task is not current:
            self.device_monitor_task.cancel()
            with contextlib.suppress(asyncio.CancelledError): await self.device_monitor_task
        self.device_monitor_task = None
        await self.sessions.close(); await self.api.close()

    async def run(self) -> None:
        await self.start()
        last_expiry = 0.0
        try:
            while self.running:
                if time.monotonic() - last_expiry > 60:
                    await self._expire_access(); last_expiry = time.monotonic()
                try:
                    updates = await self.api.call("getUpdates", {"offset": self.offset, "timeout": 45,
                        "allowed_updates": ["message", "callback_query"]})
                    for update in updates or []:
                        self.offset = max(self.offset, int(update.get("update_id", 0)) + 1)
                        self.dispatch(update)
                except BotAPIError:
                    await asyncio.sleep(3)
        finally:
            await self.close()

    @staticmethod
    def _chat(update: dict) -> int | None:
        obj = update.get("message") or (update.get("callback_query") or {}).get("message") or {}
        try: return int((obj.get("chat") or {}).get("id"))
        except (ValueError, TypeError): return None

    def dispatch(self, update: dict) -> asyncio.Task:
        task = asyncio.create_task(self._handle_serialized(update))
        self.update_tasks.add(task)
        task.add_done_callback(self.update_tasks.discard)
        return task

    async def _handle_serialized(self, update: dict) -> None:
        obj = update.get("callback_query") or update.get("message") or {}
        uid = int((obj.get("from") or {}).get("id", 0) or 0)
        lock = self.user_update_locks.setdefault(uid, asyncio.Lock())
        async with lock:
            try:
                await self.handle(update)
            except Exception:
                logging.getLogger(__name__).exception("Update handling failed for user %s", uid)
                chat = self._chat(update)
                if chat:
                    with contextlib.suppress(Exception):
                        await self.api.send(chat, "⚠️ <b>Something went wrong</b>\n\nThe operation stopped safely. Please try again.", self._home_keyboard(self.store.access(chat)))

    async def handle(self, update: dict) -> None:
        callback = update.get("callback_query")
        message = update.get("message")
        obj = callback or message or {}
        user = obj.get("from") or {}
        uid = int(user.get("id", 0) or 0)
        chat = self._chat(update)
        if uid <= 0 or chat != uid:
            if callback: await self.api.answer(str(callback.get("id")), "Private chats only.", alert=True)
            return
        access = self.store.access(uid)
        if not access.active:
            if callback: await self.api.answer(str(callback.get("id")))
            await self.show_access_restricted(uid)
            return
        callback_data = str((callback or {}).get("data", ""))
        if not await self._is_channel_member(uid, refresh=callback_data == "verifyjoin"):
            if callback: await self.api.answer(str(callback.get("id")), "Join the required channel first.", alert=True)
            await self.show_join_required(uid)
            return
        self.store.touch(user)
        if callback:
            data = str(callback.get("data", ""))
            await self.api.answer(str(callback.get("id")), self._callback_notice(data))
            await self._callback(uid, data, int((callback.get("message") or {}).get("message_id", 0)), access)
        elif message:
            await self._message(uid, message, access)

    async def _is_channel_member(self, uid: int, *, refresh: bool = False) -> bool:
        if not self.config.membership_channel:
            return True
        cached = self.membership_cache.get(uid)
        if cached and not refresh and time.monotonic() - cached[0] < 120:
            return cached[1]
        try:
            member = await self.api.call("getChatMember", {"chat_id": self.config.membership_channel, "user_id": uid})
            status = str((member or {}).get("status", ""))
            joined = status in {"creator", "administrator", "member"} or (status == "restricted" and bool((member or {}).get("is_member")))
        except BotAPIError:
            joined = False
        self.membership_cache[uid] = (time.monotonic(), joined)
        return joined

    @staticmethod
    def _callback_notice(data: str) -> str:
        notices = (
            (("bulkhealth", "health:"), "Checking session health…"),
            (("chats:",), "Loading your chat inventory…"),
            (("account:",), "Loading account information…"),
            (("age:",), "Checking account age…"),
            (("limits:",), "Checking Telegram limits…"),
            (("otp:",), "Fetching the latest OTP…"),
            (("export:", "multinext"), "Preparing your export…"),
            (("method:local:qr",), "Generating a secure QR code…"),
        )
        for prefixes, notice in notices:
            if any(data == prefix or data.startswith(prefix) for prefix in prefixes):
                return notice
        return ""

    async def show_access_restricted(self, uid: int) -> None:
        await self.api.send(uid, "🔒 <b>Access restricted</b>\n\nContact the bot administrator to request access.")

    async def show_join_required(self, uid: int) -> None:
        await self.api.send(uid, f"🔒 <b>Channel membership required</b>\n\nJoin {esc(self.config.membership_channel)}, then tap Check membership.", [[("Check membership", "verifyjoin")]])

    def _home_keyboard(self, access: Access):
        rows = [[("➕ Add session", "add"), ("🗂 My sessions", "list")],
                [("🔐 Automation", "automation"), ("⌛ Subscription", "subscription")],
                [("🛡 Security", "security"), ("❓ Help", "help")]]
        if access.is_admin: rows.append([("⚙️ Admin panel", "admin")])
        return rows

    async def home(self, uid: int, access: Access, message_id: int | None = None) -> None:
        rows = self.store.sessions(uid)
        expiry = "Administrator · permanent access" if access.is_admin else f"Access until {stamp(access.expires_at)}"
        text = ("🧭 <b>Session Manager by Dimension</b>\n\n"
                f"Welcome. You have <b>{len(rows)}</b> locally stored session{'s' if len(rows) != 1 else ''}.\n"
                f"<i>{esc(expiry)}</i>\n\nChoose an action below.")
        await self.api.send(uid, text, self._home_keyboard(access), edit_message_id=message_id)

    async def _message(self, uid: int, message: dict, access: Access) -> None:
        text = str(message.get("text") or "").strip()
        command = text.split()[0].split("@")[0].lower() if text.startswith("/") else ""
        if command in {"/start", "/menu"}:
            await self.cancel(uid); await self.home(uid, access); return
        if command == "/cancel":
            await self.cancel(uid); await self.api.send(uid, "Operation cancelled.", self._home_keyboard(access)); return
        if command == "/sessions": await self.show_sessions(uid); return
        if command == "/add": await self.show_add(uid, access); return
        if command == "/help": await self.show_help(uid, access); return
        document = message.get("document") or {}
        filename = str(document.get("file_name") or "")
        flow = self.flows.get(uid)
        explicit_upload = (flow is not None and time.monotonic() - flow.touched <= 600
                           and flow.stage in {"telethon_file", "pyrogram_file"})
        if not explicit_upload and document.get("file_id") and filename.lower().endswith((".session", ".zip")):
            await self.cancel(uid)
            try:
                await self._import_dropped_document(uid, document, access)
            except (SessionError, BotAPIError, ValueError, OSError, zipfile.BadZipFile) as exc:
                await self.api.send(uid, f"⚠️ <b>Import failed</b>\n\n{esc(exc)}", [[("Try another file", "add"), ("Menu", "home")]])
            return
        if not flow or time.monotonic() - flow.touched > 600:
            self.flows.pop(uid, None); await self.home(uid, access); return
        flow.touched = time.monotonic()
        try:
            await self._flow_message(uid, message, text, flow, access)
        except (SessionError, ValueError) as exc:
            await self.api.send(uid, f"⚠️ <b>Could not continue</b>\n\n{esc(exc)}", [[("Try again", "noop"), ("Cancel", "cancel")]])

    async def _callback(self, uid: int, data: str, message_id: int, access: Access) -> None:
        try:
            if data == "noop": return
            active = self.flows.get(uid)
            text_flows = {"send_message", "reply_message", "edit_message", "start_chat_target", "start_chat_message", "create_chat", "join_chat", "zip_name", "manual_2fa_current", "manual_2fa_new", "manual_2fa_remove", "profile_name", "profile_username", "profile_bio", "profile_birthday", "profile_photo", "user_auto_password", "user_auto_hint", "admin_grant", "admin_revoke", "broadcast"}
            if active and active.stage in text_flows and data != "noop" and not data.startswith(("multitoggle:", "multinext")):
                self.flows.pop(uid, None)
            if data in {"home", "cancel"}: await self.cancel(uid); await self.home(uid, access, message_id); return
            if data == "add": await self.show_add(uid, access, message_id); return
            if data == "list": await self.show_sessions(uid, message_id); return
            if data.startswith("list:"):
                _, region, page = data.split(":", 2)
                await self.show_sessions(uid, message_id, int(page), region); return
            if data == "sessionregions":
                await self.show_session_regions(uid, message_id); return
            if data == "help": await self.show_help(uid, access, message_id); return
            if data == "security": await self.show_security(uid, message_id); return
            if data == "subscription": await self.show_subscription(uid, access, message_id); return
            if data == "automation": await self.show_automation(uid, message_id); return
            if data.startswith("autouser:"):
                await self.user_automation_action(uid, data.split(":", 1)[1], message_id); return
            if data.startswith("dimensionwork_ask:"):
                await self.show_dimensionwork_confirmation(uid, int(data.split(":", 1)[1]), access, message_id); return
            if data.startswith("dimensionwork_run:"):
                await self.run_dimensionwork(uid, int(data.split(":", 1)[1]), access, message_id); return
            if data.startswith("clear_chats_ask:"):
                await self.show_clear_chats_confirmation(uid, int(data.split(":", 1)[1]), access, message_id); return
            if data.startswith("clear_chats_confirm:"):
                await self.run_clear_chats(uid, int(data.split(":", 1)[1]), access, message_id); return
            if data == "verifyjoin": await self.home(uid, access, message_id); return
            if data.startswith("addtarget:"):
                target = data.split(":", 1)[1]
                if target != "local": raise ValueError("Invalid destination.")
                await self.show_methods(uid, target, message_id); return
            if data.startswith("method:"):
                _, target, method = data.split(":", 2)
                if target != "local": raise ValueError("Invalid destination.")
                await self.begin_method(uid, target, method); return
            if data == "qrpoll":
                state = await self._resolve_qr(uid, access)
                if state == "pending":
                    await self.api.send(uid, "QR has not been approved yet.", [[("Check again", "qrpoll"), ("Cancel", "cancel")]])
                return
            if data == "multiexport": await self.show_multi_export(uid, access, message_id); return
            if data == "bulkhealth": await self.bulk_health(uid, access, message_id); return
            if data == "bulkremove": await self.show_bulk_remove(uid, access, message_id); return
            if data.startswith("bulkremove_toggle:"):
                await self.toggle_bulk_remove(uid, int(data.split(":", 1)[1]), access, message_id); return
            if data.startswith("bulkremove_page:"):
                await self.show_bulk_remove(uid, access, message_id, int(data.split(":", 1)[1])); return
            if data == "bulkremove_review":
                await self.review_bulk_remove(uid, access, message_id); return
            if data == "bulkremove_confirm":
                await self.bulk_remove_selected(uid, access); return
            if data == "bulkremove_cancel":
                self.flows.pop(uid, None); await self.show_sessions(uid, message_id); return
            if data.startswith("multitoggle:"):
                await self.toggle_multi_export(uid, int(data.split(":", 1)[1]), access, message_id); return
            if data == "multinext":
                flow = self.flows.get(uid)
                if not flow or flow.stage != "multi_select" or not flow.data.get("selected"):
                    raise ValueError("Select at least one session.")
                flow.stage = "zip_name"; flow.touched = time.monotonic()
                await self.api.send(uid, "📦 <b>Name the export</b>\n\nSend a ZIP filename, for example <code>my_sessions</code>.", [[("Cancel", "cancel")]])
                return
            if data.startswith("s:"):
                await self.show_session(uid, int(data.split(":")[1]), access, message_id); return
            if data.startswith("cloneask:"):
                sid = int(data.split(":", 1)[1]); row = self._owned_session(uid, sid, access)
                if row["is_bot"]: raise ValueError("Bot-token sessions cannot be cloned here.")
                await self.api.send(uid, "🔐 <b>Clone session?</b>\n\nTelegram will create an independent authorization. Your old session stays active. The new file will be delivered in this private bot chat.",
                    [[("🟢 Clone & create new", f"clonecreate:{sid}"), ("🔴 Cancel", f"s:{sid}")]], edit_message_id=message_id); return
            if data.startswith("clonecreate:"):
                sid = int(data.split(":", 1)[1]); row = self._owned_session(uid, sid, access)
                await self.cancel(uid)
                self.flows[uid] = Flow("clone_working", {"old_sid": sid, "telegram_id": int(row["telegram_id"])})
                await self.api.send(uid, "Creating a new Telegram authorization…", [[("Cancel", "cancel")]], edit_message_id=message_id)
                result = await self.sessions.clone_session(row, uid)
                if result.get("password_required"):
                    self.flows[uid].stage = "clone_password"
                    await self.api.send(uid, "🔐 Telegram requires the account's current 2FA password for the new authorization. Send it in this private chat; delete your message afterwards.", [[("Cancel", "cancel")]])
                else:
                    await self._clone_ready(uid, result)
                return
            if data == "cloneadd":
                await self._clone_add(uid, access); return
            if data == "clonelogout":
                await self._clone_logout(uid, access); return
            if data.startswith("health:"):
                await self.health(uid, int(data.split(":")[1]), access); return
            if data.startswith("account:"):
                await self.show_account(uid, int(data.split(":")[1]), access, message_id); return
            if data.startswith("profile:"):
                await self.show_profile_editor(uid, int(data.split(":")[1]), access, message_id); return
            if data.startswith("profileedit:"):
                _, sid, field = data.split(":", 2); sid_int = int(sid); profile_row = self._owned_session(uid, sid_int, access)
                if profile_row["is_bot"]: raise ValueError("Account-detail editing is available for user sessions only.")
                prompts = {
                    "name": ("profile_name", "Send two lines:\n<code>first name\nlast name (optional)</code>"),
                    "username": ("profile_username", "Send the new public username, or <code>-</code> to remove it."),
                    "bio": ("profile_bio", "Send the new bio, or <code>-</code> to clear it."),
                    "birthday": ("profile_birthday", "Send date of birth as <code>DD-MM-YYYY</code>, or <code>-</code> to remove it."),
                    "photo": ("profile_photo", "Send the new profile image as a photo or image document (maximum 10 MB)."),
                }
                if field not in prompts: raise ValueError("Unknown profile field.")
                stage, prompt = prompts[field]; self.flows[uid] = Flow(stage, {"session_id": sid_int})
                await self.api.send(uid, f"✏️ <b>Edit account details</b>\n\n{prompt}", [[("‹ Back", f"profile:{sid}")]]); return
            if data.startswith("profileremovephoto:"):
                sid = int(data.split(":", 1)[1]); row = self._owned_session(uid, sid, access)
                if row["is_bot"]: raise ValueError("Account-detail editing is available for user sessions only.")
                removed = await self.sessions.remove_profile_photo(row)
                await self.api.send(uid, "✅ Profile photo removed." if removed else "This account has no profile photo.", [[("‹ Profile", f"profile:{sid}")]]); return
            if data.startswith("age:"):
                await self.show_age(uid, int(data.split(":")[1]), access, message_id); return
            if data.startswith("limits:"):
                await self.show_limits(uid, int(data.split(":")[1]), access, message_id); return
            if data.startswith("otp:"):
                await self.show_service_messages(uid, int(data.split(":")[1]), access, message_id); return
            if data.startswith("chats:"):
                _, sid, kind, page = data.split(":", 3)
                await self.show_chats(uid, int(sid), kind, int(page), access, message_id); return
            if data.startswith("chat:"):
                _, sid, dialog_id = data.split(":", 2)
                await self.show_chat(uid, int(sid), int(dialog_id), access, message_id); return
            if data.startswith("startchat:"):
                sid = int(data.split(":", 1)[1]); self._owned_session(uid, sid, access)
                self.flows[uid] = Flow("start_chat_target", {"session_id": sid})
                await self.api.send(uid, "✉️ <b>Start a chat</b>\n\nSend the recipient’s public <code>@username</code> or Telegram user ID.", [[("‹ Back", f"chats:{sid}:all:0")]]); return
            if data.startswith("sendto:"):
                _, sid, dialog_id = data.split(":", 2); self._owned_session(uid, int(sid), access)
                self.flows[uid] = Flow("send_message", {"session_id": int(sid), "dialog_id": int(dialog_id)})
                await self.api.send(uid, "💬 <b>Send message</b>\n\nSend the text to deliver. Telegram formatting is not applied.", [[("‹ Back", f"chat:{sid}:{dialog_id}")]]); return
            if data.startswith("replyto:"):
                _, sid, dialog_id, message = data.split(":", 3); self._owned_session(uid, int(sid), access)
                self.flows[uid] = Flow("reply_message", {"session_id": int(sid), "dialog_id": int(dialog_id), "message_id": int(message)})
                await self.api.send(uid, f"↩️ <b>Reply to message #{esc(message)}</b>\n\nSend the reply text.", [[("‹ Back", f"chat:{sid}:{dialog_id}")]]); return
            if data.startswith("editmsg:"):
                _, sid, dialog_id, message = data.split(":", 3); self._owned_session(uid, int(sid), access)
                self.flows[uid] = Flow("edit_message", {"session_id": int(sid), "dialog_id": int(dialog_id), "message_id": int(message)})
                await self.api.send(uid, f"✏️ <b>Edit message #{esc(message)}</b>\n\nSend the replacement text.", [[("‹ Back", f"chat:{sid}:{dialog_id}")]]); return
            if data.startswith("delmsgask:"):
                _, sid, dialog_id, target_message = data.split(":", 3)
                await self.api.send(uid, f"⚠️ <b>Delete message #{esc(target_message)} for everyone?</b>", [[("Delete message", f"delmsg:{sid}:{dialog_id}:{target_message}"), ("‹ Back", f"chat:{sid}:{dialog_id}")]], edit_message_id=message_id); return
            if data.startswith("delmsg:"):
                _, sid, dialog_id, target_message = data.split(":", 3); row = self._owned_session(uid, int(sid), access)
                await self.sessions.delete_message(row, int(dialog_id), int(target_message))
                await self.api.send(uid, "✅ Message deleted.", [[("‹ Conversation", f"chat:{sid}:{dialog_id}")]]); return
            if data.startswith("pinmsg:"):
                _, sid, dialog_id, target_message = data.split(":", 3); row = self._owned_session(uid, int(sid), access)
                await self.sessions.pin_message(row, int(dialog_id), int(target_message))
                await self.api.send(uid, "✅ Message pinned.", [[("‹ Conversation", f"chat:{sid}:{dialog_id}")]]); return
            if data.startswith("readchat:"):
                _, sid, dialog_id = data.split(":", 2); row = self._owned_session(uid, int(sid), access)
                await self.sessions.mark_read(row, int(dialog_id)); self.dialog_cache.pop((uid, int(sid)), None)
                await self.api.send(uid, "✅ Conversation marked as read.", [[("‹ Conversation", f"chat:{sid}:{dialog_id}")]]); return
            if data.startswith("create:"):
                _, sid, kind = data.split(":", 2); self._owned_session(uid, int(sid), access)
                self.flows[uid] = Flow("create_chat", {"session_id": int(sid), "kind": kind})
                await self.api.send(uid, f"➕ <b>Create {esc(kind)}</b>\n\nSend its title (1–128 characters).", [[("‹ Back", f"chats:{sid}:all:0")]]); return
            if data.startswith("joinchat:"):
                sid = int(data.split(":", 1)[1]); self._owned_session(uid, sid, access)
                self.flows[uid] = Flow("join_chat", {"session_id": sid})
                await self.api.send(uid, "🔗 <b>Join chat</b>\n\nSend a t.me invite link or public @username.", [[("‹ Back", f"chats:{sid}:all:0")]]); return
            if data.startswith("leaveask:"):
                _, sid, dialog_id = data.split(":", 2)
                await self.api.send(uid, "⚠️ <b>Leave this chat?</b>\n\nTelegram membership will be removed.", [[("Yes, leave", f"leave:{sid}:{dialog_id}"), ("‹ Back", f"chat:{sid}:{dialog_id}")]], edit_message_id=message_id); return
            if data.startswith("leave:"):
                _, sid, dialog_id = data.split(":", 2); row = self._owned_session(uid, int(sid), access)
                await self.sessions.leave_chat(row, int(dialog_id)); self.dialog_cache.pop((uid, int(sid)), None)
                await self.api.send(uid, "✅ Chat left successfully.", [[("‹ Chats", f"chats:{sid}:all:0")]]); return
            if data.startswith("logoutask:"):
                sid = int(data.split(":", 1)[1]); await self.api.send(uid, "⚠️ <b>Log this session out?</b>\n\nThis invalidates the Telegram authorization and removes its local file. This cannot be undone.", [[("Logout permanently", f"logout:{sid}"), ("‹ Back", f"s:{sid}")]], edit_message_id=message_id); return
            if data.startswith("logout:"):
                await self.logout_local(uid, int(data.split(":", 1)[1]), access); return
            if data.startswith("devallask:"):
                sid = int(data.split(":", 1)[1]); await self.api.send(uid, "⚠️ <b>Logout all other devices?</b>\n\nEvery Telegram authorization except this stored session will be terminated.", [[("Terminate others", f"devall:{sid}"), ("‹ Back", f"devices:{sid}")]], edit_message_id=message_id); return
            if data.startswith("devall:"):
                sid = int(data.split(":", 1)[1]); row = self._owned_session(uid, sid, access)
                count = await self.sessions.terminate_other_devices(row)
                await self.api.send(uid, f"✅ Logged out <b>{count}</b> other device(s).", [[("‹ Devices", f"devices:{sid}")]]); return
            if data.startswith("export:"):
                await self.export(uid, int(data.split(":")[1]), access); return
            if data.startswith("twofa:"):
                await self.show_twofa(uid, int(data.split(":")[1]), access, message_id); return
            if data.startswith("twofaset:"):
                sid = int(data.split(":")[1]); self._owned_session(uid, sid, access)
                self.flows[uid] = Flow("manual_2fa_new", {"session_id": sid})
                await self.api.send(uid, "🔐 <b>Set 2FA</b>\n\nSend the new password on the first line and an optional hint on the second line.\n\n<code>new password\noptional hint</code>", [[("Cancel", "cancel")]]); return
            if data.startswith("twofachange:"):
                sid = int(data.split(":")[1]); self._owned_session(uid, sid, access)
                self.flows[uid] = Flow("manual_2fa_current", {"session_id": sid})
                await self.api.send(uid, "🔐 <b>Verify current 2FA</b>\n\nTelegram requires the current password before it can be changed. Send the current password.", [[("Cancel", "cancel")]]); return
            if data.startswith("twofaremove:"):
                sid = int(data.split(":")[1]); self._owned_session(uid, sid, access)
                self.flows[uid] = Flow("manual_2fa_remove", {"session_id": sid})
                await self.api.send(uid, "⚠️ <b>Remove 2FA</b>\n\nSend the current 2FA password to confirm removal.", [[("Cancel", "cancel")]]); return
            if data.startswith("devices:"):
                await self.show_devices(uid, int(data.split(":")[1]), access, message_id); return
            if data.startswith("devrm:"):
                _, sid, auth_hash = data.split(":", 2); await self.remove_device(uid, int(sid), int(auth_hash), access); return
            if data.startswith("delask:"):
                sid = int(data.split(":")[1]); await self.api.send(uid, "⚠️ <b>Delete this session?</b>\n\nThe local .session file will be permanently removed.", [[("Yes, delete", f"del:{sid}"), ("Keep it", f"s:{sid}")]], edit_message_id=message_id); return
            if data.startswith("del:"):
                await self.delete_local(uid, int(data.split(":")[1]), access); return
            if data == "admin" or data.startswith("admin:"):
                if not access.is_admin: raise ValueError("Administrator access required.")
                if data == "admin": await self.show_admin(uid, message_id)
                else: await self.admin_action(uid, data.split(":", 1)[1], message_id)
                return
        except (SessionError, ValueError) as exc:
            await self.api.send(uid, f"⚠️ <b>Action failed</b>\n\n{esc(exc)}", [[("Back to menu", "home")]])

    async def cancel(self, uid: int) -> None:
        flow = self.flows.pop(uid, None)
        if flow and flow.stage == "clone_ready":
            path = flow.data.get("path")
            if isinstance(path, Path): path.unlink(missing_ok=True)
        if flow and flow.data.get("qr_message_id"):
            await self.api.delete(uid, int(flow.data["qr_message_id"]))
        watcher = self.qr_watchers.pop(uid, None)
        if watcher and watcher is not asyncio.current_task():
            watcher.cancel()
            with contextlib.suppress(asyncio.CancelledError): await watcher
        await self.sessions.cancel(uid)

    async def show_add(self, uid: int, access: Access, message_id: int | None = None) -> None:
        keyboard = [[("📁 Save to my bot account", "addtarget:local")]]
        keyboard.append([("‹ Back", "home")])
        await self.api.send(uid, "➕ <b>Add a session</b>\n\nChoose where the new session should be stored.", keyboard, edit_message_id=message_id)

    async def show_methods(self, uid: int, target: str, message_id: int | None = None) -> None:
        rows = [[("📱 Phone + code", f"method:{target}:phone"), ("▦ QR login", f"method:{target}:qr")],
                [("Telethon file", f"method:{target}:telethon_file"), ("Telethon string", f"method:{target}:telethon_string")],
                [("Pyrogram file", f"method:{target}:pyrogram_file"), ("Pyrogram string", f"method:{target}:pyrogram_string")],
                [("🤖 Bot token", f"method:{target}:bot_token")], [("‹ Back", "add")]]
        await self.api.send(uid, "🔌 <b>Choose login method</b>\n\nCredentials are processed once. Uploaded files and input messages remain in this private chat.", rows, edit_message_id=message_id)

    async def begin_method(self, uid: int, target: str, method: str) -> None:
        prompts = {
            "phone": ("phone", "📱 <b>Phone login</b>\n\nSend the international phone number, for example <code>+447700900123</code>."),
            "telethon_string": ("telethon_string", "Send the <b>Telethon StringSession</b>."),
            "pyrogram_string": ("pyrogram_string", "Send the <b>Pyrogram session string</b>."),
            "bot_token": ("bot_token", "Send the <b>Telegram bot token</b>."),
            "telethon_file": ("telethon_file", "Upload the Telethon <code>.session</code> file as a document."),
            "pyrogram_file": ("pyrogram_file", "Upload the Pyrogram <code>.session</code> file as a document."),
        }
        if method == "qr":
            qr = await self.sessions.start_qr(uid); image_path = self.sessions.user_dir(uid) / ".login-qr.png"
            save_qr_png(qr["url"], image_path)
            expires = datetime_ist(qr["expires_at"], seconds=True)
            caption = ("Telegram session login QR\n\n"
                       "1. Open Telegram Settings\n2. Open Devices\n3. Tap Link Desktop Device\n4. Scan this image\n\n"
                       f"Expires: {expires}\nKeep this QR private.")
            try: photo = await self.api.multipart("sendPhoto", {"chat_id": str(uid), "caption": caption}, "photo", image_path)
            finally: image_path.unlink(missing_ok=True)
            self.flows[uid] = Flow("qr", {"target": target, "qr_message_id": (photo or {}).get("message_id")})
            await self.api.send(uid, "▦ <b>QR login is listening</b>\n\nScan before expiry. The bot will detect approval automatically, or you can check manually.", [[("Check login", "qrpoll"), ("Cancel", "cancel")]])
            self.qr_watchers[uid] = asyncio.create_task(self._watch_qr(uid))
            return
        stage, prompt = prompts[method]; self.flows[uid] = Flow(stage, {"target": target, "method": method})
        await self.api.send(uid, prompt, [[("Cancel", "cancel")]])

    async def _flow_message(self, uid: int, message: dict, text: str, flow: Flow, access: Access) -> None:
        stage, target = flow.stage, flow.data.get("target", "local")
        if stage == "clone_password":
            result = await self.sessions.clone_password(uid, text, int(flow.data["telegram_id"]))
            await self._clone_ready(uid, result); return
        if stage == "phone":
            await self.sessions.start_phone(uid, text)
            flow.stage = "phone_code"; await self.api.send(uid, "✅ Code sent. Send the Telegram verification code in this private chat; delete your message afterwards.", [[("Cancel", "cancel")]]); return
        if stage == "phone_code":
            result = await self.sessions.submit_code(uid, text)
            if result.get("password_required") or result.get("state") == "password_required":
                flow.stage = "phone_password"; await self.api.send(uid, "🔐 Send the account’s current 2FA password in this private chat; delete your message afterwards.", [[("Cancel", "cancel")]]); return
            await self._added(uid, result, target, access); return
        if stage == "phone_password":
            result = await self.sessions.submit_password(uid, text)
            await self._added(uid, result, target, access); return
        if stage in {"telethon_string", "pyrogram_string", "bot_token"}:
            if stage == "telethon_string": result = await self.sessions.import_telethon_string(uid, text)
            elif stage == "pyrogram_string": result = await self.sessions.import_pyrogram_string(uid, text)
            else: result = await self.sessions.create_bot(uid, text)
            await self._added(uid, result, target, access); return
        if stage in {"telethon_file", "pyrogram_file"}:
            document = message.get("document") or {}
            if not document.get("file_id"): raise ValueError("Upload the session as a document, not as text.")
            temp = self.sessions.user_dir(uid) / f".upload-{int(time.time())}.session"
            await self.api.download(str(document["file_id"]), temp)
            result = await self.sessions.import_file(uid, temp, stage)
            await self._added(uid, result, target, access); return
        if stage == "manual_2fa_current":
            if not text: raise ValueError("Send the current 2FA password.")
            flow.data["current_password"] = text
            flow.stage = "manual_2fa_new"
            await self.api.send(uid, "🔐 <b>Choose the new 2FA</b>\n\nSend the new password on the first line and an optional hint on the second line.\n\n<code>new password\noptional hint</code>", [[("Cancel", "cancel")]]); return
        if stage == "manual_2fa_new":
            parts = text.splitlines()
            if not parts or not parts[0]: raise ValueError("Send the new password on the first line. The hint on the second line is optional.")
            row = self._owned_session(uid, int(flow.data["session_id"]), access)
            await self.sessions.set_2fa(row, parts[0], parts[1] if len(parts) > 1 else "", flow.data.get("current_password"))
            self.flows.pop(uid, None); await self.api.send(uid, "✅ <b>2FA updated</b>\n\nTelegram confirmed the new password and hint.", [[("Back to session", f"s:{row['id']}")]]); return
        if stage == "manual_2fa_remove":
            if not text: raise ValueError("Send the current 2FA password.")
            row = self._owned_session(uid, int(flow.data["session_id"]), access)
            await self.sessions.remove_2fa(row, text)
            self.flows.pop(uid, None); await self.api.send(uid, "✅ <b>2FA removed</b>\n\nTelegram confirmed that cloud-password protection is disabled.", [[("Back to session", f"s:{row['id']}")]]); return
        if stage == "profile_name":
            parts = text.splitlines()
            if not parts or not parts[0].strip(): raise ValueError("First name is required on the first line.")
            row = self._owned_session(uid, int(flow.data["session_id"]), access)
            await self.sessions.update_profile_name(row, parts[0], parts[1] if len(parts) > 1 else "")
            self.flows.pop(uid, None); await self.api.send(uid, "✅ Full name updated.", [[("‹ Account details", f"profile:{row['id']}")]]); return
        if stage == "profile_username":
            row = self._owned_session(uid, int(flow.data["session_id"]), access)
            await self.sessions.update_profile_username(row, text)
            self.flows.pop(uid, None); await self.api.send(uid, "✅ Username updated.", [[("‹ Account details", f"profile:{row['id']}")]]); return
        if stage == "profile_bio":
            row = self._owned_session(uid, int(flow.data["session_id"]), access)
            await self.sessions.update_profile_bio(row, text)
            self.flows.pop(uid, None); await self.api.send(uid, "✅ Bio updated.", [[("‹ Account details", f"profile:{row['id']}")]]); return
        if stage == "profile_birthday":
            row = self._owned_session(uid, int(flow.data["session_id"]), access)
            if text == "-": day = month = year = None
            else:
                try: parsed = datetime.strptime(text, "%d-%m-%Y")
                except ValueError as exc: raise ValueError("Use a valid date in DD-MM-YYYY format.") from exc
                day, month, year = parsed.day, parsed.month, parsed.year
            await self.sessions.update_profile_birthday(row, day, month, year)
            self.flows.pop(uid, None); await self.api.send(uid, "✅ Date of birth updated.", [[("‹ Account details", f"profile:{row['id']}")]]); return
        if stage == "profile_photo":
            photos = message.get("photo") or []; document = message.get("document") or {}
            file_id = str((photos[-1] if photos else document).get("file_id") or "")
            mime = str(document.get("mime_type") or "")
            if not file_id or (document and not mime.startswith("image/")): raise ValueError("Send an image as a Telegram photo or image document.")
            row = self._owned_session(uid, int(flow.data["session_id"]), access)
            suffix = Path(str(document.get("file_name") or "profile.jpg")).suffix.lower()
            if suffix not in {".jpg", ".jpeg", ".png", ".webp"}: suffix = ".jpg"
            temp = self.sessions.user_dir(uid) / f".profile-{uuid.uuid4().hex}{suffix}"
            try:
                await self.api.download(file_id, temp, max_bytes=10 * 1024 * 1024)
                await self.sessions.update_profile_photo(row, temp)
            finally: temp.unlink(missing_ok=True)
            self.flows.pop(uid, None); await self.api.send(uid, "✅ Profile photo updated.", [[("‹ Account details", f"profile:{row['id']}")]]); return
        if stage == "start_chat_target":
            row = self._owned_session(uid, int(flow.data["session_id"]), access)
            peer = await self.sessions.resolve_peer(row, text)
            flow.data.update({"dialog_id": peer["id"], "dialog_title": peer["title"]})
            flow.stage = "start_chat_message"
            await self.api.send(uid, f"✅ <b>Recipient found</b>\n\n{esc(peer['title'])} · <code>{peer['id']}</code>\n\nNow send the message text.", [[("‹ Back", f"chats:{row['id']}:all:0")]]); return
        if stage == "start_chat_message":
            row = self._owned_session(uid, int(flow.data["session_id"]), access)
            sent_id = await self.sessions.send_text(row, int(flow.data["dialog_id"]), text)
            sid, did = row["id"], flow.data["dialog_id"]
            self.flows.pop(uid, None); self.dialog_cache.pop((uid, int(sid)), None)
            await self.api.send(uid, f"✅ Message sent to <b>{esc(flow.data['dialog_title'])}</b> as <code>#{sent_id}</code>.", [[("Open conversation", f"chat:{sid}:{did}"), ("‹ Chats", f"chats:{sid}:all:0")]]); return
        if stage == "admin_grant": await self._grant_from_text(uid, text); return
        if stage == "admin_revoke": await self._revoke_from_text(uid, text); return
        if stage == "broadcast": await self._broadcast(uid, text); return
        if stage == "user_auto_password":
            if not text or len(text) > 256: raise ValueError("Default 2FA password must contain 1 to 256 characters.")
            flow.data["password"] = text; flow.stage = "user_auto_hint"
            await self.api.send(uid, "Now send the optional hint (maximum 64 characters), or send <code>-</code> for no hint.", [[("Cancel", "cancel")]]); return
        if stage == "user_auto_hint":
            hint = "" if text == "-" else text
            if len(hint) > 64: raise ValueError("Hint must not exceed 64 characters.")
            self.store.set_user_setting(uid, "auto_2fa_password", flow.data["password"])
            self.store.set_user_setting(uid, "auto_2fa_hint", hint)
            self.flows.pop(uid, None); await self.api.send(uid, "✅ Your Auto-2FA password and hint were saved.", [[("Automation settings", "automation")]]); return
        if stage == "zip_name":
            await self.export_multiple(uid, text, access); return
        if stage in {"send_message", "reply_message"}:
            row = self._owned_session(uid, int(flow.data["session_id"]), access)
            reply_to = int(flow.data["message_id"]) if stage == "reply_message" else None
            sent_id = await self.sessions.send_text(row, int(flow.data["dialog_id"]), text, reply_to)
            sid, did = flow.data["session_id"], flow.data["dialog_id"]; self.flows.pop(uid, None)
            await self.api.send(uid, f"✅ Message sent as <code>#{sent_id}</code>.", [[("‹ Conversation", f"chat:{sid}:{did}")]]); return
        if stage == "edit_message":
            row = self._owned_session(uid, int(flow.data["session_id"]), access)
            await self.sessions.edit_text(row, int(flow.data["dialog_id"]), int(flow.data["message_id"]), text)
            sid, did = flow.data["session_id"], flow.data["dialog_id"]; self.flows.pop(uid, None)
            await self.api.send(uid, "✅ Message edited.", [[("‹ Conversation", f"chat:{sid}:{did}")]]); return
        if stage == "create_chat":
            row = self._owned_session(uid, int(flow.data["session_id"]), access)
            created = await self.sessions.create_chat(row, text, flow.data["kind"])
            sid = flow.data["session_id"]; self.flows.pop(uid, None); self.dialog_cache.pop((uid, int(sid)), None)
            await self.api.send(uid, f"✅ <b>{esc(created['title'])}</b> created as a {esc(created['kind'])}.", [[("‹ Chats", f"chats:{sid}:all:0")]]); return
        if stage == "join_chat":
            row = self._owned_session(uid, int(flow.data["session_id"]), access); joined = await self.sessions.join_chat(row, text)
            sid = flow.data["session_id"]; self.flows.pop(uid, None); self.dialog_cache.pop((uid, int(sid)), None)
            await self.api.send(uid, f"✅ Joined <b>{esc(joined['title'])}</b>.", [[("‹ Chats", f"chats:{sid}:all:0")]]); return

    async def _resolve_qr(self, uid: int, access: Access) -> str:
        lock = self.qr_locks.setdefault(uid, asyncio.Lock())
        async with lock:
            flow = self.flows.get(uid)
            if not flow or flow.stage != "qr": return "finished"
            result = await self.sessions.poll_qr(uid)
            if result.get("pending"): return "pending"
            if result.get("password_required"):
                flow.stage = "phone_password"
                qr_message_id = flow.data.pop("qr_message_id", None)
                if qr_message_id: await self.api.delete(uid, int(qr_message_id))
                await self.api.send(uid, "🔐 <b>QR approved</b>\n\nSend the account’s current 2FA password.", [[("Cancel", "cancel")]])
                return "password_required"
            qr_message_id = flow.data.get("qr_message_id")
            await self._added(uid, result, flow.data.get("target", "local"), access)
            if qr_message_id: await self.api.delete(uid, int(qr_message_id))
            return "complete"

    async def _watch_qr(self, uid: int) -> None:
        try:
            while self.running:
                await asyncio.sleep(2)
                flow = self.flows.get(uid)
                if not flow or flow.stage != "qr": return
                state = await self._resolve_qr(uid, self.store.access(uid))
                if state != "pending": return
        except asyncio.CancelledError:
            raise
        except (SessionError, ValueError) as exc:
            flow = self.flows.get(uid)
            target = flow.data.get("target", "local") if flow else "local"
            await self.api.send(uid, f"⚠️ <b>QR login failed</b>\n\n{esc(exc)}", [[("Generate new QR", f"method:{target}:qr"), ("Cancel", "cancel")]])
            await self.cancel(uid)
        finally:
            if self.qr_watchers.get(uid) is asyncio.current_task(): self.qr_watchers.pop(uid, None)

    async def _clone_ready(self, uid: int, result: dict) -> None:
        flow = self.flows.get(uid)
        if not flow or flow.stage not in {"clone_working", "clone_password"}:
            raise SessionError("Clone request was cancelled.")
        path = result["path"]
        flow.stage = "clone_ready"
        flow.data["path"] = path
        flow.touched = time.monotonic()
        await self.api.multipart("sendDocument", {"chat_id": str(uid),
            "caption": "Fresh Telegram authorization. Keep this file private; anyone with it can access your account."},
            "document", path, f"cloned_{result['telegram_id']}.session")
        await self.api.send(uid, "✅ <b>Fresh session created and delivered</b>\n\nThe old authorization is still active. Choose what to do with the new one:",
            [[("🚪 Logout old session", "clonelogout")], [("➕ Add to bot", "cloneadd")],
             [("‹ Keep file only", "cancel")]])

    async def _clone_add(self, uid: int, access: Access) -> dict:
        flow = self.flows.get(uid)
        if not flow or flow.stage not in {"clone_ready", "clone_added"} or time.monotonic() - flow.touched > 600:
            raise ValueError("Clone selection expired. If the old account is still saved, start a new clone or log it out before importing the delivered file.")
        if flow.stage == "clone_added":
            return self._owned_session(uid, int(flow.data["new_sid"]), access)
        self._owned_session(uid, int(flow.data["old_sid"]), access)
        result = await self.sessions.add_clone(uid, flow.data["path"], int(flow.data["telegram_id"]))
        flow.data.pop("path", None)
        flow.data["new_sid"] = result["id"]
        flow.stage = "clone_added"
        await self.api.send(uid, "✅ <b>New session added to bot</b>\n\nBoth authorizations remain active. You can now safely log out only the old session if you want.",
            [[("🚪 Logout old session", "clonelogout")], [("Open new session", f"s:{result['id']}")]])
        return self._owned_session(uid, result["id"], access)

    async def _clone_logout(self, uid: int, access: Access) -> None:
        flow = self.flows.get(uid)
        if not flow or flow.stage not in {"clone_ready", "clone_added"}:
            raise ValueError("Clone selection expired. Use the session menu to manage old authorizations.")
        if flow.stage == "clone_ready":
            await self._clone_add(uid, access)
        old_sid = int(flow.data["old_sid"])
        new_sid = int(flow.data["new_sid"])
        new = self._owned_session(uid, new_sid, access)
        if not (await self.sessions.inspect(new))["authorized"]:
            raise SessionError("New session is not authorized; the old one was kept intact.")
        await self.logout_local(uid, old_sid, access)
        self.flows.pop(uid, None)
        await self.api.send(uid, "✅ Old authorization ended; the independently authorized new session remains in your bot.",
            [[("Open new session", f"s:{new_sid}")]])

    async def _import_dropped_document(self, uid: int, document: dict, access: Access) -> None:
        filename = Path(str(document.get("file_name") or "upload")).name
        suffix = ".zip" if filename.lower().endswith(".zip") else ".session"
        downloaded = self.sessions.user_dir(uid) / f".drop-{uuid.uuid4().hex}{suffix}"
        await self.api.send(uid, f"📦 <b>Importing {esc(filename)}</b>\n\nEvery session will be validated live with Telegram. Please wait.")
        await self.api.download(str(document["file_id"]), downloaded, max_bytes=50 * 1024 * 1024)
        if suffix == ".session":
            result = await self.sessions.import_any_file(uid, downloaded)
            await self._added(uid, result, "local", access)
            return
        added: list[dict] = []; failed: list[tuple[str, str]] = []
        try:
            if not zipfile.is_zipfile(downloaded): raise ValueError("The uploaded file is not a valid ZIP archive.")
            with zipfile.ZipFile(downloaded) as bundle:
                entries = [item for item in bundle.infolist() if not item.is_dir() and item.filename.lower().endswith(".session")]
                if not entries: raise ValueError("The ZIP does not contain any .session files.")
                if len(entries) > 100: raise ValueError("A ZIP may contain at most 100 session files.")
                total = 0
                for info in entries:
                    parts = Path(info.filename.replace("\\", "/")).parts
                    if info.flag_bits & 1: raise ValueError("Encrypted ZIP files are not supported.")
                    if info.file_size <= 0 or info.file_size > 32 * 1024 * 1024:
                        failed.append((Path(info.filename).name, "file size is invalid")); continue
                    total += info.file_size
                    if total > 128 * 1024 * 1024: raise ValueError("ZIP contents exceed the 128 MB safety limit.")
                    if info.compress_size and info.file_size / info.compress_size > 250:
                        raise ValueError("ZIP compression ratio exceeds the safety limit.")
                    if info.filename.startswith(("/", "\\")) or ".." in parts:
                        raise ValueError("ZIP contains an unsafe path.")
                    item_path = self.sessions.user_dir(uid) / f".zipitem-{uuid.uuid4().hex}.session"
                    try:
                        with bundle.open(info) as source, item_path.open("wb") as target:
                            shutil.copyfileobj(source, target, length=1024 * 1024)
                        item_path.chmod(0o600)
                        added.append(await self.sessions.import_any_file(uid, item_path))
                    except (SessionError, OSError) as exc:
                        item_path.unlink(missing_ok=True)
                        failed.append((Path(info.filename).name, str(exc)))
        finally:
            downloaded.unlink(missing_ok=True)
        lines = [f"✅ <b>ZIP import complete</b>", "", f"Added: <b>{len(added)}</b>", f"Skipped/failed: <b>{len(failed)}</b>"]
        if failed:
            lines += ["", "<b>Details</b>"] + [f"• {esc(name)} — {esc(reason)}" for name, reason in failed[:12]]
        await self.api.send(uid, "\n".join(lines), [[("My sessions", "list"), ("Add more", "add")]])

    async def _added(self, uid: int, result: dict, target: str, access: Access) -> None:
        self.flows.pop(uid, None)
        session = result.get("session") or result
        stored = self.store.session(int(session["id"]), uid) if session.get("id") is not None else None
        name = (stored or session).get("display_name") or session.get("label") or session.get("telegram_id") or "Telegram account"
        auto = session.get("auto_2fa")
        note = f"\nAuto-2FA: <b>{esc(str(auto).replace('_', ' ').title())}</b>" if auto else ""
        auto_logout = session.get("auto_logout")
        if auto_logout:
            logout_label = str(auto_logout).replace("terminated_", "Terminated ").replace("_", " ").title()
            note += f"\nAuto logout: <b>{esc(logout_label)}</b>"
        if target != "local": raise ValueError("Invalid destination.")
        keyboard = self._home_keyboard(access)
        if access.is_admin and stored and not stored["is_bot"]:
            keyboard = [[("Dimensionwork", f"dimensionwork_ask:{stored['id']}")], *keyboard]
        await self.api.send(uid, f"✅ <b>Session added</b>\n\n{esc(name)}\nStored in: <b>your private bot directory</b>{note}", keyboard)

    async def show_sessions(self, uid: int, message_id: int | None = None, page: int = 0, region: str = "all") -> None:
        rows = self.store.sessions(uid)
        selected_code = "+" + region if region.isdigit() else region
        selected = rows if region == "all" else [row for row in rows if calling_code(row.get("phone")) == selected_code]
        pages = max(1, (len(selected) + 9) // 10); page = min(max(0, page), pages - 1)
        visible = selected[page * 10:(page + 1) * 10]
        keyboard = []
        for row in visible:
            phone = str(row.get("phone") or "No phone")
            keyboard.append([(f"{'🤖' if row['is_bot'] else '👤'} {row['display_name'][:22]} · {phone}", f"s:{row['id']}")])
        nav = [("📱 Country / region", "sessionregions")]
        callback_region = region
        if page: nav.append(("‹ Previous", f"list:{callback_region}:{page-1}"))
        if page + 1 < pages: nav.append(("Next ›", f"list:{callback_region}:{page+1}"))
        keyboard.append(nav)
        if region != "all": keyboard.append([("Clear filter", "list:all:0")])
        if rows: keyboard.append([("🩺 Bulk health scan", "bulkhealth")])
        if len(rows) > 1: keyboard.append([("📦 Export multiple", "multiexport")])
        if rows: keyboard.append([("🗑 Bulk remove", "bulkremove")])
        keyboard += [[("➕ Add session", "add"), ("‹ Menu", "home")]]
        filter_text = "All countries" if region == "all" else f"{region_label(selected_code)} · {selected_code if selected_code != 'unknown' else 'No phone'}"
        text = "🗂 <b>My sessions</b>\n\n" + (f"Filter: <b>{esc(filter_text)}</b>\nShowing <b>{len(selected)}</b> of {len(rows)} account(s) · page {page + 1}/{pages}." if rows else "No sessions saved yet.")
        await self.api.send(uid, text, keyboard, edit_message_id=message_id)

    async def show_session_regions(self, uid: int, message_id: int | None = None) -> None:
        rows = self.store.sessions(uid); counts: dict[str, int] = {}
        for row in rows:
            code = calling_code(row.get("phone")); counts[code] = counts.get(code, 0) + 1
        keyboard = [[(f"All countries · {len(rows)}", "list:all:0")]]
        choices = []
        for code, count in sorted(counts.items(), key=lambda item: (item[0] == "unknown", region_label(item[0]))):
            suffix = "No phone" if code == "unknown" else code
            choices.append((f"{region_label(code)} · {suffix} · {count}", f"list:{code.lstrip('+') if code != 'unknown' else code}:0"))
        keyboard += [choices[index:index + 2] for index in range(0, len(choices), 2)]
        keyboard.append([("‹ Sessions", "list")])
        text = ("📱 <b>Filter sessions by country / region</b>\n\n"
                "Choose a calling-code region to open only its sessions. Counts update automatically from your private inventory."
                if rows else "📱 <b>Country / region filters</b>\n\nAdd a session before using filters.")
        await self.api.send(uid, text, keyboard, edit_message_id=message_id)

    async def bulk_health(self, uid: int, access: Access, message_id: int | None = None) -> None:
        rows = self.store.sessions(uid)
        if not rows: raise ValueError("No sessions are available to scan.")
        await self.api.send(uid, f"🩺 <b>Bulk health scan</b>\n\nChecking {len(rows)} session(s)…", [[("‹ Sessions", "list")]], edit_message_id=message_id)
        semaphore = asyncio.Semaphore(3)

        async def check(row: dict) -> dict:
            async with semaphore:
                try:
                    detail = await asyncio.wait_for(self.sessions.inspect(row), timeout=35)
                    twofa = "N/A" if row["is_bot"] else ("On" if getattr(detail.get("twofa"), "has_password", False) or getattr(detail.get("twofa"), "current_algo", None) else "Off")
                    return {"row": row, "ok": bool(detail["authorized"]), "twofa": twofa, "devices": len(detail["devices"])}
                except (SessionError, TimeoutError):
                    return {"row": row, "ok": False, "twofa": "—", "devices": 0}

        results = await asyncio.gather(*(check(row) for row in rows))
        active = sum(1 for item in results if item["ok"])
        lines = ["🩺 <b>Bulk health report</b>", "", f"Total: <b>{len(results)}</b> · Active: <b>{active}</b> · Issues: <b>{len(results) - active}</b>", ""]
        for item in results[:45]:
            row = item["row"]; phone = row.get("phone") or "No phone"
            lines.append(f"{'✅' if item['ok'] else '⚠️'} <b>{esc(preview(row['display_name'], 22))}</b> · <code>{esc(phone)}</code> · 2FA {item['twofa']} · {item['devices']} device(s)")
        if len(results) > 45: lines.append(f"\n…and {len(results) - 45} more session(s) were checked.")
        await self.api.send(uid, "\n".join(lines), [[("Scan again", "bulkhealth"), ("‹ Sessions", "list")]], edit_message_id=message_id)

    async def _device_monitor_loop(self) -> None:
        await asyncio.sleep(30)
        while self.running:
            for row in self.store.all_sessions():
                if not self.running: return
                uid = int(row["owner_id"])
                if row["is_bot"] or not self.store.access(uid).active or self.store.user_setting(uid, "device_alerts_enabled", "0") != "1":
                    continue
                try:
                    devices = await asyncio.wait_for(self.sessions.device_snapshot(row), timeout=35)
                    new_devices = self.store.sync_devices(int(row["id"]), devices)
                    for device in new_devices:
                        await self._send_new_device_alert(uid, row, device)
                except (SessionError, BotAPIError, TimeoutError):
                    logging.getLogger(__name__).warning("Device monitor skipped session %s", row["id"])
                except Exception:
                    logging.getLogger(__name__).exception("Device monitor failed for session %s", row["id"])
                await asyncio.sleep(0.2)
            await asyncio.sleep(180)

    async def _send_new_device_alert(self, uid: int, row: dict, device: dict) -> None:
        created = stamp(device.get("date_created")) if device.get("date_created") else "Unknown"
        active = stamp(device.get("date_active")) if device.get("date_active") else "Unknown"
        location = " · ".join(value for value in [device.get("country"), device.get("region")] if value and value != "Unknown") or "Unknown"
        text = ("⚠️ <b>New Telegram device detected</b>\n\n"
                f"Session: <b>{esc(row['display_name'])}</b>\nPhone: <code>{esc(row.get('phone') or '—')}</code>\n"
                f"Device: <b>{esc(device['device_model'])}</b>\nPlatform: {esc(device['platform'])} · {esc(device['system_version'])}\n"
                f"App: {esc(device['app_name'])} {esc(device['app_version'])}\n"
                f"Location: {esc(location)}\nIP address: <code>{esc(device['ip'])}</code>\n"
                f"Created: <b>{created}</b>\nLast active: <b>{active}</b>\nOfficial app: <b>{'Yes' if device.get('official') else 'No'}</b>")
        await self.api.send(uid, text, [[("Terminate this device", f"devrm:{row['id']}:{device['hash']}"),
                                         ("Logout all others", f"devallask:{row['id']}")],
                                        [("View devices", f"devices:{row['id']}")]])

    def _owned_session(self, uid: int, sid: int, access: Access) -> dict:
        # Admins may manage only their own local collection here; other users' secret files never appear in their panel.
        row = self.store.session(sid, uid)
        if not row: raise ValueError("Session not found.")
        return row

    async def show_session(self, uid: int, sid: int, access: Access, message_id: int | None = None) -> None:
        row = self._owned_session(uid, sid, access)
        text = (f"{'🤖' if row['is_bot'] else '👤'} <b>{esc(row['display_name'])}</b>\n\n"
                f"Telegram ID: <code>{row['telegram_id']}</code>\nUsername: {('@' + esc(row['username'])) if row['username'] else '—'}\n"
                f"Phone: {esc(row['phone']) or '—'}\nStatus: <b>{esc(row['status'].title())}</b>\nAdded: {stamp(row['created_at'])}\nSource: {esc(row['source_method'].replace('_', ' ').title())}")
        keyboard = [[("👤 Account Info", f"account:{sid}"), ("🩺 Health", f"health:{sid}")],
                    [("💬 Chats", f"chats:{sid}:all:0"), ("📤 Export", f"export:{sid}")]]
        if not row["is_bot"]: keyboard += [[("🧬 Clone Session", f"cloneask:{sid}")],
                                            [("✏️ Edit Account Details", f"profile:{sid}")],
                                            [("🔐 Manage 2FA", f"twofa:{sid}"), ("📱 Devices", f"devices:{sid}")],
                                             [("📆 Account Age", f"age:{sid}"), ("🚦 Check limits", f"limits:{sid}")],
                                             [("🔑 Get Login OTP", f"otp:{sid}")]]
        if access.is_admin and not row["is_bot"]:
            keyboard.append([("Dimensionwork", f"dimensionwork_ask:{sid}")])
            keyboard.append([("🧹 Clear chats", f"clear_chats_ask:{sid}")])
        keyboard += [[("🚪 Logout session", f"logoutask:{sid}"), ("🗑 Remove without logout", f"delask:{sid}")], [("‹ Sessions", "list")]]
        await self.api.send(uid, text, keyboard, edit_message_id=message_id)

    async def show_clear_chats_confirmation(self, uid: int, sid: int, access: Access,
                                            message_id: int) -> None:
        if not access.is_admin:
            raise ValueError("Owner access required.")
        row = self._owned_session(uid, sid, access)
        if row["is_bot"]:
            raise ValueError("Clear Chats requires a user session.")
        counts = await self.sessions.preview_clear_chats(row)
        text = (
            "⚠️ <b>Clear chats for this session?</b>\n\n"
            f"Other bots to block: <b>{counts['bots']}</b>\n"
            f"Groups to leave: <b>{counts['groups']}</b>\n"
            f"Channels to leave: <b>{counts['channels']}</b>\n"
            f"Private chats (including Saved Messages) to clear: <b>{counts['private_chats']}</b>\n"
            f"Dimensionwork chats to preserve: <b>{counts['protected']}</b>\n\n"
            "Private-chat history will be deleted for both sides where Telegram permits. "
            "Other members' group/channel messages cannot all be deleted; this action leaves those chats. "
            "The Dimensionwork bot, channel, group, and DM are excluded. This affects only the selected session."
        )
        keyboard = [[("⚠️ Confirm clear for this session", f"clear_chats_confirm:{sid}")],
                    [("Cancel", f"s:{sid}")]]
        await self.api.send(uid, text, keyboard, edit_message_id=message_id)

    async def run_clear_chats(self, uid: int, sid: int, access: Access,
                              message_id: int) -> None:
        if not access.is_admin:
            raise ValueError("Owner access required.")
        row = self._owned_session(uid, sid, access)
        if row["is_bot"]:
            raise ValueError("Clear Chats requires a user session.")
        await self.api.send(uid, "⏳ <b>Clearing chats for this session…</b>",
                            [[("‹ Session", f"s:{sid}")]], edit_message_id=message_id)
        try:
            result = await self.sessions.clear_chats(row)
        except SessionError as exc:
            await self.api.send(uid, f"⚠️ <b>Clear Chats stopped</b>\n\n{esc(exc)}",
                                [[("‹ Session", f"s:{sid}")]])
            return
        self.dialog_cache.pop((uid, sid), None)
        lines = [
            "🧹 <b>Clear Chats finished</b>",
            "",
            f"Bots blocked: <b>{result['blocked_bots']}</b>",
            f"Groups left: <b>{result['left_groups']}</b>",
            f"Channels left: <b>{result['left_channels']}</b>",
            f"Private chats cleared: <b>{result['cleared_private_chats']}</b>",
            f"Dimensionwork chats preserved: <b>{result['protected']}</b>",
        ]
        if result["failed"]:
            lines += ["", f"Could not complete: <b>{len(result['failed'])}</b>"]
            lines += [f"• {esc(item)}" for item in result["failed"][:10]]
            if len(result["failed"]) > 10:
                lines.append(f"• …and {len(result['failed']) - 10} more")
        lines += ["", "Group/channel members' messages are not erased by leaving."]
        await self.api.send(uid, "\n".join(lines), [[("‹ Session", f"s:{sid}")]])

    async def show_dimensionwork_confirmation(self, uid: int, sid: int, access: Access,
                                              message_id: int) -> None:
        if not access.is_admin:
            raise ValueError("Owner access required.")
        row = self._owned_session(uid, sid, access)
        if row["is_bot"]:
            raise ValueError("Dimensionwork actions require a user session.")
        text = (
            "⚠️ <b>Run Dimensionwork for this session?</b>\n\n"
            "Only this selected session will:\n"
            "• Join @id_seller_official\n"
            "• Join the configured Dimensionwork group\n"
            "• DM @bmw_huuu: <code>hy sir Hello</code>\n"
            "• Change its Telegram profile first name and local session name to <code>dimensionwork</code>\n"
            "• Send <code>/start</code> to @Id_seller_dimension_robot, then clear only that bot's private chat history\n\n"
            "It will not leave or block the bot. Clearing history is local to this session; future bot messages can still arrive."
        )
        keyboard = [[("Confirm and run", f"dimensionwork_run:{sid}")],
                    [("Cancel", f"s:{sid}")]]
        await self.api.send(uid, text, keyboard, edit_message_id=message_id)

    async def run_dimensionwork(self, uid: int, sid: int, access: Access,
                               message_id: int) -> None:
        if not access.is_admin:
            raise ValueError("Owner access required.")
        row = self._owned_session(uid, sid, access)
        if row["is_bot"]:
            raise ValueError("Dimensionwork actions require a user session.")
        await self.api.send(uid, "⏳ <b>Running Dimensionwork for this session…</b>",
                            [[("‹ Session", f"s:{sid}")]], edit_message_id=message_id)
        try:
            await self.sessions.dimensionwork(row)
        except SessionError as exc:
            await self.api.send(
                uid,
                f"⚠️ <b>Dimensionwork stopped</b>\n\n{esc(exc)}\n\n"
                "Earlier steps may already have completed; check before retrying.",
                [[("‹ Session", f"s:{sid}")]],
            )
            return
        self.dialog_cache.pop((uid, sid), None)
        await self.api.send(
            uid,
            "✅ <b>Dimensionwork complete</b>\n\n"
            "Channel and group joined, DM sent, Telegram profile and local session names updated, "
            "and the target bot's chat history cleared for this session. No leave or block action was performed.",
            [[("‹ Session", f"s:{sid}")]],
        )

    async def health(self, uid: int, sid: int, access: Access) -> None:
        row = self._owned_session(uid, sid, access); detail = await self.sessions.inspect(row)
        state = detail.get("twofa")
        twofa = "Not applicable" if row["is_bot"] else ("Enabled" if getattr(state, "has_password", False) or getattr(state, "current_algo", None) else "Disabled")
        await self.api.send(uid, f"🩺 <b>Live session check</b>\n\nAuthorization: <b>{'Active' if detail['authorized'] else 'Expired'}</b>\n2FA: <b>{twofa}</b>\nOther devices: <b>{len(detail['devices'])}</b>\nChecked: just now", [[("Back", f"s:{sid}")]])

    async def show_twofa(self, uid: int, sid: int, access: Access, message_id: int | None = None) -> None:
        row = self._owned_session(uid, sid, access)
        state = await self.sessions.twofa_status(row)
        enabled = state["enabled"]
        text = ("🔐 <b>Manage 2FA</b>\n\n"
                f"Status: <b>{'Enabled' if enabled else 'Disabled'}</b>\n"
                f"Hint: <code>{esc(state['hint'] or '—')}</code>\n"
                f"Recovery email: <b>{'Configured' if state['recovery'] else 'Not configured'}</b>\n\n"
                + ("Changing or removing enabled 2FA requires the current password." if enabled else "Set a password and, optionally, a hint."))
        keys = [[("Change 2FA", f"twofachange:{sid}"), ("Remove 2FA", f"twofaremove:{sid}")]] if enabled else [[("Set 2FA", f"twofaset:{sid}")]]
        keys.append([("‹ Back", f"s:{sid}")])
        await self.api.send(uid, text, keys, edit_message_id=message_id)

    async def show_account(self, uid: int, sid: int, access: Access, message_id: int | None = None) -> None:
        row = self._owned_session(uid, sid, access); data = await self.sessions.account_snapshot(row)
        me, counts, password = data["me"], data["counts"], data["password"]
        phone = str(getattr(me, "phone", None) or row.get("phone") or "")
        if phone and not phone.startswith("+"): phone = "+" + phone
        name = " ".join(filter(None, [getattr(me, "first_name", None), getattr(me, "last_name", None)])).strip() or row["display_name"]
        twofa = "Not applicable" if row["is_bot"] else ("Enabled" if getattr(password, "has_password", False) or getattr(password, "current_algo", None) else "Disabled")
        text = (f"👤 <b>{esc(name)}</b>\n\nTelegram ID: <code>{row['telegram_id']}</code>\nPhone: <code>{esc(phone or '—')}</code>\n"
                f"Username: {('@' + esc(getattr(me, 'username', None))) if getattr(me, 'username', None) else '—'}\nDC: <b>{esc(data['dc_id'])}</b> · Premium: <b>{'Yes' if getattr(me, 'premium', False) else 'No'}</b>\n"
                f"2FA: <b>{twofa}</b>\n\n<b>Chats</b>\nTotal: <b>{counts['total']}</b> · Users: {counts['users']} · Bots: {counts['bots']}\n"
                f"Groups: <b>{counts['groups']}</b> · Channels: <b>{counts['channels']}</b>\nAdmin in: <b>{counts['admin']}</b> · Owner of: <b>{counts['owner']}</b>")
        keys = [[("💬 Open chats", f"chats:{sid}:all:0"), ("‹ Back", f"s:{sid}")]]
        await self.api.send(uid, text, keys, edit_message_id=message_id)

    async def show_profile_editor(self, uid: int, sid: int, access: Access, message_id: int | None = None) -> None:
        row = self._owned_session(uid, sid, access)
        if row["is_bot"]: raise ValueError("Account-detail editing is currently available for user sessions only.")
        profile = await self.sessions.profile_snapshot(row)
        birthday = profile["birthday"]
        dob = (f"{birthday['day']:02d}-{birthday['month']:02d}-{birthday['year']}" if birthday and birthday.get("year") else
               f"{birthday['day']:02d}-{birthday['month']:02d}" if birthday else "—")
        text = ("✏️ <b>Edit Account Details</b>\n\n"
                f"Name: <b>{esc(' '.join(filter(None, [profile['first_name'], profile['last_name']])) or '—')}</b>\n"
                f"Username: {('@' + esc(profile['username'])) if profile['username'] else '—'}\n"
                f"Bio: {esc(preview(profile['bio'], 500) or '—')}\n"
                f"Date of birth: <b>{esc(dob)}</b>\n"
                f"Profile photo: <b>{'Set' if profile['has_photo'] else 'Not set'}</b>")
        keys = [[("Edit full name", f"profileedit:{sid}:name"), ("Edit username", f"profileedit:{sid}:username")],
                [("Edit bio", f"profileedit:{sid}:bio"), ("Edit DOB", f"profileedit:{sid}:birthday")],
                [("Change profile photo", f"profileedit:{sid}:photo")]]
        if profile["has_photo"]: keys.append([("🗑 Remove profile photo", f"profileremovephoto:{sid}")])
        keys.append([("‹ Session", f"s:{sid}")])
        await self.api.send(uid, text, keys, edit_message_id=message_id)

    async def show_age(self, uid: int, sid: int, access: Access, message_id: int | None = None) -> None:
        row = self._owned_session(uid, sid, access)
        await self.api.send(uid, "📆 <b>Checking account age…</b>\n\nWaiting for the age information service.", [[("‹ Back", f"s:{sid}")]], edit_message_id=message_id)
        result = await self.sessions.age_info(row)
        await self.api.send(uid, f"📆 <b>Account Age</b>\n\n<pre>{esc(result[:3200])}</pre>", [[("Refresh", f"age:{sid}"), ("‹ Back", f"s:{sid}")]], edit_message_id=message_id)

    async def show_limits(self, uid: int, sid: int, access: Access, message_id: int | None = None) -> None:
        row = self._owned_session(uid, sid, access)
        await self.api.send(uid, "🚦 <b>Checking Telegram limits…</b>\n\nWaiting for @SpamBot.", [[("‹ Back", f"s:{sid}")]], edit_message_id=message_id)
        result = await self.sessions.limit_info(row)
        await self.api.send(uid, f"🚦 <b>Telegram limits</b>\n\n{esc(result[:3300])}", [[("Check again", f"limits:{sid}"), ("‹ Back", f"s:{sid}")]])

    async def show_service_messages(self, uid: int, sid: int, access: Access, message_id: int | None = None) -> None:
        row = self._owned_session(uid, sid, access); messages = await self.sessions.service_messages(row, limit=20)
        lines = ["🔑 <b>Get Login OTP</b>", "", "Latest message from Telegram service account 777000."]
        if messages:
            pattern = re.compile(r"(?i)(?:login\s+code|code)[^0-9]{0,24}([0-9]{5,8})(?![0-9])")
            item = next((entry for entry in messages if pattern.search(str(entry["text"]))), messages[0])
            body = str(item["text"])
            match = pattern.search(body) or re.search(r"(?<![0-9])([0-9]{5,8})(?![0-9])", body)
            otp = match.group(1) if match else "Not detected"
            date = datetime_ist(item["date"]) if item.get("date") else "—"
            lines += ["", f"OTP: <code>{esc(otp)}</code>", f"Received: <b>{date}</b>", "", "<b>Latest OTP message</b>", f"<blockquote>{esc(preview(body, 3000))}</blockquote>"]
        else:
            lines += ["", "No Telegram service message was found."]
        await self.api.send(uid, "\n".join(lines), [[("Refresh", f"otp:{sid}"), ("‹ Back", f"s:{sid}")]], edit_message_id=message_id)

    async def show_chats(self, uid: int, sid: int, kind: str, page: int, access: Access, message_id: int | None = None) -> None:
        row = self._owned_session(uid, sid, access); key = (uid, sid); cached = self.dialog_cache.get(key)
        if not cached or time.monotonic() - cached[0] > 60:
            dialogs = await self.sessions.dialogs(row); self.dialog_cache[key] = (time.monotonic(), dialogs)
        else: dialogs = cached[1]
        counts = {name: 0 for name in ("all", "group", "channel", "user", "bot", "admin", "owner")}
        for item in dialogs:
            counts["all"] += 1
            if item["kind"] in counts: counts[item["kind"]] += 1
            if item["admin"]: counts["admin"] += 1
            if item["owner"]: counts["owner"] += 1
        if kind == "admin": filtered = [item for item in dialogs if item["admin"]]
        elif kind == "owner": filtered = [item for item in dialogs if item["owner"]]
        elif kind == "all": filtered = dialogs
        else: filtered = [item for item in dialogs if item["kind"] == kind]
        pages = max(1, (len(filtered) + 9) // 10); page = min(max(0, page), pages - 1); visible = filtered[page * 10:(page + 1) * 10]
        keyboard = []
        for item in visible:
            icon = {"group": "👥", "channel": "📣", "user": "👤", "bot": "🤖"}.get(item["kind"], "💬")
            badge = " 👑" if item["owner"] else " 🛡" if item["admin"] else ""
            unread = f" · {item['unread']}" if item["unread"] else ""
            keyboard.append([(f"{icon} {item['title'][:23]}{badge}{unread}", f"chat:{sid}:{item['id']}")])
        keyboard += [[(f"All {counts['all']}", f"chats:{sid}:all:0"), (f"Users {counts['user']}", f"chats:{sid}:user:0"), (f"Bots {counts['bot']}", f"chats:{sid}:bot:0")],
                     [(f"Groups {counts['group']}", f"chats:{sid}:group:0"), (f"Channels {counts['channel']}", f"chats:{sid}:channel:0")],
                     [(f"Admin {counts['admin']}", f"chats:{sid}:admin:0"), (f"Owner {counts['owner']}", f"chats:{sid}:owner:0")]]
        nav = []
        if page: nav.append(("‹ Previous", f"chats:{sid}:{kind}:{page-1}"))
        if page + 1 < pages: nav.append(("Next ›", f"chats:{sid}:{kind}:{page+1}"))
        if nav: keyboard.append(nav)
        keyboard += [[("✉️ Start chat", f"startchat:{sid}"), ("🔗 Join chat", f"joinchat:{sid}")],
                     [("➕ Create group", f"create:{sid}:group"), ("➕ Create channel", f"create:{sid}:channel")],
                     [("‹ Session", f"s:{sid}")]]
        await self.api.send(uid, f"💬 <b>Chats · {esc(kind.title())}</b>\n\nShowing <b>{len(filtered)}</b> · page {page+1}/{pages}. Cached for 60 seconds.", keyboard, edit_message_id=message_id)

    async def show_chat(self, uid: int, sid: int, dialog_id: int, access: Access, message_id: int | None = None) -> None:
        row = self._owned_session(uid, sid, access); entity, messages = await self.sessions.history(row, dialog_id, 10)
        title = getattr(entity, "title", None) or getattr(entity, "first_name", None) or getattr(entity, "username", None) or str(dialog_id)
        kind = "channel" if bool(getattr(entity, "broadcast", False)) else "group" if bool(getattr(entity, "megagroup", False)) or entity.__class__.__name__ in {"Chat", "ChatForbidden"} else "bot" if bool(getattr(entity, "bot", False)) else "user"
        kind_icon = {"group": "👥", "channel": "📣", "user": "👤", "bot": "🤖"}[kind]
        username = str(getattr(entity, "username", None) or "")
        identity = f"@{esc(username)} · " if username else ""
        lines = [f"{kind_icon} <b>{esc(title)}</b>", f"{identity}<code>{dialog_id}</code> · <i>{kind.title()}</i>", "", "<b>Conversation</b> · latest 10 · oldest → newest"]
        for item in reversed(messages):
            direction = "OUTGOING" if item["out"] else "INCOMING"
            value = item.get("date")
            if value and value.tzinfo is None: value = value.replace(tzinfo=UTC)
            date = value.astimezone(IST).strftime("%d %b · %I:%M %p IST") if value else "Time unavailable"
            context = []
            if item.get("reply_to"): context.append(f"reply to #{item['reply_to']}")
            if item.get("edited"): context.append("edited")
            context_text = " · " + " · ".join(context) if context else ""
            lines.append(f"<blockquote><b><code>#{item['id']}</code> · {direction} · {esc(item['sender'])}</b>\n{esc(preview(item['text']))}\n<i>{date}{esc(context_text)}</i></blockquote>")
        keyboard = []
        reply_buttons = [(f"↩️ Reply #{item['id']}", f"replyto:{sid}:{dialog_id}:{item['id']}") for item in messages]
        keyboard += [reply_buttons[index:index + 2] for index in range(0, len(reply_buttons), 2)]
        for item in [entry for entry in messages if entry["out"]][:2]:
            keyboard.append([(f"✏️ Edit #{item['id']}", f"editmsg:{sid}:{dialog_id}:{item['id']}"), (f"🗑 Delete #{item['id']}", f"delmsgask:{sid}:{dialog_id}:{item['id']}")])
        keyboard.append([("✉️ Send message", f"sendto:{sid}:{dialog_id}"), ("Refresh", f"chat:{sid}:{dialog_id}")])
        utility = [("Mark read", f"readchat:{sid}:{dialog_id}")]
        if messages: utility.insert(0, ("📌 Pin latest", f"pinmsg:{sid}:{dialog_id}:{messages[0]['id']}"))
        keyboard.append(utility)
        if kind in {"group", "channel"}: keyboard.append([("🚪 Leave chat", f"leaveask:{sid}:{dialog_id}"), ("‹ Chats", f"chats:{sid}:all:0")])
        else: keyboard.append([("‹ Chats", f"chats:{sid}:all:0")])
        await self.api.send(uid, "\n".join(lines), keyboard, edit_message_id=message_id)

    async def logout_local(self, uid: int, sid: int, access: Access) -> None:
        row = self._owned_session(uid, sid, access); path = self.sessions.path_for(row)
        await self.sessions.logout(row); path.unlink(missing_ok=True); self.store.delete_session(sid); self.dialog_cache.pop((uid, sid), None)
        await self.api.send(uid, "✅ Telegram authorization logged out and local session removed.", [[("‹ My sessions", "list")]])

    async def export(self, uid: int, sid: int, access: Access) -> None:
        row = self._owned_session(uid, sid, access); path = self.sessions.path_for(row)
        await self.api.multipart("sendDocument", {"chat_id": str(uid), "caption": "Keep this authorization file private. Anyone with it may access the account."}, "document", path, path.name)

    async def show_multi_export(self, uid: int, access: Access, message_id: int | None = None) -> None:
        rows = self.store.sessions(uid)
        if len(rows) < 2: raise ValueError("At least two sessions are required for a ZIP export.")
        flow = self.flows.get(uid)
        selected = set(flow.data.get("selected", [])) if flow and flow.stage == "multi_select" else set()
        self.flows[uid] = Flow("multi_select", {"selected": sorted(selected)})
        keyboard = [[(f"{'✅' if row['id'] in selected else '○'} {row['display_name'][:28]}", f"multitoggle:{row['id']}")] for row in rows[:40]]
        keyboard += [[(f"📦 Continue ({len(selected)})", "multinext")], [("Cancel", "cancel")]]
        await self.api.send(uid, "📦 <b>Multiple session export</b>\n\nSelect the sessions to include in the ZIP archive.", keyboard, edit_message_id=message_id)

    async def show_bulk_remove(self, uid: int, access: Access, message_id: int | None = None,
                               page: int = 0) -> None:
        rows = self.store.sessions(uid)
        if not rows:
            raise ValueError("No sessions are available to remove.")
        flow = self.flows.get(uid)
        selected = set(flow.data.get("selected", [])) if flow and flow.stage == "bulk_remove_select" else set()
        page_size = 40
        pages = max(1, (len(rows) + page_size - 1) // page_size)
        page = min(max(0, page), pages - 1)
        self.flows[uid] = Flow("bulk_remove_select", {"selected": sorted(selected), "page": page})
        visible = rows[page * page_size:(page + 1) * page_size]
        keyboard = [[(f"{'✅' if row['id'] in selected else '○'} {row['display_name'][:28]}",
                     f"bulkremove_toggle:{row['id']}")] for row in visible]
        navigation = []
        if page: navigation.append(("‹ Previous", f"bulkremove_page:{page - 1}"))
        if page + 1 < pages: navigation.append(("Next ›", f"bulkremove_page:{page + 1}"))
        if navigation: keyboard.append(navigation)
        keyboard += [[(f"Review selected ({len(selected)})", "bulkremove_review")],
                     [("Cancel", "bulkremove_cancel")]]
        await self.api.send(
            uid,
            f"🗑 <b>Bulk remove sessions</b>\n\nSelect sessions to remove from this bot. "
            f"Page {page + 1}/{pages} · {len(rows)} total.\n\n"
            "This permanently deletes selected local session files and database entries, "
            "but does not log the Telegram accounts out.",
            keyboard,
            edit_message_id=message_id,
        )

    async def toggle_bulk_remove(self, uid: int, sid: int, access: Access,
                                 message_id: int) -> None:
        flow = self.flows.get(uid)
        if not flow or flow.stage != "bulk_remove_select":
            flow = Flow("bulk_remove_select", {"selected": [], "page": 0})
            self.flows[uid] = flow
        self._owned_session(uid, sid, access)
        selected = set(flow.data.get("selected", []))
        if sid in selected: selected.remove(sid)
        else: selected.add(sid)
        flow.data["selected"] = sorted(selected)
        flow.touched = time.monotonic()
        await self.show_bulk_remove(uid, access, message_id, int(flow.data.get("page", 0)))

    async def review_bulk_remove(self, uid: int, access: Access, message_id: int) -> None:
        flow = self.flows.get(uid)
        if not flow or flow.stage != "bulk_remove_select" or not flow.data.get("selected"):
            raise ValueError("Select at least one session to remove.")
        rows = [self._owned_session(uid, int(sid), access) for sid in flow.data["selected"]]
        flow.stage = "bulk_remove_confirm"
        flow.touched = time.monotonic()
        names = [f"• {esc(row['display_name'])}" for row in rows[:15]]
        if len(rows) > 15: names.append(f"• …and {len(rows) - 15} more")
        text = ("⚠️ <b>Confirm bulk removal</b>\n\n"
                f"Remove <b>{len(rows)}</b> session(s) from this bot?\n"
                "Their local files and database entries will be deleted. Telegram authorizations "
                "will remain active.\n\n" + "\n".join(names))
        keyboard = [[("🗑 Yes, remove selected", "bulkremove_confirm")],
                    [("Cancel", "bulkremove_cancel")]]
        await self.api.send(uid, text, keyboard, edit_message_id=message_id)

    async def bulk_remove_selected(self, uid: int, access: Access) -> None:
        flow = self.flows.get(uid)
        if not flow or flow.stage != "bulk_remove_confirm" or not flow.data.get("selected"):
            raise ValueError("The bulk removal selection expired.")
        removed = 0
        failed: list[str] = []
        for value in flow.data["selected"]:
            sid = int(value)
            try:
                row = self._owned_session(uid, sid, access)
                self.sessions.remove_local_session(row)
                self.dialog_cache.pop((uid, sid), None)
                removed += 1
            except (SessionError, ValueError) as exc:
                failed.append(f"• Session {sid}: {esc(exc)}")
        self.flows.pop(uid, None)
        lines = ["🗑 <b>Bulk removal complete</b>", "", f"Removed: <b>{removed}</b>"]
        if failed:
            lines += [f"Could not remove: <b>{len(failed)}</b>", *failed[:10]]
            if len(failed) > 10: lines.append(f"• …and {len(failed) - 10} more")
        lines += ["", "Telegram authorizations were not logged out."]
        await self.api.send(uid, "\n".join(lines), [[("My sessions", "list"), ("‹ Menu", "home")]])

    async def toggle_multi_export(self, uid: int, sid: int, access: Access, message_id: int) -> None:
        flow = self.flows.get(uid)
        if not flow or flow.stage != "multi_select": flow = Flow("multi_select", {"selected": []}); self.flows[uid] = flow
        self._owned_session(uid, sid, access)
        selected = set(flow.data.get("selected", []))
        if sid in selected: selected.remove(sid)
        else: selected.add(sid)
        flow.data["selected"] = sorted(selected); flow.touched = time.monotonic()
        await self.show_multi_export(uid, access, message_id)

    async def export_multiple(self, uid: int, requested_name: str, access: Access) -> None:
        flow = self.flows.get(uid)
        if not flow or flow.stage != "zip_name": raise ValueError("The export selection expired.")
        selected = [int(value) for value in flow.data.get("selected", [])]
        safe = re.sub(r"[^A-Za-z0-9_. -]", "_", requested_name.strip()).strip(" .")[:80]
        if not safe: raise ValueError("Enter a valid ZIP filename.")
        if not safe.lower().endswith(".zip"): safe += ".zip"
        archive = self.sessions.user_dir(uid) / f".export-{uuid.uuid4().hex}.zip"
        try:
            with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as bundle:
                for sid in selected:
                    row = self._owned_session(uid, sid, access); path = self.sessions.path_for(row)
                    bundle.write(path, arcname=path.name)
            archive.chmod(0o600)
            if archive.stat().st_size > 49 * 1024 * 1024:
                raise ValueError("The ZIP exceeds 49 MB. Select fewer sessions.")
            await self.api.multipart("sendDocument", {"chat_id": str(uid), "caption": f"Private session archive · {len(selected)} files"}, "document", archive, safe)
        finally:
            archive.unlink(missing_ok=True)
        self.flows.pop(uid, None)
        await self.api.send(uid, "✅ Multiple-session ZIP exported successfully.", [[("My sessions", "list")]])

    async def show_devices(self, uid: int, sid: int, access: Access, message_id: int | None = None) -> None:
        row = self._owned_session(uid, sid, access); detail = await self.sessions.inspect(row)
        devices = detail["devices"]
        lines, keyboard = ["📱 <b>Authorized devices</b>", ""] , []
        for device in devices[:15]:
            current = bool(getattr(device, "current", False)); name = getattr(device, "device_model", None) or getattr(device, "app_name", None) or "Unknown device"
            lines.append(f"{'●' if current else '○'} <b>{esc(name)}</b> · {esc(getattr(device, 'country', None) or 'Unknown location')}")
            if not current: keyboard.append([(f"Terminate {str(name)[:24]}", f"devrm:{sid}:{int(device.hash)}")])
        if any(not bool(getattr(device, "current", False)) for device in devices):
            keyboard.append([("🚪 Logout all other devices", f"devallask:{sid}")])
        keyboard.append([("‹ Back", f"s:{sid}")]); await self.api.send(uid, "\n".join(lines), keyboard, edit_message_id=message_id)

    async def remove_device(self, uid: int, sid: int, auth_hash: int, access: Access) -> None:
        row = self._owned_session(uid, sid, access); await self.sessions.terminate_device(row, auth_hash)
        await self.api.send(uid, "✅ Device authorization terminated.", [[("Refresh devices", f"devices:{sid}")]])

    async def delete_local(self, uid: int, sid: int, access: Access) -> None:
        row = self._owned_session(uid, sid, access)
        self.sessions.remove_local_session(row)
        await self.api.send(uid, "✅ Session file and metadata deleted.", [[("My sessions", "list")]])

    async def show_subscription(self, uid: int, access: Access, message_id: int | None = None) -> None:
        row = self.store.user_info(uid) or {}
        if access.is_admin:
            status, expiry = "Administrator", "Lifetime"
        else:
            status, expiry = ("Active" if access.active else "Inactive"), stamp(access.expires_at)
        joined = await self._is_channel_member(uid)
        text = ("⌛ <b>Subscription</b>\n\n"
                f"User ID: <code>{uid}</code>\n"
                f"Status: <b>{status}</b>\n"
                f"Valid until: <b>{expiry}</b>\n"
                f"Member since: <b>{stamp(row.get('created_at')) if row.get('created_at') else '—'}</b>\n"
                f"Updates channel: <b>{'Joined' if joined else 'Not joined'}</b>")
        await self.api.send(uid, text, [[ ("‹ Menu", "home")]], edit_message_id=message_id)

    async def show_automation(self, uid: int, message_id: int | None = None) -> None:
        twofa_enabled = self.store.user_setting(uid, "auto_2fa_enabled", "0") == "1"
        configured = bool(self.store.user_setting(uid, "auto_2fa_password"))
        hint = self.store.user_setting(uid, "auto_2fa_hint")
        logout_enabled = self.store.user_setting(uid, "auto_logout_enabled", "0") == "1"
        device_alerts = self.store.user_setting(uid, "device_alerts_enabled", "0") == "1"
        dimensionwork_enabled = self.store.user_setting(uid, "dimensionwork_enabled", "0") == "1"
        text = ("🔐 <b>Session Automation</b>\n\n"
                f"Auto-2FA: <b>{'Enabled' if twofa_enabled else 'Disabled'}</b>\n"
                f"Password: <b>{'Configured' if configured else 'Not configured'}</b>\n"
                f"Hint: <code>{esc(hint or '—')}</code>\n\n"
                f"Auto logout other devices: <b>{'Enabled' if logout_enabled else 'Disabled'}</b>\n"
                f"New-device alerts: <b>{'Enabled' if device_alerts else 'Disabled'}</b>\n"
                f"Dimensionwork name mode: <b>{'Enabled' if dimensionwork_enabled else 'Disabled'}</b>\n\n"
                "Dimensionwork only changes local display names. It does not message accounts or join chats.")
        keys = [[("Disable Auto-2FA" if twofa_enabled else "Enable Auto-2FA", "autouser:twofa_toggle"),
                 ("Set 2FA password", "autouser:twofa_set")],
                [("Disable Auto Logout" if logout_enabled else "Enable Auto Logout", "autouser:logout_toggle")],
                [("Disable Device Alerts" if device_alerts else "Enable Device Alerts", "autouser:device_alerts_toggle")],
                [("Disable name mode" if dimensionwork_enabled else "Enable name mode", "autouser:dimensionwork_toggle")],
                [("‹ Menu", "home")]]
        await self.api.send(uid, text, keys, edit_message_id=message_id)

    async def user_automation_action(self, uid: int, action: str, message_id: int) -> None:
        if action == "twofa_toggle":
            current = self.store.user_setting(uid, "auto_2fa_enabled", "0") == "1"
            if not current and not self.store.user_setting(uid, "auto_2fa_password"):
                raise ValueError("Set your Auto-2FA password before enabling it.")
            self.store.set_user_setting(uid, "auto_2fa_enabled", "0" if current else "1")
            await self.show_automation(uid, message_id); return
        if action == "twofa_set":
            self.flows[uid] = Flow("user_auto_password")
            await self.api.send(uid, "🔐 <b>Configure Auto-2FA</b>\n\nSend your default 2FA password (1–256 characters).", [[("Cancel", "cancel")]]); return
        if action == "logout_toggle":
            current = self.store.user_setting(uid, "auto_logout_enabled", "0") == "1"
            self.store.set_user_setting(uid, "auto_logout_enabled", "0" if current else "1")
            await self.show_automation(uid, message_id); return
        if action == "device_alerts_toggle":
            current = self.store.user_setting(uid, "device_alerts_enabled", "0") == "1"
            if not current:
                await self._prime_device_baseline(uid)
            self.store.set_user_setting(uid, "device_alerts_enabled", "0" if current else "1")
            await self.show_automation(uid, message_id); return
        if action == "dimensionwork_toggle":
            current = self.store.user_setting(uid, "dimensionwork_enabled", "0") == "1"
            self.store.set_dimensionwork_enabled(uid, not current)
            await self.show_automation(uid, message_id); return
        raise ValueError("Unknown automation action.")

    async def _prime_device_baseline(self, uid: int) -> None:
        for row in self.store.sessions(uid):
            if row["is_bot"]: continue
            try:
                devices = await asyncio.wait_for(self.sessions.device_snapshot(row), timeout=35)
                self.store.sync_devices(int(row["id"]), devices)
            except (SessionError, TimeoutError):
                logging.getLogger(__name__).warning("Could not baseline session %s while enabling device alerts", row["id"])

    async def show_security(self, uid: int, message_id: int | None = None) -> None:
        await self.api.send(uid, "🛡 <b>Security centre</b>\n\n• Session files are private and stored with restricted permissions.\n• Your uploaded files and input messages remain visible in this private bot chat. Delete sensitive messages manually when you no longer need them.\n• Exported files grant account access—never forward them.\n• Use Live Check to verify authorization and Devices to remove unfamiliar logins.", [[("My sessions", "list"), ("‹ Menu", "home")]], edit_message_id=message_id)

    async def show_help(self, uid: int, access: Access, message_id: int | None = None) -> None:
        text = ("❓ <b>Session Manager by Dimension · Quick Help</b>\n\n"
                "<b>Adding sessions</b>\n"
                "Phone + OTP, QR login, Telethon/Pyrogram files or strings, bot tokens, and multi-session ZIP imports.\n\n"
                "<b>Session management</b>\n"
                "Check health, account information, account age, 2FA, Telegram limits, authorized devices and login OTP messages.\n\n"
                "<b>Clone Session</b>\n"
                "Open a user session and tap Clone Session → Clone &amp; create new. Telegram authorizes a fresh device without repeating phone/OTP; enter your current 2FA password only if Telegram asks. The new .session file is sent to this private chat. Add it to the bot, or log out the old authorization (the new one is added first and verified).\n\n"
                "<b>Chats and profile</b>\n"
                "Browse conversations, send/reply/edit messages, manage groups and channels, and update supported account-profile fields.\n\n"
                "<b>Automation and exports</b>\n"
                "Configure personal Auto-2FA, Auto Logout and opt-in new-device alerts. Export individual sessions or selected sessions as ZIP.\n\n"
                "A detailed Markdown guide is attached below.\n"
                "Contact the bot administrator for support.")
        await self.api.send(uid, text, [[ ("‹ Menu", "home")]], edit_message_id=message_id)
        docs = self.config.root / "USER_GUIDE.md"
        if docs.is_file():
            await self.api.multipart("sendDocument", {"chat_id": str(uid), "caption": "Session Manager by Dimension · Complete user guide and feature reference"}, "document", docs, "Session-Manager-by-Dimension-Guide.md")

    async def show_admin(self, uid: int, message_id: int | None = None) -> None:
        stats = self.store.stats()
        await self.api.send(uid, f"⚙️ <b>Admin panel</b>\n\nActive users: <b>{stats['users']}</b>\nLocal sessions: <b>{stats['sessions']}</b>", [[("➕ Grant access", "admin:grant"), ("➖ Revoke access", "admin:revoke")], [("👥 Users", "admin:users"), ("📣 Broadcast", "admin:broadcast")], [("‹ Menu", "home")]], edit_message_id=message_id)

    async def admin_action(self, uid: int, action: str, message_id: int) -> None:
        if action == "grant":
            self.flows[uid] = Flow("admin_grant"); await self.api.send(uid, "Send: <code>USER_ID DURATION</code>\n\nExamples: <code>123456789 7d</code>, <code>123456789 12h</code>, or <code>123456789 lifetime</code>.", [[("Cancel", "cancel")]]); return
        if action == "revoke":
            self.flows[uid] = Flow("admin_revoke"); await self.api.send(uid, "Send the Telegram user ID to revoke.", [[("Cancel", "cancel")]]); return
        if action == "broadcast":
            self.flows[uid] = Flow("broadcast"); await self.api.send(uid, "Send the broadcast text. It will be delivered to every currently active user.", [[("Cancel", "cancel")]]); return
        if action == "users":
            rows = self.store.users(); now = int(time.time()); lines = ["👥 <b>Bot users</b>", ""]
            for row in rows[:80]:
                state = "Admin" if row["is_admin"] else ("Active" if row["enabled"] and (row["expires_at"] is None or row["expires_at"] > now) else "Inactive")
                label = "@" + row["username"] if row.get("username") else str(row["user_id"])
                lines.append(f"• {esc(label)} · <b>{state}</b> · {stamp(row['expires_at'])}")
            await self.api.send(uid, "\n".join(lines), [[("‹ Admin", "admin")]], edit_message_id=message_id); return
        if action in {"auto", "autotoggle", "autoset"}:
            await self.show_automation(uid, message_id); return

    @staticmethod
    def _duration(raw: str) -> int | None:
        if raw.lower() in {"lifetime", "forever", "permanent"}: return None
        match = re.fullmatch(r"([1-9][0-9]{0,4})([mhdw])", raw.lower())
        if not match: raise ValueError("Duration must look like 12h, 7d, 4w, or lifetime.")
        seconds = {"m": 60, "h": 3600, "d": 86400, "w": 604800}[match.group(2)]
        return int(time.time()) + int(match.group(1)) * seconds

    async def _grant_from_text(self, uid: int, text: str) -> None:
        parts = text.split()
        if len(parts) != 2 or not parts[0].isdigit(): raise ValueError("Use: USER_ID DURATION")
        target, expiry = int(parts[0]), self._duration(parts[1]); self.store.grant(target, expiry, uid); self.flows.pop(uid, None)
        with contextlib.suppress(Exception): await self.api.send(target, f"✅ <b>Access granted</b>\n\nYou can now use this session manager.\nValid until: <b>{stamp(expiry)}</b>\n\nSend /start to begin.")
        await self.api.send(uid, f"✅ Access granted to <code>{target}</code> until <b>{stamp(expiry)}</b>.", [[("Admin panel", "admin")]])

    async def _revoke_from_text(self, uid: int, text: str) -> None:
        if not text.isdigit(): raise ValueError("Send a numeric Telegram user ID.")
        target = int(text); self.store.revoke(target, uid); self.flows.pop(uid, None)
        with contextlib.suppress(Exception): await self.api.send(target, f"🔒 <b>Access ended</b>\n\nYour access to this session manager has been removed. Contact the bot administrator if you need assistance.")
        await self.api.send(uid, f"✅ Access revoked for <code>{target}</code>.", [[("Admin panel", "admin")]])

    async def _broadcast(self, uid: int, text: str) -> None:
        if not text or len(text) > 3500: raise ValueError("Broadcast must contain 1 to 3500 characters.")
        users = [row for row in self.store.users() if self.store.access(int(row["user_id"])).active]
        sent = failed = 0
        for row in users:
            try: await self.api.send(int(row["user_id"]), f"📣 <b>Announcement</b>\n\n{esc(text)}"); sent += 1
            except BotAPIError: failed += 1
        self.flows.pop(uid, None); await self.api.send(uid, f"✅ Broadcast complete.\n\nDelivered: <b>{sent}</b>\nFailed: <b>{failed}</b>", [[("Admin panel", "admin")]])

    async def _expire_access(self) -> None:
        for uid in self.store.expired_users():
            self.flows.pop(uid, None); await self.sessions.cancel(uid)
            with contextlib.suppress(Exception): await self.api.send(uid, f"⌛ <b>Subscription expired</b>\n\nYour session manager access has ended. Contact the bot administrator to renew.")

