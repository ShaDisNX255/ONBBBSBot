import asyncio
import configparser
import hmac
import json
import logging
import sqlite3
import threading

from server_admin import ServerAdmin, EVENTS
from announcements import Announcements

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    MessageHandler,
    filters,
    ContextTypes,
)


config = configparser.ConfigParser()
config.read("config.ini")

BOT_TOKEN = config["telegram"]["BOT_TOKEN"].strip()
TELEGRAM_CHAT_ID = config.getint("telegram", "CHAT_ID")

OWNER_ID = config.getint("security", "OWNER_ID")

BRIDGE_HOST = config.get(
    "bridge",
    "HOST",
    fallback="0.0.0.0",
).strip()

BRIDGE_PORT = config.getint(
    "bridge",
    "PORT",
    fallback=8765,
)

BRIDGE_SECRET = config["bridge"]["SHARED_SECRET"].strip()


logging.basicConfig(
    format="%(asctime)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)

# Prevent HTTP request logging from exposing the Telegram bot token.
logging.getLogger("httpx").setLevel(logging.WARNING)

logger = logging.getLogger(__name__)


BOT_LOOP = None
BRIDGE_SERVER = None

COMMAND_DB = "commands.db"
SERVER_ADMIN = ServerAdmin(
    COMMAND_DB, OWNER_ID, TELEGRAM_CHAT_ID,
    config.get("bridge", "SERVER_NAME", fallback="shadis_hp"),
)
ANNOUNCEMENTS = Announcements(SERVER_ADMIN)


def init_command_db():
    with sqlite3.connect(COMMAND_DB) as db:
        db.execute(
            """
            CREATE TABLE IF NOT EXISTS commands (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                action TEXT NOT NULL,
                board TEXT NOT NULL,
                post_id TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                created_at INTEGER NOT NULL DEFAULT (strftime('%s', 'now'))
            )
            """
        )


def queue_command(action, board_name, post_id):
    with sqlite3.connect(COMMAND_DB) as db:
        cursor = db.execute(
            """
            INSERT INTO commands (
                action,
                board,
                post_id
            )
            VALUES (?, ?, ?)
            """,
            (
                action,
                board_name,
                post_id,
            ),
        )

        return cursor.lastrowid


def get_next_command():
    with sqlite3.connect(COMMAND_DB) as db:
        db.row_factory = sqlite3.Row

        row = db.execute(
            """
            SELECT
                id,
                action,
                board,
                post_id
            FROM commands
            WHERE status = 'pending'
            ORDER BY id ASC
            LIMIT 1
            """
        ).fetchone()

        if row is None:
            return None

        return dict(row)


def acknowledge_command(command_id):
    with sqlite3.connect(COMMAND_DB) as db:
        cursor = db.execute(
            """
            UPDATE commands
            SET status = 'complete'
            WHERE id = ?
              AND status = 'pending'
            """,
            (command_id,),
        )

        return cursor.rowcount > 0


def is_owner(update: Update) -> bool:
    user = update.effective_user
    return user is not None and user.id == OWNER_ID


def build_bbs_keyboard(board_name, post_id):
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    "↩ Reply",
                    callback_data=f"reply:{board_name}:{post_id}",
                    style="primary",
                ),
            ],
            [
                InlineKeyboardButton(
                    "📌 Pin",
                    callback_data=f"pin:{board_name}:{post_id}",
                ),
                InlineKeyboardButton(
                    "📍 Unpin",
                    callback_data=f"unpin:{board_name}:{post_id}",
                ),
            ],
            [
                InlineKeyboardButton(
                    "🗑 Delete",
                    callback_data=f"delete:{board_name}:{post_id}",
                    style="danger",
                ),
            ],
        ]
    )


async def send_bbs_notification(
    application,
    board_name,
    post_id,
    author,
    title,
    body,
):
    message = (
        "📨 New BBS Post\n\n"
        f"Board: {board_name}\n"
        f"Post: #{post_id}\n"
        f"Author: {author}\n"
        f"Title: {title}\n\n"
        f"{body}"
    )

    await application.bot.send_message(
        chat_id=TELEGRAM_CHAT_ID,
        text=message,
        reply_markup=build_bbs_keyboard(
            board_name,
            post_id,
        ),
    )


async def start(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):
    if not is_owner(update):
        logger.warning(
            "Unauthorized /start from user %s",
            update.effective_user.id
            if update.effective_user
            else "unknown",
        )
        return

    await update.message.reply_text(
        "ONB BBS Helper is online.\n\n"
        "Owner authentication successful."
    )


async def test_bbs(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):
    if not is_owner(update):
        logger.warning(
            "Unauthorized /testbbs from user %s",
            update.effective_user.id
            if update.effective_user
            else "unknown",
        )
        return

    await send_bbs_notification(
        context.application,
        "TechLab1 BBS",
        "8",
        "Josh07",
        "Chip?",
        "where do I give the supress chip to? "
        "i cant find anyome who wants it...",
    )


async def bbs_button(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):
    query = update.callback_query

    if query is None:
        return

    if query.from_user.id != OWNER_ID:
        logger.warning(
            "Unauthorized BBS button press from user %s",
            query.from_user.id,
        )

        await query.answer(
            "You are not authorized.",
            show_alert=True,
        )
        return

    data = query.data

    if not isinstance(data, str):
        await query.answer(
            "Invalid button data.",
            show_alert=True,
        )
        return

    try:
        action, board_name, post_id = data.split(":", 2)
    except ValueError:
        await query.answer(
            "Invalid button data.",
            show_alert=True,
        )
        return

    if action == "reply":
        await query.answer(
            "Reply support is not implemented yet.",
            show_alert=True,
        )
        return

    if action not in (
        "pin",
        "unpin",
        "delete",
    ):
        await query.answer(
            "Unknown BBS action.",
            show_alert=True,
        )
        return

    command_id = queue_command(
        action,
        board_name,
        post_id,
    )

    logger.info(
        "Queued BBS command #%s: %s | board=%s | post=%s",
        command_id,
        action,
        board_name,
        post_id,
    )

    await query.answer(
        f"{action.upper()} queued\n"
        f"{board_name} #{post_id}",
        show_alert=True,
    )


class BridgeRequestHandler(BaseHTTPRequestHandler):
    def send_json(self, status, data):
        payload = json.dumps(data).encode("utf-8")

        self.send_response(status)

        self.send_header(
            "Content-Type",
            "application/json",
        )

        self.send_header(
            "Content-Length",
            str(len(payload)),
        )

        self.end_headers()

        self.wfile.write(payload)


    def bridge_authorized(self):
        supplied_secret = self.headers.get(
            "X-BBS-Secret",
            "",
        )

        return hmac.compare_digest(
            supplied_secret,
            BRIDGE_SECRET,
        )


    def read_json_body(self, max_length=65536):
        try:
            content_length = int(
                self.headers.get(
                    "Content-Length",
                    "0",
                )
            )
        except ValueError:
            return None

        if (
            content_length <= 0
            or content_length > max_length
        ):
            return None

        try:
            raw_body = self.rfile.read(
                content_length
            )

            data = json.loads(
                raw_body.decode("utf-8")
            )

        except (
            UnicodeDecodeError,
            json.JSONDecodeError,
        ):
            return None

        return data


    def do_GET(self):
        if self.path == "/health":
            self.send_json(
                200,
                {
                    "ok": True,
                    "service": "onb-bbs-helper",
                },
            )
            return

        if self.path == "/admin/next":
            if not self.bridge_authorized():
                self.send_json(403, {"ok": False, "error": "unauthorized"})
                return
            self.send_json(200, {"ok": True, "request": SERVER_ADMIN.next_request()})
            return

        if self.path == "/commands/next":
            if not self.bridge_authorized():
                logger.warning(
                    "Rejected unauthorized command request"
                )

                self.send_json(
                    403,
                    {
                        "ok": False,
                        "error": "unauthorized",
                    },
                )
                return

            command = get_next_command()

            self.send_json(
                200,
                {
                    "ok": True,
                    "command": command,
                },
            )
            return

        self.send_json(
            404,
            {
                "ok": False,
                "error": "not_found",
            },
        )


    def do_POST(self):
        if self.path in ("/admin/result", "/admin/event"):
            if not self.bridge_authorized():
                self.send_json(403, {"ok": False, "error": "unauthorized"})
                return
            data = self.read_json_body()
            if not isinstance(data, dict):
                self.send_json(400, {"ok": False, "error": "invalid_payload"})
                return
            if self.path == "/admin/result":
                request_id = data.get("request_id")
                result = data.get("result")
                if not isinstance(request_id, str) or not isinstance(result, dict):
                    self.send_json(400, {"ok": False, "error": "invalid_result"})
                    return
                accepted = SERVER_ADMIN.accept_result(request_id, result)
                self.send_json(200, {"ok": True, "accepted": accepted})
                return
            event = data.get("event")
            if (
                not isinstance(event, str) or event not in EVENTS
                or not isinstance(data.get("player_name"), str)
                or type(data.get("online_count")) is not int
                or type(data.get("session_seconds", 0)) is not int
            ):
                self.send_json(400, {"ok": False, "error": "invalid_event"})
                return
            if not SERVER_ADMIN.enabled(event):
                self.send_json(200, {"ok": True, "suppressed": True})
                return
            if BOT_LOOP is None:
                self.send_json(503, {"ok": False, "error": "bot_not_ready"})
                return
            future = asyncio.run_coroutine_threadsafe(
                SERVER_ADMIN.notify_event(self.server.application.bot, data), BOT_LOOP
            )
            try:
                future.result(timeout=15)
            except Exception:
                future.cancel()
                logger.exception("Failed to send player notification")
                self.send_json(500, {"ok": False, "error": "telegram_send_failed"})
                return
            self.send_json(200, {"ok": True})
            return

        if self.path == "/commands/ack":
            if not self.bridge_authorized():
                logger.warning(
                    "Rejected unauthorized command acknowledgement"
                )

                self.send_json(
                    403,
                    {
                        "ok": False,
                        "error": "unauthorized",
                    },
                )
                return

            data = self.read_json_body()

            if not isinstance(data, dict):
                self.send_json(
                    400,
                    {
                        "ok": False,
                        "error": "invalid_request",
                    },
                )
                return

            try:
                command_id = int(
                    data["command_id"]
                )
            except (
                KeyError,
                TypeError,
                ValueError,
            ):
                self.send_json(
                    400,
                    {
                        "ok": False,
                        "error": "invalid_command_id",
                    },
                )
                return

            acknowledged = acknowledge_command(
                command_id
            )

            logger.info(
                "Command acknowledgement #%s: %s",
                command_id,
                acknowledged,
            )

            self.send_json(
                200,
                {
                    "ok": True,
                    "acknowledged": acknowledged,
                },
            )
            return

        if self.path != "/notify":
            self.send_json(
                404,
                {
                    "ok": False,
                    "error": "not_found",
                },
            )
            return

        if not self.bridge_authorized():
            logger.warning(
                "Rejected unauthorized bridge request"
            )

            self.send_json(
                403,
                {
                    "ok": False,
                    "error": "unauthorized",
                },
            )
            return

        data = self.read_json_body()

        if not isinstance(data, dict):
            self.send_json(
                400,
                {
                    "ok": False,
                    "error": "invalid_payload",
                },
            )
            return

        required_fields = (
            "board",
            "post_id",
            "author",
            "title",
            "body",
        )

        for field in required_fields:
            if field not in data:
                self.send_json(
                    400,
                    {
                        "ok": False,
                        "error": "missing_field",
                        "field": field,
                    },
                )
                return

        if BOT_LOOP is None:
            self.send_json(
                503,
                {
                    "ok": False,
                    "error": "bot_not_ready",
                },
            )
            return

        future = asyncio.run_coroutine_threadsafe(
            send_bbs_notification(
                self.server.application,
                str(data["board"]),
                str(data["post_id"]),
                str(data["author"]),
                str(data["title"]),
                str(data["body"]),
            ),
            BOT_LOOP,
        )

        try:
            future.result(timeout=15)

        except Exception:
            future.cancel()

            logger.exception(
                "Failed to send bridge notification"
            )

            self.send_json(
                500,
                {
                    "ok": False,
                    "error": "telegram_send_failed",
                },
            )
            return

        logger.info(
            "BBS notification received: "
            "board=%s post=%s",
            data["board"],
            data["post_id"],
        )

        self.send_json(
            200,
            {
                "ok": True,
            },
        )


    def log_message(self, format, *args):
        logger.info(
            "Bridge: " + format,
            *args,
        )


async def start_bridge(application):
    global BOT_LOOP
    global BRIDGE_SERVER

    BOT_LOOP = asyncio.get_running_loop()

    BRIDGE_SERVER = ThreadingHTTPServer(
        (
            BRIDGE_HOST,
            BRIDGE_PORT,
        ),
        BridgeRequestHandler,
    )

    BRIDGE_SERVER.application = application
    BRIDGE_SERVER.daemon_threads = True

    bridge_thread = threading.Thread(
        target=BRIDGE_SERVER.serve_forever,
        name="onb-bbs-bridge",
        daemon=True,
    )

    bridge_thread.start()

    logger.info(
        "BBS bridge listening on %s:%s",
        BRIDGE_HOST,
        BRIDGE_PORT,
    )


async def stop_bridge(application):
    global BRIDGE_SERVER

    if BRIDGE_SERVER is None:
        return

    server = BRIDGE_SERVER
    BRIDGE_SERVER = None

    await asyncio.to_thread(
        server.shutdown
    )

    server.server_close()

    logger.info(
        "BBS bridge stopped"
    )


def main():
    init_command_db()
    SERVER_ADMIN.init_db()

    application = (
        Application.builder()
        .token(BOT_TOKEN)
        .post_init(start_bridge)
        .post_shutdown(stop_bridge)
        .build()
    )

    application.add_handler(
        CommandHandler(
            "start",
            start,
        )
    )

    application.add_handler(
        CommandHandler(
            "testbbs",
            test_bbs,
        )
    )

    application.add_handler(CommandHandler("menu", ANNOUNCEMENTS.menu))
    application.add_handler(CommandHandler("cancel", ANNOUNCEMENTS.cancel))
    application.add_handler(CallbackQueryHandler(ANNOUNCEMENTS.button, pattern=r"^ann:"))
    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, ANNOUNCEMENTS.text))
    application.add_handler(CallbackQueryHandler(SERVER_ADMIN.button, pattern=r"^admin:"))
    application.add_handler(
        CallbackQueryHandler(
            bbs_button,
        )
    )

    logger.info(
        "Starting ONB BBS Helper..."
    )

    application.run_polling(
        drop_pending_updates=True,
    )


if __name__ == "__main__":
    main()
