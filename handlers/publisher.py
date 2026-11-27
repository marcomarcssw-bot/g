"""Owner-only channel publishing and post management conversation.

This module is deliberately separate from linked_channels, which is used by
this project for channel bans. Bot API limitations are handled explicitly:
Telegram does not provide a method to fetch arbitrary channel message history
by message ID, so a link can identify an edit target but cannot provide the
original content or buttons for preview. Existing inline buttons are replaced
as a complete keyboard when editing an unmanaged post.
"""
from __future__ import annotations

import json
import logging
import re
from datetime import datetime, timezone
from typing import Any

from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputMediaAnimation,
    InputMediaAudio,
    InputMediaDocument,
    InputMediaPhoto,
    InputMediaVideo,
    LinkPreviewOptions,
    Message,
    Update,
)
from telegram.constants import ChatType, ParseMode
from telegram.error import BadRequest, TelegramError
from telegram.ext import (
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    ConversationHandler,
    MessageHandler,
    filters,
)

from config import OWNER_ID
from database import (
    db_get_managed_post,
    db_get_publisher_channels,
    db_set_post_reaction,
    db_toggle_publisher_channel,
    db_upsert_managed_post,
    db_upsert_publisher_channel,
)

logger = logging.getLogger(__name__)

MENU, WAIT_CHANNEL, CHOOSE_CHANNEL, CHOOSE_FORMAT, CHOOSE_TYPE = range(5)
WAIT_TEXT, WAIT_MEDIA, WAIT_POLL, OPTIONS, WAIT_BUTTONS, PREVIEW = range(5, 11)
WAIT_EDIT_TARGET, EDIT_MENU, WAIT_EDIT_TEXT, WAIT_EDIT_MEDIA, WAIT_EDIT_BUTTONS = range(11, 16)
REACTION_MENU = 16

CANCEL = "pub:cancel"
REACTIONS = {"thumbs_up": "👍", "heart": "❤️", "fire": "🔥", "clap": "👏", "heart_eyes": "😍", "laugh": "😂", "sad": "😢", "like": "♥️"}
REACTION_CHOICES = {key: emoji for key, emoji in REACTIONS.items() if key != "like"}
LINK_RE = re.compile(r"^(?:https?://)?(?:www\.)?t\.me/(?:c/)?([^/?#]+)/([0-9]+)(?:\?.*)?/?$", re.I)


def _is_owner(update: Update) -> bool:
    user = update.effective_user
    return bool(user and OWNER_ID and user.id == OWNER_ID)


def _cancel_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton("🔙 رجوع", callback_data="pub:back")]])


def _menu_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("إضافة قناة نشر", callback_data="pub:add_channel"),
         InlineKeyboardButton("قنوات النشر المرتبطة", callback_data="pub:channels")],
        [InlineKeyboardButton("إنشاء منشور", callback_data="pub:new"),
         InlineKeyboardButton("تعديل منشور سابق", callback_data="pub:edit")],
        [InlineKeyboardButton("🔙 رجوع", callback_data="pub:admin_back")],
    ])


def _channels_keyboard(channels: list[Any], select: bool = False) -> InlineKeyboardMarkup:
    rows = []
    for channel in channels:
        title = str(channel["title"] or channel["chat_id"])
        enabled = bool(channel["enabled"])
        eligible = bool(channel["can_post"]) and bool(channel["can_edit"])
        status = "جاهزة" if eligible else "صلاحيات ناقصة"
        action = "اختيار" if select else ("تعطيل" if enabled else "تفعيل")
        data = f"pub:channel:{channel['chat_id']}" if select else f"pub:toggle:{channel['chat_id']}"
        rows.append([InlineKeyboardButton(f"{action} · {status} · {title[:36]}", callback_data=data)])
    rows.append([InlineKeyboardButton("🔙 رجوع", callback_data="pub:back")])
    return InlineKeyboardMarkup(rows)


def _type_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("نص", callback_data="pub:type:text"),
         InlineKeyboardButton("صورة", callback_data="pub:type:photo")],
        [InlineKeyboardButton("فيديو", callback_data="pub:type:video"),
         InlineKeyboardButton("مستند", callback_data="pub:type:document")],
        [InlineKeyboardButton("استفتاء Poll", callback_data="pub:type:poll")],
        [InlineKeyboardButton("🔙 رجوع", callback_data="pub:back")],
    ])


def _format_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("HTML", callback_data="pub:format:HTML"),
         InlineKeyboardButton("MarkdownV2", callback_data="pub:format:MarkdownV2")],
        [InlineKeyboardButton("🔙 رجوع", callback_data="pub:back")],
    ])


def _format_intro() -> str:
    return (
        "اختر طريقة تنسيق النص أو الوصف.\n\n"
        "١) HTML — الأسهل، وهو الخيار الذي أنصح به.\n"
        "تكتب أوامر التنسيق على شكل وسوم تحيط بالكلمة.\n"
        "مثال مستقل: \u2066<b>نص عريض</b>\u2069\n\n"
        "٢) MarkdownV2 — يعتمد على رموز مختصرة.\n"
        "مثال مستقل: \u2066*نص عريض*\u2069\n"
        "هذا الخيار يحتاج انتباهًا؛ يجب وضع الشرطة العكسية قبل بعض الرموز الخاصة.\n\n"
        "إذا لم تكن معتادًا على MarkdownV2، اختر HTML."
    )


def _format_guide(mode: str) -> str:
    if mode == "HTML":
        return (
            "طريقة التنسيق المختارة: HTML\n\n"
            "اكتب النص العادي كما هو. ولإضافة تنسيق، ضع الوسم المناسب قبل النص وبعده:\n\n"
            "عريض — مثال مستقل:\n\u2066<b>نص عريض</b>\u2069\n\n"
            "مائل — مثال مستقل:\n\u2066<i>نص مائل</i>\u2069\n\n"
            "رابط بكلمة ظاهرة — مثال مستقل:\n"
            "\u2066<a href=\"https://example.com\">افتح الرابط</a>\u2069\n\n"
            "انسخ المثال المطلوب واستبدل الكلمات والرابط بقيمك.\n"
            "لا تستخدم نجمة Markdown للعريض في هذا الوضع.\n\n"
            "الآن اختر نوع المنشور:"
        )
    return (
        "طريقة التنسيق المختارة: MarkdownV2\n\n"
        "اكتب النص، وأحط الجزء المراد تنسيقه بالرمز المناسب:\n\n"
        "عريض — مثال مستقل:\n\u2066*نص عريض*\u2069\n\n"
        "مائل — مثال مستقل:\n\u2066_نص مائل_\u2069\n\n"
        "رابط بكلمة ظاهرة — مثال مستقل:\n"
        "\u2066[افتح الرابط](https://example.com)\u2069\n\n"
        "مهم: داخل النص، يجب وضع \\ قبل هذه الرموز إذا لم تكن جزءًا من التنسيق:\n"
        "\u2066_ * [ ] ( ) ~ ` > # + - = | { } . !\u2069\n"
        "لذلك قد يكون HTML أسهل إذا لم تكن معتادًا على هذه القاعدة.\n\n"
        "الآن اختر نوع المنشور:"
    )


def _post_publish_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("إنشاء منشور جديد", callback_data="pub:after_new")],
        [InlineKeyboardButton("إدارة القنوات", callback_data="pub:after_channels")],
        [InlineKeyboardButton("العودة إلى لوحة التحكم", callback_data="pub:after_admin")],
    ])


def _options_keyboard(draft: dict[str, Any]) -> InlineKeyboardMarkup:
    sound = "🔔 إشعارات: مفعّلة" if not draft["disable_notification"] else "🔕 إشعارات: صامتة"
    preview = "🔗 معاينة الروابط: مفعّلة" if not draft["disable_preview"] else "🔗 معاينة الروابط: مخفية"
    pin = "📌 تثبيت: نعم" if draft["pin"] else "📌 تثبيت: لا"
    reactions = "تفاعلات: مفعّلة" if draft["reactions"] else "تفاعلات: متوقفة"
    return InlineKeyboardMarkup([
        [InlineKeyboardButton(sound, callback_data="pub:option:sound"),
         InlineKeyboardButton(preview, callback_data="pub:option:preview")],
        [InlineKeyboardButton(pin, callback_data="pub:option:pin"),
         InlineKeyboardButton(reactions, callback_data="pub:option:reactions")],
        [InlineKeyboardButton("اختيار التفاعلات", callback_data="pub:reaction_menu")],
        [InlineKeyboardButton("إضافة/استبدال أزرار الروابط", callback_data="pub:buttons")],
        [InlineKeyboardButton("معاينة المنشور", callback_data="pub:preview")],
        [InlineKeyboardButton("🔙 رجوع", callback_data="pub:back")],
    ])


def _reaction_keyboard(draft):
    keys = draft.setdefault("reaction_keys", ["thumbs_up", "heart", "fire"])
    choices = list(REACTION_CHOICES.items())
    rows = [[InlineKeyboardButton(("✅ " if key in keys else "▫️ ") + emoji, callback_data="pub:reaction:" + key)
             for key, emoji in choices[:4]]]
    rows.append([InlineKeyboardButton(("✅ " if key in keys else "▫️ ") + emoji, callback_data="pub:reaction:" + key)
                 for key, emoji in choices[4:]])
    rows.append([InlineKeyboardButton("تحديد الكل", callback_data="pub:reaction_all"), InlineKeyboardButton("مسح", callback_data="pub:reaction_clear")])
    rows.append([InlineKeyboardButton("🔙 رجوع", callback_data="pub:back")])
    return InlineKeyboardMarkup(rows)


def _preview_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("نشر الآن", callback_data="pub:publish"),
         InlineKeyboardButton("تعديل المحتوى", callback_data="pub:revise")],
        [InlineKeyboardButton("تعديل الأزرار", callback_data="pub:buttons"),
         InlineKeyboardButton("الخيارات", callback_data="pub:options")],
        [InlineKeyboardButton("🔙 رجوع", callback_data="pub:back")],
    ])


def _edit_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("تعديل النص", callback_data="pub:edit:text"),
         InlineKeyboardButton("تعديل الوصف", callback_data="pub:edit:caption")],
        [InlineKeyboardButton("استبدال الوسائط", callback_data="pub:edit:media"),
         InlineKeyboardButton("استبدال الأزرار", callback_data="pub:edit:buttons")],
        [InlineKeyboardButton("🔙 رجوع", callback_data="pub:back")],
    ])


def _parse_url_buttons(raw: str) -> list[list[dict[str, str]]]:
    """Parse rows separated by newlines and buttons in a row separated by ';'."""
    if not raw.strip() or raw.strip().lower() in {"لا", "بدون", "حذف", "none", "remove"}:
        return []
    rows: list[list[dict[str, str]]] = []
    for line in raw.splitlines():
        buttons = []
        for item in line.split(";"):
            if " - " not in item:
                raise ValueError("اكتب كل زر هكذا: اسم الزر - https://example.com")
            label, url = (part.strip() for part in item.split(" - ", 1))
            if not label or len(label) > 64 or not re.match(r"^(https?://|tg://)", url, re.I):
                raise ValueError("تحقق من نص الزر والرابط؛ يجب أن يبدأ الرابط بـ https:// أو http:// أو tg://")
            buttons.append({"text": label, "url": url})
        if buttons:
            if len(buttons) > 8:
                raise ValueError("الحد الأقصى 8 أزرار في الصف الواحد.")
            rows.append(buttons)
    if len(rows) > 8:
        raise ValueError("الحد الأقصى 8 صفوف للأزرار.")
    return rows


def _keyboard_from_data(rows: list[list[dict[str, str]]], reaction_counts: dict[str, int] | None = None, reaction_keys: list[str] | None = None) -> InlineKeyboardMarkup | None:
    keyboard = [[InlineKeyboardButton(button["text"], url=button["url"]) for button in row] for row in rows]
    if reaction_counts is not None:
        keyboard.append([
            InlineKeyboardButton(f"{emoji} {reaction_counts.get(key, 0)}", callback_data=f"pr:{key}")
            for key, emoji in REACTIONS.items() if reaction_keys is None or key in reaction_keys
        ])
    return InlineKeyboardMarkup(keyboard) if keyboard else None


def _draft(context: ContextTypes.DEFAULT_TYPE) -> dict[str, Any]:
    return context.user_data.setdefault("publisher_draft", {
        "chat_id": None,
        "kind": None,
        "text": "",
        "caption": "",
        "parse_mode": "HTML",
        "media_file_id": None,
        "poll_question": "",
        "poll_options": [],
        "buttons": [],
        "reactions": False,
        "reaction_keys": ["thumbs_up", "heart", "fire"],
        "disable_notification": False,
        "disable_preview": False,
        "pin": False,
    })


async def _safe_edit(query, text: str, markup: InlineKeyboardMarkup | None = None) -> None:
    try:
        await query.edit_message_text(text, reply_markup=markup)
    except BadRequest as exc:
        if "Message is not modified" not in str(exc):
            raise


async def start_publisher(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not _is_owner(update):
        if update.callback_query:
            await update.callback_query.answer("هذه الميزة مخصصة لمالك البوت فقط.", show_alert=True)
        return ConversationHandler.END
    if update.callback_query:
        if update.callback_query.data == "pub:menu":
            from handlers.admin import push_admin_view_snapshot
            push_admin_view_snapshot(update.callback_query.message, context)
        await update.callback_query.answer()
        await _safe_edit(update.callback_query, "إدارة قنوات النشر والمنشورات:", _menu_keyboard())
    return MENU


async def _cancel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    context.user_data.pop("publisher_draft", None)
    context.user_data.pop("publisher_edit", None)
    if update.callback_query:
        await update.callback_query.answer("تم الإلغاء.")
        try:
            await update.callback_query.edit_message_text("تم إلغاء العملية. يمكنك بدء عملية جديدة من لوحة الإدارة.")
        except TelegramError:
            pass
    elif update.effective_message:
        await update.effective_message.reply_text("تم إلغاء العملية.")
    return ConversationHandler.END


async def _cancel_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Cancel this flow, then execute the project's normal command handler."""
    context.user_data.pop("publisher_draft", None)
    context.user_data.pop("publisher_edit", None)
    command = (update.effective_message.text or "").split()[0].split("@")[0].lower()
    try:
        if command == "/start":
            from handlers.user import cmd_start
            await cmd_start(update, context)
        elif command == "/help":
            from handlers.user import cmd_help
            await cmd_help(update, context)
        elif command == "/admin":
            from handlers.admin import cmd_admin
            await cmd_admin(update, context)
        else:
            from handlers.user import cancel_pending_admin_action
            await cancel_pending_admin_action(update, context)
    except Exception:
        logger.exception("Failed to route command after cancelling publisher flow")
    return ConversationHandler.END


async def _cancel_other_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Cancel publisher flow and preserve existing handling of non-publisher buttons."""
    context.user_data.pop("publisher_draft", None)
    context.user_data.pop("publisher_edit", None)
    try:
        from handlers.user import handle_callback
        await handle_callback(update, context)
    except Exception:
        logger.exception("Failed to route callback after cancelling publisher flow")
    return ConversationHandler.END


async def _refresh_rights(context: ContextTypes.DEFAULT_TYPE, chat_id: int) -> tuple[bool, bool, str]:
    chat = await context.bot.get_chat(chat_id)
    me = await context.bot.get_me()
    member = await context.bot.get_chat_member(chat_id, me.id)
    is_admin = getattr(member, "status", "") in ("administrator", "creator")
    creator = getattr(member, "status", "") == "creator"
    can_post = is_admin and (creator or bool(getattr(member, "can_post_messages", False)))
    can_edit = is_admin and (creator or bool(getattr(member, "can_edit_messages", False)))
    return can_post, can_edit, str(chat.title or chat_id)


async def callback_router(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    data = query.data or ""
    if not _is_owner(update):
        await query.answer("هذه الميزة مخصصة لمالك البوت فقط.", show_alert=True)
        return ConversationHandler.END
    if data == CANCEL:
        return await _cancel(update, context)
    if data in {"pub:after_new", "pub:after_channels", "pub:after_admin"}:
        await query.answer()
        # Keep the success notice in the chat, but remove its action buttons.
        try:
            await query.edit_message_reply_markup(reply_markup=None)
        except TelegramError:
            logger.info("Could not remove post-success buttons", exc_info=True)
        if data == "pub:after_new":
            context.user_data.pop("publisher_draft", None)
            context.user_data.pop("publisher_back_return", None)
            context.user_data.pop("publisher_options_previous", None)
            _draft(context)
            channels = [c for c in db_get_publisher_channels() if c["enabled"] and c["can_post"] and c["can_edit"]]
            if not channels:
                await query.message.reply_text(
                    "لا توجد قناة نشر مفعّلة ومستوفية للصلاحيات. أضف قناة من إدارة القنوات أولًا.",
                    reply_markup=_menu_keyboard(),
                )
                context.user_data["publisher_back_state"] = MENU
                return MENU
            await query.message.reply_text(
                "منشور جديد — اختر القناة المستهدفة:",
                reply_markup=_channels_keyboard(channels, select=True),
            )
            context.user_data["publisher_back_state"] = CHOOSE_CHANNEL
            context.user_data["publisher_content_previous"] = CHOOSE_TYPE
            return CHOOSE_CHANNEL
        if data == "pub:after_channels":
            await query.message.reply_text(
                "إدارة قنوات النشر — اختر قناة لتفعيلها أو تعطيلها:",
                reply_markup=_channels_keyboard(db_get_publisher_channels()),
            )
            context.user_data["publisher_back_state"] = MENU
            return MENU
        from handlers.admin import edit_admin_panel_message, restore_previous_admin_view
        if not await restore_previous_admin_view(query, context):
            await edit_admin_panel_message(query, update.effective_user.id)
        context.user_data.pop("publisher_draft", None)
        context.user_data.pop("publisher_edit", None)
        context.user_data.pop("publisher_back_state", None)
        context.user_data.pop("publisher_back_return", None)
        context.user_data.pop("publisher_options_previous", None)
        return ConversationHandler.END
    if data == "pub:admin_back":
        await query.answer()
        from handlers.admin import edit_admin_panel_message, restore_previous_admin_view
        if not await restore_previous_admin_view(query, context):
            await edit_admin_panel_message(query, update.effective_user.id)
        context.user_data.pop("publisher_draft", None)
        context.user_data.pop("publisher_edit", None)
        context.user_data.pop("publisher_back_state", None)
        context.user_data.pop("publisher_back_return", None)
        context.user_data.pop("publisher_options_previous", None)
        return ConversationHandler.END
    if data == "pub:back":
        await query.answer()
        target = context.user_data.get("publisher_back_state", CHOOSE_CHANNEL)
        # Return one step from the active prompt, preserving the same per-user draft.
        if target == WAIT_EDIT_TARGET:
            await _safe_edit(query, "إدارة قنوات النشر والمنشورات:", _menu_keyboard()); return MENU
        if target == EDIT_MENU:
            await _safe_edit(query, "أرسل رابط المنشور أو أعد توجيهه لتحديد الرسالة المراد تعديلها.", _cancel_keyboard()); context.user_data["publisher_back_state"] = WAIT_EDIT_TARGET; return WAIT_EDIT_TARGET
        if target == REACTION_MENU:
            await _safe_edit(query, "اضبط خيارات النشر:", _options_keyboard(_draft(context))); context.user_data["publisher_back_state"] = OPTIONS; return OPTIONS
        if target in (WAIT_EDIT_TEXT, WAIT_EDIT_MEDIA, WAIT_EDIT_BUTTONS):
            await _safe_edit(query, "اختر نوع التعديل للمنشور المحدد:", _edit_keyboard()); context.user_data["publisher_back_state"] = EDIT_MENU; return EDIT_MENU
        if target == CHOOSE_FORMAT:
            await _safe_edit(query, "اختر القناة المستهدفة:", _channels_keyboard([c for c in db_get_publisher_channels() if c["enabled"] and c["can_post"] and c["can_edit"]], select=True)); context.user_data["publisher_back_state"] = CHOOSE_CHANNEL; return CHOOSE_CHANNEL
        if target == CHOOSE_TYPE:
            await _safe_edit(query, _format_intro(), _format_keyboard()); context.user_data["publisher_back_state"] = CHOOSE_FORMAT; return CHOOSE_FORMAT
        if target in (WAIT_TEXT, WAIT_MEDIA, WAIT_POLL):
            if context.user_data.get("publisher_content_previous") == PREVIEW:
                await _safe_edit(query, "معاينة المنشور والإجراءات:", _preview_keyboard()); context.user_data["publisher_back_state"] = PREVIEW; return PREVIEW
            await _safe_edit(query, "اختر نوع المنشور:", _type_keyboard()); context.user_data["publisher_back_state"] = CHOOSE_TYPE; return CHOOSE_TYPE
        if target == OPTIONS:
            previous = context.user_data.get("publisher_options_previous")
            if previous == PREVIEW:
                await _safe_edit(query, "معاينة المنشور والإجراءات:", _preview_keyboard()); context.user_data["publisher_back_state"] = PREVIEW; return PREVIEW
            if previous == WAIT_BUTTONS:
                await _safe_edit(query, "أرسل الأزرار بصيغة: اسم الزر - الرابط. استخدم ; لفصل أزرار الصف الواحد، وسطرًا جديدًا لصف جديد.", _cancel_keyboard()); context.user_data["publisher_back_state"] = WAIT_BUTTONS; return WAIT_BUTTONS
            d = _draft(context)
            kind = d.get("kind")
            state = WAIT_TEXT if kind == "text" else WAIT_POLL if kind == "poll" else WAIT_MEDIA
            prompt = "أرسل نص المنشور:" if state == WAIT_TEXT else "أرسل سؤال الاستفتاء وخياراته، كل منها في سطر:" if state == WAIT_POLL else "أرسل الصورة/الفيديو/المستند مع الوصف إن رغبت:"
            await _safe_edit(query, prompt, _cancel_keyboard()); context.user_data["publisher_back_state"] = state; return state
        if target == WAIT_BUTTONS:
            parent = context.user_data.get("publisher_back_return", OPTIONS)
            if parent == PREVIEW:
                await _safe_edit(query, "معاينة المنشور والإجراءات:", _preview_keyboard()); context.user_data["publisher_back_state"] = PREVIEW; return PREVIEW
            await _safe_edit(query, "اضبط خيارات النشر:", _options_keyboard(_draft(context))); context.user_data["publisher_back_state"] = OPTIONS; return OPTIONS
        if target == PREVIEW:
            await _safe_edit(query, "اضبط خيارات النشر:", _options_keyboard(_draft(context))); context.user_data["publisher_back_state"] = OPTIONS; return OPTIONS
        await _safe_edit(query, "إدارة قنوات النشر والمنشورات:", _menu_keyboard()); return MENU
    if data.startswith("pub:reaction:"):
        key = data.rsplit(":", 1)[1]; draft = _draft(context); keys = draft.setdefault("reaction_keys", ["thumbs_up", "heart", "fire"])
        if key in REACTION_CHOICES:
            keys.remove(key) if key in keys else keys.append(key)
        draft["reactions"] = bool(keys)
        await query.answer(); await _safe_edit(query, "التفاعلات المختارة: " + (" ".join(REACTION_CHOICES[k] for k in keys if k in REACTION_CHOICES) if keys else "لا شيء"), _reaction_keyboard(draft)); context.user_data["publisher_back_state"] = REACTION_MENU; return REACTION_MENU
    if data == "pub:reaction_all":
        d=_draft(context); d["reaction_keys"]=list(REACTION_CHOICES); d["reactions"]=True; await query.answer(); await _safe_edit(query, "التفاعلات المختارة: " + " ".join(REACTION_CHOICES.values()), _reaction_keyboard(d)); context.user_data["publisher_back_state"] = REACTION_MENU; return REACTION_MENU
    if data == "pub:reaction_clear":
        d=_draft(context); d["reaction_keys"]=[]; d["reactions"]=False; await query.answer(); await _safe_edit(query, "لم يتم اختيار تفاعلات.", _reaction_keyboard(d)); context.user_data["publisher_back_state"] = REACTION_MENU; return REACTION_MENU
    if data == "pub:reaction_menu":
        d=_draft(context); await query.answer(); await _safe_edit(query, "اختر التفاعلات التي تظهر أسفل المنشور. المختار: " + " ".join(REACTION_CHOICES[k] for k in d.get("reaction_keys", []) if k in REACTION_CHOICES), _reaction_keyboard(d)); context.user_data["publisher_back_state"] = REACTION_MENU; return REACTION_MENU
    if data == "pub:manage":
        return await start_publisher(update, context)
    if data.startswith("pr:"):
        await query.answer("هذه معاينة فقط؛ التفاعلات تُسجّل بعد النشر.")
        context.user_data["publisher_back_state"] = PREVIEW; return PREVIEW
    await query.answer()
    if data == "pub:add_channel":
        await _safe_edit(query, "أرسل معرّف القناة أو @username. يجب أن يكون البوت مشرفًا مع صلاحية النشر وتعديل الرسائل.", _cancel_keyboard())
        context.user_data["publisher_back_state"] = WAIT_CHANNEL
        return WAIT_CHANNEL
    if data == "pub:channels":
        channels = db_get_publisher_channels()
        await _safe_edit(query, "قنوات النشر المسجلة. الحالة تُعرض بحسب الصلاحيات التي تحققت عند الربط؛ يعيد البوت التحقق قبل النشر.", _channels_keyboard(channels))
        context.user_data["publisher_back_state"] = MENU
        return MENU
    if data.startswith("pub:toggle:"):
        try:
            chat_id = int(data.rsplit(":", 1)[1])
            enabled = db_toggle_publisher_channel(chat_id)
            await _safe_edit(query, "تم " + ("تفعيل" if enabled else "تعطيل") + " قناة النشر.", _channels_keyboard(db_get_publisher_channels()))
            context.user_data["publisher_back_state"] = MENU
        except (ValueError, KeyError):
            await _safe_edit(query, "تعذر تحديث القناة.", _menu_keyboard())
        return MENU
    if data == "pub:new":
        context.user_data.pop("publisher_draft", None)
        context.user_data.pop("publisher_back_return", None)
        context.user_data.pop("publisher_options_previous", None)
        context.user_data["publisher_content_previous"] = CHOOSE_TYPE
        _draft(context)
        channels = [c for c in db_get_publisher_channels() if c["enabled"] and c["can_post"] and c["can_edit"]]
        if not channels:
            await _safe_edit(query, "لا توجد قناة مفعّلة مستوفية لصلاحيات النشر والتعديل. أضف قناة أولًا.", _menu_keyboard())
            return MENU
        await _safe_edit(query, "اختر القناة المستهدفة:", _channels_keyboard(channels, select=True))
        context.user_data["publisher_back_state"] = CHOOSE_CHANNEL; return CHOOSE_CHANNEL
    if data.startswith("pub:channel:"):
        try:
            chat_id = int(data.rsplit(":", 1)[1])
            can_post, can_edit, title = await _refresh_rights(context, chat_id)
            if not can_post or not can_edit:
                await _safe_edit(query, f"القناة {title} لا تملك الآن صلاحيات النشر والتعديل المطلوبة. تحقق من صلاحيات البوت.", _menu_keyboard())
                return MENU
            draft = _draft(context)
            draft["chat_id"] = chat_id
            await _safe_edit(query, f"تم اختيار القناة: {title}\n\n{_format_intro()}", _format_keyboard())
            context.user_data["publisher_back_state"] = CHOOSE_FORMAT; return CHOOSE_FORMAT
        except (ValueError, TelegramError) as exc:
            logger.info("Channel rights check failed: %s", exc)
            await _safe_edit(query, "تعذر التحقق من القناة. تأكد من معرفها وأن البوت ما زال مشرفًا.", _menu_keyboard())
            return MENU
    if data.startswith("pub:format:"):
        mode = data.split(":", 2)[2]
        _draft(context)["parse_mode"] = mode
        await _safe_edit(query, _format_guide(mode), _type_keyboard())
        context.user_data["publisher_back_state"] = CHOOSE_TYPE; return CHOOSE_TYPE
    if data.startswith("pub:type:"):
        draft = _draft(context)
        kind = data.split(":", 2)[2]
        draft["kind"] = kind
        context.user_data["publisher_content_previous"] = CHOOSE_TYPE
        prompts = {
            "text": "أرسل نص المنشور. يمكنك استخدام HTML أو MarkdownV2 بحسب التنسيق الذي اخترته.",
            "photo": "أرسل صورة، ويمكن إضافة وصف في تعليق الصورة.",
            "video": "أرسل فيديو، ويمكن إضافة وصف.",
            "document": "أرسل ملفًا/مستندًا، ويمكن إضافة وصف.",
            "poll": "أرسل سؤال الاستفتاء في السطر الأول، وكل خيار في سطر مستقل بعده (من خيارين إلى 12). هذه معاينة نصية وليست استفتاءً حيًا.",
        }
        await _safe_edit(query, prompts.get(kind, "نوع محتوى غير معروف."), _cancel_keyboard())
        if kind == "text":
            context.user_data["publisher_back_state"] = WAIT_TEXT; return WAIT_TEXT
        if kind == "poll":
            context.user_data["publisher_back_state"] = WAIT_POLL; return WAIT_POLL
        context.user_data["publisher_back_state"] = WAIT_MEDIA; return WAIT_MEDIA
    if data.startswith("pub:option:"):
        draft = _draft(context)
        option = data.split(":", 2)[2]
        field = {"sound": "disable_notification", "preview": "disable_preview", "pin": "pin", "reactions": "reactions"}.get(option)
        if field:
            draft[field] = not draft[field]
            if option == "reactions" and draft[field] and not draft.get("reaction_keys"):
                draft["reaction_keys"] = ["thumbs_up", "heart", "fire"]
        await _safe_edit(query, "اضبط الخيارات ثم اختر المعاينة:", _options_keyboard(draft))
        context.user_data["publisher_back_state"] = OPTIONS; return OPTIONS
    if data == "pub:options":
        context.user_data["publisher_back_return"] = PREVIEW
        context.user_data["publisher_options_previous"] = PREVIEW
        await _safe_edit(query, "اضبط خيارات النشر:", _options_keyboard(_draft(context)))
        context.user_data["publisher_back_state"] = OPTIONS; return OPTIONS
    if data == "pub:buttons":
        context.user_data["publisher_back_return"] = context.user_data.get("publisher_back_state", OPTIONS)
        await _safe_edit(query, "أرسل الأزرار: كل زر بصيغة (اسم الزر - https://example.com). افصل أزرار الصف الواحد بفاصلة منقوطة ; واجعل كل صف في سطر. أرسل «بدون» لإزالة الأزرار.", _cancel_keyboard())
        context.user_data["publisher_back_state"] = WAIT_BUTTONS; return WAIT_BUTTONS
    if data == "pub:preview":
        await _send_preview(update, context)
        context.user_data["publisher_back_state"] = PREVIEW; return PREVIEW
    if data == "pub:revise":
        context.user_data["publisher_back_return"] = PREVIEW
        context.user_data["publisher_content_previous"] = PREVIEW
        draft = _draft(context)
        kind = draft.get("kind")
        if kind == "text":
            await _safe_edit(query, "أرسل النص الجديد:", _cancel_keyboard())
            context.user_data["publisher_back_state"] = WAIT_TEXT; return WAIT_TEXT
        if kind == "poll":
            await _safe_edit(query, "أرسل سؤال الاستفتاء في السطر الأول، وكل خيار في سطر مستقل:", _cancel_keyboard())
            context.user_data["publisher_back_state"] = WAIT_POLL; return WAIT_POLL
        await _safe_edit(query, "أرسل الوسيط مجددًا (صورة/فيديو/مستند)، ويمكن إرفاق وصف جديد:", _cancel_keyboard())
        context.user_data["publisher_back_state"] = WAIT_MEDIA; return WAIT_MEDIA
    if data == "pub:publish":
        return await _publish(update, context)
    if data == "pub:edit":
        await _safe_edit(query, "أرسل رابط منشور مثل https://t.me/channel/123 أو أعد توجيه المنشور إلى البوت. ملاحظة: رابط المنشور يحدد الرسالة فقط؛ واجهة Bot API لا تتيح قراءة منشور عشوائي أو أزراره قبل التعديل.", _cancel_keyboard())
        context.user_data["publisher_back_state"] = WAIT_EDIT_TARGET; return WAIT_EDIT_TARGET
    if data.startswith("pub:edit:"):
        action = data.rsplit(":", 1)[1]
        context.user_data["publisher_edit_action"] = action
        if action in ("text", "caption"):
            await _safe_edit(query, "أرسل النص/الوصف الجديد. إذا كان المنشور غير منشأ بهذا البوت فسيستخدم HTML؛ قد يرفض Telegram الصياغة غير الصحيحة.", _cancel_keyboard())
            context.user_data["publisher_back_state"] = WAIT_EDIT_TEXT; return WAIT_EDIT_TEXT
        if action == "media":
            await _safe_edit(query, "أرسل صورة أو فيديو أو مستندًا بديلًا. لا يمكن تغيير نوع الرسالة النصية إلى وسيط، أو العكس، إلا إذا سمحت قيود Telegram بذلك.", _cancel_keyboard())
            context.user_data["publisher_back_state"] = WAIT_EDIT_MEDIA; return WAIT_EDIT_MEDIA
        if action == "buttons":
            await _safe_edit(query, "أرسل لوحة الأزرار الجديدة كاملة: كل زر بصيغة (اسم الزر - الرابط)، وافصل أزرار الصف بـ ; واجعل كل صف في سطر. أضف سطرًا مستقلًا «تفاعلات» لإظهار أزرار التفاعل. أرسل «بدون» لإزالة كامل اللوحة. لا يستطيع Telegram إرجاع أزرار منشور خارجي، لذا ستُستبدل اللوحة كاملة.", _cancel_keyboard())
            context.user_data["publisher_back_state"] = WAIT_EDIT_BUTTONS; return WAIT_EDIT_BUTTONS
    await _safe_edit(query, "انتهت صلاحية هذه الخطوة؛ افتح إدارة القنوات مجددًا.", _menu_keyboard())
    return MENU


async def receive_channel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not _is_owner(update):
        return ConversationHandler.END
    raw = (update.effective_message.text or "").strip()
    try:
        chat_id: int | str = int(raw) if raw.lstrip("-").isdigit() else raw
        chat = await context.bot.get_chat(chat_id)
        if chat.type != ChatType.CHANNEL:
            await update.effective_message.reply_text("المعرّف ليس قناة Telegram. أرسل @username أو chat ID لقناة.", reply_markup=_cancel_keyboard())
            return WAIT_CHANNEL
        can_post, can_edit, title = await _refresh_rights(context, chat.id)
        if not can_post or not can_edit:
            await update.effective_message.reply_text(
                "لم تُربط القناة: يجب أن يكون البوت مشرفًا وأن يمتلك صلاحية نشر الرسائل وتعديلها. صلاحية الحظر وحدها لا تكفي.",
                reply_markup=_cancel_keyboard(),
            )
            return WAIT_CHANNEL
        db_upsert_publisher_channel(chat.id, title, chat.username or "", True, can_post, can_edit)
        await update.effective_message.reply_text(f"تم ربط قناة النشر بنجاح: {title}", reply_markup=_menu_keyboard())
        return MENU
    except TelegramError as exc:
        logger.info("Unable to add publisher channel: %s", exc)
        await update.effective_message.reply_text("تعذر الوصول إلى القناة. تحقق من المعرّف ومن إضافة البوت مشرفًا، ثم أعد المحاولة.", reply_markup=_cancel_keyboard())
        return WAIT_CHANNEL


async def receive_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    draft = _draft(context)
    draft["text"] = update.effective_message.text or ""
    draft["caption"] = ""
    await update.effective_message.reply_text("تم حفظ النص. اضبط خيارات النشر:", reply_markup=_options_keyboard(draft))
    context.user_data["publisher_options_previous"] = WAIT_TEXT
    context.user_data["publisher_back_state"] = OPTIONS; return OPTIONS


async def receive_media(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    msg = update.effective_message
    draft = _draft(context)
    try:
        if msg.photo:
            draft["kind"] = "photo"
            draft["media_file_id"] = msg.photo[-1].file_id
        elif msg.video:
            draft["kind"] = "video"
            draft["media_file_id"] = msg.video.file_id
        elif msg.document:
            draft["kind"] = "document"
            draft["media_file_id"] = msg.document.file_id
        else:
            await msg.reply_text("أرسل صورة أو فيديو أو مستندًا فقط.", reply_markup=_cancel_keyboard())
            context.user_data["publisher_back_state"] = WAIT_MEDIA; return WAIT_MEDIA
        draft["caption"] = msg.caption or ""
        await msg.reply_text("تم استلام الوسيط. اضبط خيارات النشر:", reply_markup=_options_keyboard(draft))
        context.user_data["publisher_options_previous"] = WAIT_MEDIA
        context.user_data["publisher_back_state"] = OPTIONS; return OPTIONS
    except Exception:
        logger.exception("Could not read publisher media")
        await msg.reply_text("حدث خطأ أثناء استلام الوسيط؛ أعد إرساله أو ألغِ العملية.", reply_markup=_cancel_keyboard())
        context.user_data["publisher_back_state"] = WAIT_MEDIA; return WAIT_MEDIA


async def receive_poll(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    lines = [line.strip() for line in (update.effective_message.text or "").splitlines() if line.strip()]
    if len(lines) < 3 or len(lines) > 13:
        await update.effective_message.reply_text("يجب كتابة سؤال ثم خيارين على الأقل، وبحد أقصى 12 خيارًا. أرسل كل خيار بسطر.", reply_markup=_cancel_keyboard())
        context.user_data["publisher_back_state"] = WAIT_POLL; return WAIT_POLL
    if len(lines[0]) > 300 or any(len(option) > 100 for option in lines[1:]):
        await update.effective_message.reply_text("حد السؤال 300 حرف، وحد كل خيار 100 حرف. قصّر النص ثم أرسله مجددًا.", reply_markup=_cancel_keyboard())
        context.user_data["publisher_back_state"] = WAIT_POLL; return WAIT_POLL
    draft = _draft(context)
    draft["poll_question"], draft["poll_options"] = lines[0], lines[1:]
    await update.effective_message.reply_text("تم حفظ الاستفتاء. اضبط خيارات النشر:", reply_markup=_options_keyboard(draft))
    context.user_data["publisher_options_previous"] = WAIT_POLL
    context.user_data["publisher_back_state"] = OPTIONS; return OPTIONS


async def receive_buttons(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    try:
        rows = _parse_url_buttons(update.effective_message.text or "")
    except ValueError as exc:
        await update.effective_message.reply_text(str(exc), reply_markup=_cancel_keyboard())
        context.user_data["publisher_back_state"] = WAIT_BUTTONS; return WAIT_BUTTONS
    _draft(context)["buttons"] = rows
    await update.effective_message.reply_text("تم حفظ الأزرار. اضبط بقية الخيارات أو اعرض المعاينة:", reply_markup=_options_keyboard(_draft(context)))
    context.user_data["publisher_options_previous"] = WAIT_BUTTONS
    context.user_data["publisher_back_state"] = OPTIONS; return OPTIONS


async def _send_preview(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    draft = _draft(context)
    owner_id = update.effective_user.id
    markup = _keyboard_from_data(draft["buttons"], {} if draft["reactions"] else None, draft.get("reaction_keys"))
    common = {"chat_id": owner_id, "reply_markup": markup, "disable_notification": True}
    try:
        if draft["kind"] == "text":
            await context.bot.send_message(
                **common, text=draft["text"], parse_mode=draft["parse_mode"],
                link_preview_options=LinkPreviewOptions(is_disabled=draft["disable_preview"]),
            )
        elif draft["kind"] in ("photo", "video", "document"):
            method = {"photo": context.bot.send_photo, "video": context.bot.send_video, "document": context.bot.send_document}[draft["kind"]]
            await method(
                **common, **{draft["kind"]: draft["media_file_id"]}, caption=draft["caption"],
                parse_mode=draft["parse_mode"],
            )
        elif draft["kind"] == "poll":
            text = "معاينة نصية للاستفتاء (ليست Poll حيًا):\n\n" + draft["poll_question"] + "\n" + "\n".join(f"{i}. {option}" for i, option in enumerate(draft["poll_options"], 1))
            await context.bot.send_message(**common, text=text)
        await context.bot.send_message(chat_id=owner_id, text="هذه معاينة توضيحية، وليست منشورًا بالقناة. اختر الإجراء:", reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("نشر الآن", callback_data="pub:publish"), InlineKeyboardButton("تعديل المحتوى", callback_data="pub:revise")],
            [InlineKeyboardButton("تعديل الأزرار", callback_data="pub:buttons"), InlineKeyboardButton("الخيارات", callback_data="pub:options")],
            [InlineKeyboardButton("🔙 رجوع", callback_data="pub:back")],
        ]))
    except (BadRequest, TelegramError) as exc:
        logger.info("Publisher preview failed: %s", exc)
        await update.effective_message.reply_text(
            f"لم يستطع Telegram إنشاء المعاينة. راجع التنسيق أو المحتوى ثم عدّله. التفاصيل: {str(exc)[:250]}",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("تعديل المحتوى", callback_data="pub:revise"), InlineKeyboardButton("🔙 رجوع", callback_data="pub:back")]]),
        )


async def _publish(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    draft = _draft(context)
    chat_id = int(draft["chat_id"])
    sent = None
    try:
        can_post, can_edit, title = await _refresh_rights(context, chat_id)
        if not can_post or not can_edit:
            await query.edit_message_text("توقفت العملية: فقد البوت صلاحية النشر أو التعديل في القناة. لم يُنشر المحتوى.")
            context.user_data.pop("publisher_draft", None)
            return ConversationHandler.END
        markup = _keyboard_from_data(draft["buttons"], {} if draft["reactions"] else None, draft.get("reaction_keys"))
        common = {"chat_id": chat_id, "disable_notification": draft["disable_notification"], "reply_markup": markup}
        kind = draft["kind"]
        if kind == "text":
            sent = await context.bot.send_message(
                **common, text=draft["text"], parse_mode=draft["parse_mode"],
                link_preview_options=LinkPreviewOptions(is_disabled=draft["disable_preview"]),
            )
        elif kind in ("photo", "video", "document"):
            method = {"photo": context.bot.send_photo, "video": context.bot.send_video, "document": context.bot.send_document}[kind]
            sent = await method(**common, **{kind: draft["media_file_id"]}, caption=draft["caption"], parse_mode=draft["parse_mode"])
        elif kind == "poll":
            sent = await context.bot.send_poll(
                **common, question=draft["poll_question"], options=draft["poll_options"],
            )
        else:
            raise ValueError("نوع المنشور غير مدعوم")
        buttons_json = json.dumps(draft["buttons"], ensure_ascii=False)
        db_upsert_managed_post(
            chat_id=chat_id, message_id=sent.message_id, kind=kind,
            text=draft["text"], caption=draft["caption"], parse_mode=draft["parse_mode"],
            media_file_id=draft["media_file_id"] or "", buttons_json=buttons_json,
            reactions_enabled=bool(draft["reactions"]),
            reaction_keys_json=json.dumps(draft.get("reaction_keys", [])),
        )
        pin_result = "لم يُطلب تثبيت المنشور."
        if draft["pin"]:
            try:
                await context.bot.pin_chat_message(chat_id=chat_id, message_id=sent.message_id, disable_notification=draft["disable_notification"])
                pin_result = "تم تثبيت المنشور."
            except TelegramError as pin_exc:
                logger.info("Post was published but could not be pinned: %s", pin_exc)
                pin_result = "تعذر تثبيت المنشور؛ تحقق من صلاحيات البوت."
        try:
            sent_chat = await context.bot.get_chat(chat_id)
            link = f"https://t.me/{sent_chat.username}/{sent.message_id}" if sent_chat.username else None
        except TelegramError:
            link = None
        notice = f"✅ تم نشر المنشور بنجاح\nالقناة: \u2066{title}\u2069\n{pin_result}"
        if link:
            notice += f"\n\nرابط المنشور:\n\u2066{link}\u2069"
        else:
            notice += (
                f"\n\nمعرّف القناة:\n\u2066{chat_id}\u2069"
                f"\nرقم الرسالة:\n\u2066{sent.message_id}\u2069"
            )
        await query.edit_message_text(notice, reply_markup=_post_publish_keyboard())
        context.user_data.pop("publisher_draft", None)
        return ConversationHandler.END
    except Exception as exc:
        logger.exception("Channel post failed")
        if sent is not None:
            context.user_data.pop("publisher_draft", None)
            confirmation = (
                f"تم نشر المنشور في القناة (chat_id={chat_id}) ورقم الرسالة {sent.message_id}، "
                "لكن تعذر حفظ بعض بياناته أو تحديث رسالة التأكيد. لا تضغط نشر مرة أخرى حتى لا يتكرر المنشور."
            )
            try:
                await context.bot.send_message(chat_id=update.effective_user.id, text=confirmation)
            except TelegramError:
                pass
            return ConversationHandler.END
        try:
            await query.edit_message_text(f"لم يتم النشر. تحقق من الصلاحيات والتنسيق ونوع المحتوى.\nالتفاصيل: {str(exc)[:250]}", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("الخيارات", callback_data="pub:options"), InlineKeyboardButton("🔙 رجوع", callback_data="pub:back")]]))
        except TelegramError:
            pass
        context.user_data["publisher_back_state"] = OPTIONS; return OPTIONS


def _parse_target_link(raw: str) -> tuple[int | str, int] | None:
    match = LINK_RE.match(raw.strip().replace("https://", "https://"))
    if not match:
        return None
    chat_part, message_part = match.groups()
    message_id = int(message_part)
    if chat_part.isdigit() and "/c/" in raw:
        return int("-100" + chat_part), message_id
    if chat_part.startswith("-") and chat_part.lstrip("-").isdigit():
        return int(chat_part), message_id
    return "@" + chat_part.lstrip("@"), message_id


async def receive_edit_target(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    message: Message = update.effective_message
    target: tuple[int | str, int] | None = None
    origin = getattr(message, "forward_origin", None)
    if origin and getattr(origin, "type", "") == "channel":
        target = (origin.chat.id, origin.message_id)
    elif getattr(message, "forward_from_chat", None) and getattr(message, "forward_from_message_id", None):
        target = (message.forward_from_chat.id, message.forward_from_message_id)
    elif message.text:
        target = _parse_target_link(message.text)
    if not target:
        await message.reply_text("لم أتعرف على رابط منشور صالح أو رسالة مُعاد توجيهها من قناة. أرسل مثل https://t.me/channel/123 أو أعد التوجيه مجددًا.", reply_markup=_cancel_keyboard())
        context.user_data["publisher_back_state"] = WAIT_EDIT_TARGET; return WAIT_EDIT_TARGET
    chat_ref, message_id = target
    try:
        chat = await context.bot.get_chat(chat_ref)
        me = await context.bot.get_me()
        member = await context.bot.get_chat_member(chat.id, me.id)
        status = getattr(member, "status", "")
        is_creator = status == "creator"
        if status not in ("administrator", "creator"):
            raise ValueError("bot_not_admin")
        if chat.type == ChatType.CHANNEL and not (
            is_creator or bool(getattr(member, "can_edit_messages", False))
        ):
            raise ValueError("bot_cannot_edit_channel_posts")
        context.user_data["publisher_edit"] = {"chat_id": chat.id, "message_id": message_id, "title": chat.title or str(chat.id)}
        record = db_get_managed_post(chat.id, message_id)
        if record:
            context.user_data["publisher_edit"]["record"] = dict(record)
        elif origin:
            # The forwarded copy can supply its caption/media for this editing
            # session even though a link alone cannot retrieve channel history.
            forwarded_kind = "text"
            forwarded_file_id = ""
            if message.photo:
                forwarded_kind, forwarded_file_id = "photo", message.photo[-1].file_id
            elif message.video:
                forwarded_kind, forwarded_file_id = "video", message.video.file_id
            elif message.document:
                forwarded_kind, forwarded_file_id = "document", message.document.file_id
            elif message.animation:
                forwarded_kind, forwarded_file_id = "animation", message.animation.file_id
            elif message.audio:
                forwarded_kind, forwarded_file_id = "audio", message.audio.file_id
            context.user_data["publisher_edit"]["record"] = {
                "kind": forwarded_kind,
                "text": message.text or "",
                "caption": message.caption or "",
                "parse_mode": "HTML",
                "media_file_id": forwarded_file_id,
                "buttons_json": "[]",
                "reactions_enabled": 0,
            }
        await message.reply_text(
            f"تم تحديد الرسالة {message_id} في القناة {chat.title or chat.id}. اختر نوع التعديل.\n"
            "تنبيه: يستطيع Telegram رفض تعديل رسالة ليست من إنشاء البوت أو لا تسمح صلاحياته بتعديلها.",
            reply_markup=_edit_keyboard(),
        )
        context.user_data["publisher_back_state"] = EDIT_MENU; return EDIT_MENU
    except (TelegramError, ValueError) as exc:
        logger.info("Could not identify edit target: %s", exc)
        await message.reply_text("تعذر الوصول إلى القناة أو لا يمكن للبوت إدارتها. تحقق من صلاحية البوت ومصدر الرابط/التحويل.", reply_markup=_cancel_keyboard())
        context.user_data["publisher_back_state"] = WAIT_EDIT_TARGET; return WAIT_EDIT_TARGET


async def receive_edit_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    target = context.user_data.get("publisher_edit")
    if not target:
        await update.effective_message.reply_text("انتهت بيانات الرسالة المستهدفة. أعد إدخال الرابط.", reply_markup=_cancel_keyboard())
        context.user_data["publisher_back_state"] = WAIT_EDIT_TARGET; return WAIT_EDIT_TARGET
    action = context.user_data.get("publisher_edit_action", "text")
    record = target.get("record") or {}
    mode = record.get("parse_mode") or ParseMode.HTML
    text = update.effective_message.text or ""
    try:
        if action == "caption":
            edited = await context.bot.edit_message_caption(chat_id=target["chat_id"], message_id=target["message_id"], caption=text, parse_mode=mode)
            kind = record.get("kind", "unknown")
            caption, body = text, record.get("text", "")
        else:
            edited = await context.bot.edit_message_text(chat_id=target["chat_id"], message_id=target["message_id"], text=text, parse_mode=mode)
            kind, body, caption = "text", text, ""
        db_upsert_managed_post(
            target["chat_id"], target["message_id"], kind,
            body, caption, mode, record.get("media_file_id", ""),
            record.get("buttons_json", "[]"), bool(record.get("reactions_enabled", 0)), record.get("reaction_keys_json", "[]"),
        )
        await update.effective_message.reply_text("تم تعديل المنشور بنجاح.", reply_markup=_menu_keyboard())
        context.user_data.pop("publisher_edit", None)
        context.user_data["publisher_back_state"] = MENU
        return MENU
    except (BadRequest, TelegramError) as exc:
        logger.info("Post text/caption edit failed: %s", exc)
        await update.effective_message.reply_text(f"تعذر تعديل النص/الوصف. قد لا يتوافق نوع الرسالة أو التنسيق أو الصلاحيات.\nالتفاصيل: {str(exc)[:220]}", reply_markup=_cancel_keyboard())
        context.user_data["publisher_back_state"] = WAIT_EDIT_TEXT; return WAIT_EDIT_TEXT


async def receive_edit_media(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    target = context.user_data.get("publisher_edit")
    msg = update.effective_message
    if not target:
        await msg.reply_text("انتهت بيانات الرسالة المستهدفة.", reply_markup=_cancel_keyboard())
        context.user_data["publisher_back_state"] = WAIT_EDIT_TARGET; return WAIT_EDIT_TARGET
    record = target.get("record") or {}
    caption = record.get("caption", "")
    mode = record.get("parse_mode") or ParseMode.HTML
    try:
        if msg.photo:
            media = InputMediaPhoto(media=msg.photo[-1].file_id, caption=caption, parse_mode=mode)
            file_id, kind = msg.photo[-1].file_id, "photo"
        elif msg.video:
            media = InputMediaVideo(media=msg.video.file_id, caption=caption, parse_mode=mode)
            file_id, kind = msg.video.file_id, "video"
        elif msg.document:
            media = InputMediaDocument(media=msg.document.file_id, caption=caption, parse_mode=mode)
            file_id, kind = msg.document.file_id, "document"
        elif msg.animation:
            media = InputMediaAnimation(media=msg.animation.file_id, caption=caption, parse_mode=mode)
            file_id, kind = msg.animation.file_id, "animation"
        elif msg.audio:
            media = InputMediaAudio(media=msg.audio.file_id, caption=caption, parse_mode=mode)
            file_id, kind = msg.audio.file_id, "audio"
        else:
            await msg.reply_text("أرسل صورة أو فيديو أو مستندًا أو صوتًا/رسومًا متحركة.", reply_markup=_cancel_keyboard())
            context.user_data["publisher_back_state"] = WAIT_EDIT_MEDIA; return WAIT_EDIT_MEDIA
        await context.bot.edit_message_media(chat_id=target["chat_id"], message_id=target["message_id"], media=media)
        db_upsert_managed_post(target["chat_id"], target["message_id"], kind, "", caption, mode, file_id, record.get("buttons_json", "[]"), bool(record.get("reactions_enabled", 0)), record.get("reaction_keys_json", "[]"))
        await msg.reply_text("تم استبدال الوسيط بنجاح.", reply_markup=_menu_keyboard())
        context.user_data.pop("publisher_edit", None)
        context.user_data["publisher_back_state"] = MENU
        return MENU
    except (BadRequest, TelegramError) as exc:
        logger.info("Media edit failed: %s", exc)
        await msg.reply_text(f"تعذر استبدال الوسيط. قد لا يسمح نوع الرسالة أو صلاحيات البوت بذلك.\nالتفاصيل: {str(exc)[:220]}", reply_markup=_cancel_keyboard())
        context.user_data["publisher_back_state"] = WAIT_EDIT_MEDIA; return WAIT_EDIT_MEDIA


async def receive_edit_buttons(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    target = context.user_data.get("publisher_edit")
    if not target:
        await update.effective_message.reply_text("انتهت بيانات الرسالة المستهدفة.", reply_markup=_cancel_keyboard())
        context.user_data["publisher_back_state"] = WAIT_EDIT_TARGET; return WAIT_EDIT_TARGET
    try:
        raw_lines = (update.effective_message.text or "").splitlines()
        reaction_enabled = any(line.strip().lower() in {"تفاعلات", "+reactions", "reactions"} for line in raw_lines)
        button_lines = [line for line in raw_lines if line.strip().lower() not in {"تفاعلات", "+reactions", "reactions"}]
        button_text = "\n".join(button_lines).strip()
        rows = _parse_url_buttons(button_text)
        record = target.get("record") or {}
        try:
            reaction_keys = json.loads(record.get("reaction_keys_json") or "[]")
        except (TypeError, json.JSONDecodeError):
            reaction_keys = []
        if reaction_enabled and not reaction_keys:
            reaction_keys = ["like", "heart", "fire"]
        markup = _keyboard_from_data(rows, {} if reaction_enabled else None, reaction_keys)
        await context.bot.edit_message_reply_markup(chat_id=target["chat_id"], message_id=target["message_id"], reply_markup=markup)
        db_upsert_managed_post(
            target["chat_id"], target["message_id"], record.get("kind", "unknown"),
            record.get("text", ""), record.get("caption", ""), record.get("parse_mode", "HTML"),
            record.get("media_file_id", ""), json.dumps(rows, ensure_ascii=False), reaction_enabled,
            json.dumps(reaction_keys if reaction_enabled else [], ensure_ascii=False),
        )
        await update.effective_message.reply_text("تم استبدال لوحة الأزرار كاملة." + (" وأُضيفت أزرار التفاعل." if reaction_enabled else ""), reply_markup=_menu_keyboard())
        context.user_data.pop("publisher_edit", None)
        context.user_data["publisher_back_state"] = MENU
        return MENU
    except (ValueError, BadRequest, TelegramError) as exc:
        await update.effective_message.reply_text(f"تعذر تعديل الأزرار: {str(exc)[:220]}", reply_markup=_cancel_keyboard())
        context.user_data["publisher_back_state"] = WAIT_EDIT_BUTTONS; return WAIT_EDIT_BUTTONS


async def handle_post_reaction(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not query or not query.message or not update.effective_user:
        return
    key = (query.data or "").split(":", 1)[-1]
    if key not in REACTIONS:
        await query.answer()
        return
    answered = False
    try:
        record = db_get_managed_post(query.message.chat.id, query.message.message_id)
        if not record or not record["reactions_enabled"]:
            await query.answer("هذا التفاعل غير متاح لهذا المنشور.", show_alert=True)
            return
        try:
            configured = json.loads(record["reaction_keys_json"] or "[]")
        except (KeyError, TypeError, json.JSONDecodeError):
            configured = []
        if not configured:
            configured = ["like", "heart", "fire"]
        if key not in configured:
            await query.answer("هذا التفاعل غير مفعّل لهذا المنشور.", show_alert=True)
            return
        counts = db_set_post_reaction(query.message.chat.id, query.message.message_id, update.effective_user.id, key)
        await query.answer("تم تسجيل تفاعلك.")
        answered = True
        buttons = json.loads(record["buttons_json"] or "[]")
        markup = _keyboard_from_data(buttons, counts, configured)
        await context.bot.edit_message_reply_markup(chat_id=query.message.chat.id, message_id=query.message.message_id, reply_markup=markup)
    except Exception as exc:
        logger.exception("Could not process post reaction: %s", exc)
        if not answered:
            try:
                await query.answer("تعذر تسجيل التفاعل. حاول مجددًا.", show_alert=True)
            except TelegramError:
                pass


def build_publisher_conversation() -> ConversationHandler:
    owner_filter = filters.User(user_id=OWNER_ID) if OWNER_ID else filters.User(user_id=[])
    callback = CallbackQueryHandler(callback_router, pattern=r"^pub:")
    return ConversationHandler(
        entry_points=[CallbackQueryHandler(start_publisher, pattern=r"^pub:menu$")],
        states={
            MENU: [callback],
            WAIT_CHANNEL: [MessageHandler(owner_filter & filters.TEXT & ~filters.COMMAND, receive_channel), callback],
            CHOOSE_CHANNEL: [callback],
            CHOOSE_FORMAT: [callback],
            CHOOSE_TYPE: [callback],
            WAIT_TEXT: [MessageHandler(owner_filter & filters.TEXT & ~filters.COMMAND, receive_text), callback],
            WAIT_MEDIA: [MessageHandler(owner_filter & (filters.PHOTO | filters.VIDEO | filters.Document.ALL), receive_media), callback],
            WAIT_POLL: [MessageHandler(owner_filter & filters.TEXT & ~filters.COMMAND, receive_poll), callback],
            OPTIONS: [callback],
            REACTION_MENU: [callback],
            WAIT_BUTTONS: [MessageHandler(owner_filter & filters.TEXT & ~filters.COMMAND, receive_buttons), callback],
            PREVIEW: [callback],
            WAIT_EDIT_TARGET: [MessageHandler(owner_filter & (filters.TEXT | filters.FORWARDED) & ~filters.COMMAND, receive_edit_target), callback],
            EDIT_MENU: [callback],
            WAIT_EDIT_TEXT: [MessageHandler(owner_filter & filters.TEXT & ~filters.COMMAND, receive_edit_text), callback],
            WAIT_EDIT_MEDIA: [MessageHandler(owner_filter & (filters.PHOTO | filters.VIDEO | filters.Document.ALL | filters.ANIMATION | filters.AUDIO), receive_edit_media), callback],
            WAIT_EDIT_BUTTONS: [MessageHandler(owner_filter & filters.TEXT & ~filters.COMMAND, receive_edit_buttons), callback],
        },
        fallbacks=[
            CallbackQueryHandler(_cancel_other_callback),
            CommandHandler(["start", "help", "admin"], _cancel_command),
            MessageHandler(filters.COMMAND, _cancel_command),
        ],
        allow_reentry=True,
        name="owner_publisher_conversation",
        persistent=False,
    )
