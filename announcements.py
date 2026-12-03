"""Private, owner-only announcement composer."""
import asyncio
import time
import uuid

from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from server_admin import ANNOUNCEMENT_TIMEOUT, REQUEST_TIMEOUT

DEFAULT_NOTICE = "Looks like you got an e-mail."
LIMITS = {"marquee": 240, "title": 80, "body": 1500, "notice": 180}


class Announcements:
    def __init__(self, admin):
        self.admin = admin
        self.draft = None

    def clear(self):
        self.draft = None

    def keyboard(self, draft, choices):
        return InlineKeyboardMarkup([
            [InlineKeyboardButton(label, callback_data=f"ann:{draft['nonce']}:{action}")]
            for label, action in choices
        ] + [[InlineKeyboardButton("Cancel", callback_data=f"ann:{draft['nonce']}:cancel")]])

    def fresh(self, draft):
        return self.draft is draft and time.monotonic() < draft["expires"]

    async def menu(self, update, context):
        if self.admin.authorized(update):
            self.clear()
        await self.admin.menu(update, context)

    async def cancel(self, update, context):
        if not self.admin.authorized(update):
            return
        self.clear()
        await update.effective_message.reply_text(
            "Draft cancelled. Already confirmed announcements cannot be recalled.",
            reply_markup=self.admin.menu_keyboard(),
        )

    async def button(self, update, context):
        query = update.callback_query
        if not self.admin.authorized(update):
            await query.answer("Owner-only private menu.", show_alert=True)
            return
        if query.data == "ann:start":
            draft = {"nonce": uuid.uuid4().hex[:12], "stage": "type",
                     "expires": time.monotonic() + 600}
            self.draft = draft
            await query.answer()
            await query.message.reply_text("Choose announcement type:",
                reply_markup=self.keyboard(draft, [
                    ("Marquee announcement", "marquee"), ("Temporary email", "email")]))
            return
        draft = self.draft
        parts = query.data.split(":", 2)
        if (not draft or not self.fresh(draft) or len(parts) != 3
                or parts[1] != draft["nonce"]):
            await query.answer("This draft is no longer active.", show_alert=True)
            return
        action = parts[2]
        stage = draft["stage"]
        await query.answer()
        chat = query.message
        if action == "cancel":
            self.clear()
            await chat.reply_text("Announcement cancelled.", reply_markup=self.admin.menu_keyboard())
        elif stage == "type" and action == "marquee":
            draft.update(kind="marquee", stage="marquee")
            await chat.reply_text("Type your marquee message (up to 240 characters). Two repetitions; default raid style.",
                reply_markup=self.keyboard(draft, []))
        elif stage == "type" and action == "email":
            draft.update(kind="temp_email", stage="target")
            await chat.reply_text("Choose email recipients:", reply_markup=self.keyboard(draft, [
                ("All online players", "all"), ("Specific online player", "specific")]))
        elif stage == "target" and action == "all":
            draft.update(stage="title", target_label="All online players")
            await chat.reply_text("Enter the email subject.", reply_markup=self.keyboard(draft, []))
        elif stage == "target" and action == "specific":
            draft["stage"] = "loading"
            request_id = self.admin.queue("players")
            if request_id is None:
                draft["stage"] = "target"
                await chat.reply_text("Too many pending requests. Try again.",
                    reply_markup=self.keyboard(draft, [("Specific online player", "specific"), ("All online players", "all")]))
                return
            await chat.reply_text("Requesting fresh player list...")
            context.application.create_task(self.load_players(context.bot, chat.chat_id, draft, request_id), update=update)
        elif stage == "select" and action.startswith("page:"):
            try:
                page = int(action.split(":")[1])
            except ValueError:
                return
            await self.show_players(context.bot, chat.chat_id, draft, page)
        elif stage == "select" and action.startswith("pick:"):
            try:
                index = int(action.split(":")[1])
                if not 0 <= index < len(draft["players"]):
                    return
                player = draft["players"][index]
            except (ValueError, IndexError):
                return
            draft.update(stage="title", player_id=player["player_id"],
                         session_id=player["session_id"],
                         target_label=f"{player['name']} (ID: {player['player_id']})")
            await chat.reply_text(f"Recipient: {draft['target_label']}\nEnter the email subject.",
                reply_markup=self.keyboard(draft, []))
        elif stage == "notice_choice" and action == "default":
            await self.preview(chat, draft)
        elif stage == "notice_choice" and action == "custom":
            draft["stage"] = "notice"
            await chat.reply_text("Enter the custom email notification.",
                reply_markup=self.keyboard(draft, []))
        elif stage == "preview" and action == "send":
            # Invalidate all confirmation buttons before queueing.
            self.clear()
            payload = {key: draft[key] for key in
                       ("marquee", "title", "body", "notice", "player_id", "session_id")
                       if key in draft}
            request_id = self.admin.queue(draft["kind"], payload)
            if request_id is None:
                await chat.reply_text("Queue full. Nothing sent; compose again.",
                    reply_markup=self.admin.menu_keyboard())
                return
            context.application.create_task(self.report(context.bot, chat.chat_id, request_id), update=update)
            await chat.reply_text("Announcement queued (expires in 30 seconds).")
        elif stage == "preview" and action == "edit":
            for key in ("marquee", "title", "body", "notice"):
                draft.pop(key, None)
            draft["stage"] = "marquee" if draft["kind"] == "marquee" else "title"
            await chat.reply_text("Enter the new message." if draft["stage"] == "marquee" else "Enter the new email subject.",
                reply_markup=self.keyboard(draft, []))

    async def text(self, update, context):
        if not self.admin.authorized(update):
            return
        draft = self.draft
        if not draft or not self.fresh(draft):
            return
        stage = draft["stage"]
        if stage not in LIMITS:
            return
        message = update.effective_message
        value = message.text.strip()
        if not value or len(value) > LIMITS[stage]:
            await message.reply_text(f"Enter 1–{LIMITS[stage]} characters.")
            return
        draft[stage] = value
        if stage == "title":
            draft["stage"] = "body"
            await message.reply_text("Enter the email body (up to 1500 characters).",
                reply_markup=self.keyboard(draft, []))
        elif stage == "body":
            draft["stage"] = "notice_choice"
            await message.reply_text("Email notification:", reply_markup=self.keyboard(draft, [
                ("Use default notification", "default"), ("Custom notification", "custom")]))
        else:
            await self.preview(message, draft)

    async def preview(self, chat, draft):
        draft["stage"] = "preview"
        # Rotate the nonce so buttons from an earlier preview cannot send an edited draft.
        draft["nonce"] = uuid.uuid4().hex[:12]
        if draft["kind"] == "marquee":
            text = "Marquee — All online players — 2 loops\n\n" + draft["marquee"]
        else:
            text = (f"Temporary email\nTo: {draft['target_label']}\nFrom: Admin\n"
                    f"Subject: {draft['title']}\n\n{draft['body']}\n\n"
                    f"Notification: {draft.get('notice', DEFAULT_NOTICE)}")
        await chat.reply_text(text, reply_markup=self.keyboard(draft, [
            ("Confirm & Send", "send"), ("Edit message", "edit")]))

    async def wait(self, request_id, timeout):
        deadline = time.monotonic() + timeout
        try:
            while time.monotonic() < deadline:
                result = self.admin.take_result(request_id)
                if result is not None:
                    return result
                await asyncio.sleep(0.25)
            return None
        finally:
            self.admin.abandon(request_id)

    async def load_players(self, bot, chat_id, draft, request_id):
        result = await self.wait(request_id, REQUEST_TIMEOUT)
        if not self.fresh(draft) or draft["stage"] != "loading":
            return
        players = result.get("players", []) if result and result.get("ok") is True else []
        players = [p for p in players if isinstance(p, dict)
                   and all(isinstance(p.get(k), str) for k in ("name", "player_id", "session_id"))]
        if not players:
            draft["stage"] = "target"
            await bot.send_message(chat_id=chat_id,
                text="No selectable players, or the server did not respond.",
                reply_markup=self.keyboard(draft, [
                    ("Refresh player list", "specific"), ("All online players", "all")]))
            return
        draft.update(stage="select", players=players)
        await self.show_players(bot, chat_id, draft, 0)

    async def show_players(self, bot, chat_id, draft, page):
        size = 8
        players = draft["players"]
        pages = (len(players) + size - 1) // size
        if not 0 <= page < pages:
            return
        choices = []
        lines = [f"Select an online player ({page + 1}/{pages}):"]
        for index in range(page * size, min((page + 1) * size, len(players))):
            p = players[index]
            lines.append(f"{index+1}. {p['name']} — ID: {p['player_id']}")
            choices.append((f"{index+1}. {p['name'][:45]} | {p['player_id'][:35]}", f"pick:{index}"))
        if page > 0:
            choices.append(("Previous page", f"page:{page-1}"))
        if page + 1 < pages:
            choices.append(("Next page", f"page:{page+1}"))
        await bot.send_message(chat_id=chat_id, text="\n".join(lines),
            reply_markup=self.keyboard(draft, choices))

    async def report(self, bot, chat_id, request_id):
        result = await self.wait(request_id, ANNOUNCEMENT_TIMEOUT)
        if result is None:
            text = "No announcement acknowledgement received. Delivery is unconfirmed; do not assume it failed or resend blindly."
        elif result.get("ok") is not True:
            error = result.get("error")
            text = (f"Announcement rejected: {error}" if error else
                    "Server reported an error. Delivery is unconfirmed; do not resend blindly.")
        else:
            text = (f"Announcement processed — {self.admin.server_name}\n"
                    f"Players targeted: {result.get('targeted', 0)}\n"
                    f"Server-side sends: {result.get('sent', 0)}\n"
                    f"Failed: {result.get('failed', 0)}\n"
                    "This does not confirm that players read or saw the message.")
        await bot.send_message(chat_id=chat_id, text=text, reply_markup=self.admin.menu_keyboard())
