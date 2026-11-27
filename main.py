#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
╔══════════════════════════════════════════════════════════╗
║         بوت الاشتراكات الاحترافي - النسخة المطورة          ║
║         تطوير: Manus AI  |  v6.0 Professional           ║
╚══════════════════════════════════════════════════════════╝
"""

import logging

from config import ADMIN_IDS, BASE_DIR, TOKEN
from database import init_db, close_db
from telegram import BotCommand, BotCommandScopeChat
from telegram.constants import ParseMode
from telegram.error import TelegramError
from telegram.ext import (
    Application, CommandHandler, CallbackQueryHandler, MessageHandler,
    ChatMemberHandler, filters
)

from handlers.admin import (
    cmd_admin, cmd_sham_cash_link, cmd_admin_bot_ban, cmd_admin_channel_ban,
)
from handlers.common import (
    backup_database,
    build_channels_keyboard,
    resume_broadcasts,
    run_broadcast,
    cleanup_temp_broadcast_messages,
)
from handlers.user import (
    cmd_start,
    cmd_help,
    handle_callback,
    handle_text,
    cancel_pending_admin_action,
)
from locales import TEXT
from utils.anti_spam import cleanup_spam_trackers, is_spamming, spam_tracker, spam_warned, SPAM_MUTE_SECONDS
from database import db_upsert_linked_channel
from handlers.publisher import build_publisher_conversation, handle_post_reaction
from handlers.payment import cleanup_expired_payment_links_job
from handlers.offers import expire_due_offer_claims_job
__all__ = [
    "ADMIN_IDS", "TEXT", "ParseMode", "build_channels_keyboard", "cmd_start", "cmd_help",
    "handle_callback", "handle_text", "run_broadcast", "is_spamming", "spam_tracker",
    "spam_warned", "SPAM_MUTE_SECONDS",
]

logging.basicConfig(
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    level=logging.INFO,
    handlers=[logging.FileHandler(BASE_DIR / "bot.log", encoding="utf-8"), logging.StreamHandler()],
)
logger = logging.getLogger(__name__)


async def post_init(application):
    await application.bot.set_my_commands([
        BotCommand("start", "بدء البوت 🚀"),
        BotCommand("help", "مساعدة ❓"),
    ])
    admin_commands = [
        BotCommand("start", "بدء البوت 🚀"),
        BotCommand("help", "مساعدة ❓"),
        BotCommand("admin", "لوحة التحكم 🛡"),
        BotCommand("sham_cash_link", "إنشاء رابط شام كاش 💳"),
        BotCommand("ban_user_bot", "حظر/رفع من البوت 🚫"),
        BotCommand("ban_user_channels", "حظر/رفع من القنوات 🚫"),
    ]
    for admin_id in ADMIN_IDS:
        try:
            await application.bot.set_my_commands(
                admin_commands,
                scope=BotCommandScopeChat(chat_id=admin_id),
            )
        except TelegramError:
            logger.warning(
                "Could not set private command menu for admin_id=%s",
                admin_id,
                exc_info=True,
            )
    application.create_task(
        resume_broadcasts(application),
        name="resume-broadcasts",
    )


async def track_bot_channel(update, context):
    change = update.my_chat_member
    if not change:
        return

    chat = change.chat
    if chat.type not in ("channel", "supergroup"):
        return

    member = change.new_chat_member
    can_restrict = (
        member.status == "creator"
        or (
            member.status == "administrator"
            and bool(getattr(member, "can_restrict_members", False))
        )
    )

    db_upsert_linked_channel(
        chat_id=chat.id,
        title=chat.title or "",
        username=chat.username or "",
        can_restrict=can_restrict,
    )

def main():
    init_db()
    if not TOKEN:
        print("❌ خطأ: لم يتم العثور على TOKEN في ملف الإعدادات!")
        return

    app = Application.builder().token(TOKEN).post_init(post_init).build()

    # Register the publisher conversation before generic messages/callbacks so its steps are consumed first.
    app.add_handler(build_publisher_conversation())
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("admin", cmd_admin))
    app.add_handler(CommandHandler("sham_cash_link", cmd_sham_cash_link))
    app.add_handler(CommandHandler("ban_user_bot", cmd_admin_bot_ban))
    app.add_handler(CommandHandler("ban_user_channels", cmd_admin_channel_ban))
    app.add_handler(CommandHandler("help", cmd_help))
    app.add_handler(MessageHandler(filters.COMMAND, cancel_pending_admin_action))
    app.add_handler(
        ChatMemberHandler(
            track_bot_channel,
            ChatMemberHandler.MY_CHAT_MEMBER,
        )
    )
    app.add_handler(CallbackQueryHandler(handle_post_reaction, pattern=r"^pr:"))
    app.add_handler(CallbackQueryHandler(handle_callback))
    app.add_handler(MessageHandler((filters.TEXT | filters.FORWARDED | filters.PHOTO | filters.VIDEO | filters.ANIMATION | filters.AUDIO | filters.VOICE | filters.VIDEO_NOTE | filters.Document.ALL | filters.Sticker.ALL | filters.CONTACT | filters.LOCATION | filters.VENUE | filters.POLL | filters.Dice.ALL) & ~filters.COMMAND, handle_text))

    if app.job_queue:
        app.job_queue.run_repeating(backup_database, interval=21600, first=10)
        app.job_queue.run_repeating(cleanup_spam_trackers, interval=600, first=600)
        app.job_queue.run_repeating(
            cleanup_expired_payment_links_job,
            interval=15,
            first=5,
            name="cleanup-expired-payment-links",
        )
        app.job_queue.run_repeating(
            expire_due_offer_claims_job,
            interval=15,
            first=5,
            name="expire-due-offer-claims",
        )
        app.job_queue.run_repeating(
            cleanup_temp_broadcast_messages,
            interval=30,
            first=30,
        )
    logger.info("🚀 البوت v6.0 يعمل الآن بكافة التعديلات المطلوبة!")
    try:
        app.run_polling(
            allowed_updates=["message", "callback_query", "my_chat_member"],
            drop_pending_updates=False,
        )
    finally:
        close_db()


if __name__ == "__main__":
    main()
