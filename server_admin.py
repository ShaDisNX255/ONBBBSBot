"""Owner-only server monitoring through the existing authenticated bridge."""
import asyncio
import logging
import sqlite3
import threading
import time
import uuid

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

logger = logging.getLogger(__name__)
REQUEST_TIMEOUT = 25
ANNOUNCEMENT_TIMEOUT = 30
ANNOUNCEMENT_KINDS = {"marquee", "temp_email"}
MAX_REQUESTS = 8
EVENTS = {"login": "Player logins", "logout": "Player logouts"}


def duration(seconds):
    seconds = max(0, int(seconds))
    days, seconds = divmod(seconds, 86400)
    hours, seconds = divmod(seconds, 3600)
    minutes, seconds = divmod(seconds, 60)
    parts = []
    if days:
        parts.append(f"{days}d")
    if hours:
        parts.append(f"{hours}h")
    if minutes:
        parts.append(f"{minutes}m")
    parts.append(f"{seconds}s")
    return " ".join(parts)


class ServerAdmin:
    def __init__(self, db_path, owner_id, chat_id, server_name):
        self.db_path = db_path
        self.owner_id = owner_id
        self.chat_id = chat_id
        self.server_name = server_name
        self.lock = threading.Lock()
        self.requests = {}

    def init_db(self):
        with sqlite3.connect(self.db_path) as db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS notification_settings (
                    event TEXT PRIMARY KEY,
                    enabled INTEGER NOT NULL DEFAULT 0
                )
            """)
            db.executemany(
                "INSERT OR IGNORE INTO notification_settings (event) VALUES (?)",
                [(event,) for event in EVENTS],
            )

    def enabled(self, event):
        with sqlite3.connect(self.db_path) as db:
            row = db.execute(
                "SELECT enabled FROM notification_settings WHERE event = ?",
                (event,),
            ).fetchone()
        return bool(row and row[0])

    def toggle(self, event):
        if event not in EVENTS:
            return
        with sqlite3.connect(self.db_path) as db:
            db.execute(
                "UPDATE notification_settings SET enabled = 1 - enabled WHERE event = ?",
                (event,),
            )

    def authorized(self, update):
        return (
            update.effective_user is not None
            and update.effective_user.id == self.owner_id
            and update.effective_chat is not None
            and update.effective_chat.type == "private"
        )

    def menu_keyboard(self):
        return InlineKeyboardMarkup([
            [InlineKeyboardButton("Server Status", callback_data="admin:status")],
            [InlineKeyboardButton("Online Players", callback_data="admin:players")],
            [InlineKeyboardButton("Configuration", callback_data="admin:config")],
            [InlineKeyboardButton("Send Announcement", callback_data="ann:start")],
        ])

    def settings_keyboard(self):
        return InlineKeyboardMarkup([
            [InlineKeyboardButton(
                f"{label}: {'ON' if self.enabled(event) else 'OFF'}",
                callback_data=f"admin:toggle:{event}",
            )]
            for event, label in EVENTS.items()
        ] + [[InlineKeyboardButton("Back", callback_data="admin:menu")]])

    async def menu(self, update, context):
        if not self.authorized(update):
            return
        await update.effective_message.reply_text(
            f"ONB Server Manager\nServer: {self.server_name}",
            reply_markup=self.menu_keyboard(),
        )

    def _expire_locked(self):
        now = time.monotonic()
        for request_id in list(self.requests):
            if self.requests[request_id]["expires"] <= now:
                del self.requests[request_id]

    def queue(self, kind, payload=None):
        with self.lock:
            self._expire_locked()
            if len(self.requests) >= MAX_REQUESTS:
                return None
            request_id = uuid.uuid4().hex
            timeout = ANNOUNCEMENT_TIMEOUT if kind in ANNOUNCEMENT_KINDS else REQUEST_TIMEOUT
            self.requests[request_id] = {
                "kind": kind,
                "expires": time.monotonic() + timeout,
                "result": None,
                "payload": payload,
                "dispatched": False,
            }
            return request_id

    def next_request(self):
        with self.lock:
            self._expire_locked()
            for request_id, request in self.requests.items():
                if request["result"] is not None:
                    continue
                result = {"id": request_id, "kind": request["kind"]}
                if request["kind"] in ANNOUNCEMENT_KINDS:
                    # Mutations are dispatched at most once; never retry an uncertain send.
                    if request["dispatched"]:
                        continue
                    request["dispatched"] = True
                    result["payload"] = request["payload"]
                    result["expires_at"] = int(time.time() + max(0, request["expires"] - time.monotonic()))
                return result
        return None

    def abandon(self, request_id):
        with self.lock:
            request = self.requests.pop(request_id, None)
            return bool(request and request["dispatched"])

    def accept_result(self, request_id, result):
        with self.lock:
            self._expire_locked()
            request = self.requests.get(request_id)
            if request is None or request["result"] is not None:
                return False
            request["result"] = result
            return True

    def take_result(self, request_id):
        with self.lock:
            self._expire_locked()
            request = self.requests.get(request_id)
            if request is None:
                return None
            if request["result"] is not None:
                return self.requests.pop(request_id)["result"]
            return None

    async def button(self, update, context):
        query = update.callback_query
        if not self.authorized(update):
            await query.answer("Owner-only private menu.", show_alert=True)
            return
        action = query.data.removeprefix("admin:")
        if action == "menu":
            await query.answer()
            await query.edit_message_text(
                f"ONB Server Manager\nServer: {self.server_name}",
                reply_markup=self.menu_keyboard(),
            )
        elif action == "config" or action.startswith("toggle:"):
            if action.startswith("toggle:"):
                event = action.split(":", 1)[1]
                if event not in EVENTS:
                    await query.answer("Unknown setting.", show_alert=True)
                    return
                self.toggle(event)
            await query.answer()
            await query.edit_message_text(
                "Notification settings\nTap to enable or disable.",
                reply_markup=self.settings_keyboard(),
            )
        elif action in ("status", "players"):
            request_id = self.queue(action)
            if request_id is None:
                await query.answer("Too many pending requests.", show_alert=True)
                return
            await query.answer("Requesting fresh server information...")
            context.application.create_task(
                self.wait_for_result(context.bot, update.effective_chat.id, request_id, action),
                update=update,
            )
        else:
            await query.answer("Unknown action.", show_alert=True)

    async def wait_for_result(self, bot, chat_id, request_id, kind):
        deadline = time.monotonic() + REQUEST_TIMEOUT
        try:
            while time.monotonic() < deadline:
                result = self.take_result(request_id)
                if result is not None:
                    for message in self.format_result(kind, result):
                        await bot.send_message(chat_id=chat_id, text=message)
                    return
                await asyncio.sleep(0.25)
            await bot.send_message(
                chat_id=chat_id,
                text=f"{self.server_name}: No response from the ONB server. Try again.",
            )
        finally:
            with self.lock:
                self.requests.pop(request_id, None)

    def format_result(self, kind, result):
        if result.get("ok") is not True:
            return [f"{self.server_name}: Server request failed."]
        try:
            count = int(result["online_count"])
            if kind == "status":
                return [
                    f"Server Status — {self.server_name}\n"
                    f"Uptime: {duration(result['uptime'])}\nOnline players: {count}"
                ]
            players = result["players"]
            if not isinstance(players, list):
                raise ValueError("Invalid player list")
            header = f"Online Players — {self.server_name} ({count})"
            if not players:
                return [header + "\nNo players online."]
            messages, current = [], header
            for p in players:
                name = str(p["name"]).replace("\n", " ")[:150]
                area = str(p["area"]).replace("\n", " ")[:150]
                line = f"\n• {name} — {area} ({duration(p['session_seconds'])})"
                if p.get("player_id") is not None:
                    line += f" | ID: {str(p['player_id'])[:150]}"
                if len(current) + len(line) > 3500:
                    messages.append(current)
                    current = header + " (continued)"
                current += line
            messages.append(current)
            return messages
        except (KeyError, TypeError, ValueError, OverflowError):
            logger.warning("Invalid server snapshot")
            return [f"{self.server_name}: Invalid server response."]

    async def notify_event(self, bot, data):
        event = data["event"]
        if not self.enabled(event):
            return
        label = "Player Connected" if event == "login" else "Player Disconnected"
        name = str(data["player_name"]).replace("\n", " ")[:150]
        message = (
            f"{label} — {self.server_name}\n"
            f"Player: {name}\nOnline players: {int(data['online_count'])}"
        )
        if event == "logout":
            message += f"\nSession: {duration(data.get('session_seconds', 0))}"
        await bot.send_message(chat_id=self.chat_id, text=message)
