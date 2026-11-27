"""Limited-use subscription offers with isolated settings and payment records."""
from __future__ import annotations

import datetime
import hashlib
import html
import json
import logging
import secrets
from decimal import Decimal, InvalidOperation
from urllib.parse import urlparse

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ParseMode
from telegram.error import BadRequest, Forbidden, TelegramError
from telegram.ext import ContextTypes

from config import ADMIN_IDS
from database import (
    OFFER_PAYMENT_METHODS,
    MAX_TXID_LENGTH,
    db_claim_offer,
    db_count_offer_payments,
    db_count_offers,
    db_create_offer,
    db_create_offer_payment,
    db_decide_offer_payment,
    db_get_latest_offer_payment,
    db_get_offer,
    db_get_offer_by_token,
    db_get_offer_claim,
    db_get_offer_payment,
    db_get_offer_payment_settings,
    db_list_offer_payments,
    db_list_offers,
    db_set_offer_claim_view,
    db_set_offer_payment_settings,
    db_set_offer_payment_enabled,
    db_set_offer_public_visa_url,
    db_set_offer_status,
    db_submit_offer_payment_txid,
    db_submit_offer_payment_receipt,
    db_submit_offer_visa_paid,
    db_expire_due_offer_claims,
    db_retry_offer_expiration_notice,
    db_mark_user_blocked,
    db_attach_offer_visa_url,
)

logger = logging.getLogger(__name__)

METHOD_LABELS = {
    "sham_usd": "شام كاش — دولار",
    "sham_syp": "شام كاش — ليرة سورية",
    "usdt": "عملات رقمية — USDT",
    "visa": "Visa/Mastercard, PayPal, ...",
}
METHOD_EMOJI = {"sham_usd": "💵", "sham_syp": "💴", "usdt": "₮", "visa": "💳"}


def _utc_now() -> datetime.datetime:
    return datetime.datetime.now(datetime.timezone.utc)


def _fmt_date(value: str | None) -> str:
    if not value:
        return "غير محدد"
    try:
        dt = datetime.datetime.fromisoformat(value)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        return dt.astimezone(datetime.timezone(datetime.timedelta(hours=3))).strftime("%Y-%m-%d %H:%M")
    except (ValueError, TypeError):
        return str(value)


def _fmt_time(value: str | None) -> str:
    if not value:
        return "غير محدد"
    try:
        dt = datetime.datetime.fromisoformat(value)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        local = dt.astimezone(datetime.timezone(datetime.timedelta(hours=3)))
        return local.strftime("%H:%M")
    except (ValueError, TypeError):
        return "غير محدد"


def _remaining_label(value: str | None) -> str:
    try:
        end = datetime.datetime.fromisoformat(str(value))
        if end.tzinfo is None:
            end = end.replace(tzinfo=datetime.timezone.utc)
        seconds = max(0, int((end.astimezone(datetime.timezone.utc) - _utc_now()).total_seconds()))
    except (ValueError, TypeError):
        seconds = 0
    if seconds <= 0:
        return "انتهت الصلاحية"
    days, seconds = divmod(seconds, 86400)
    hours, seconds = divmod(seconds, 3600)
    minutes, seconds = divmod(seconds, 60)
    parts = []
    if days:
        parts.append(f"{days} يوم")
    if hours:
        parts.append(f"{hours} ساعة")
    if minutes:
        parts.append(f"{minutes} دقيقة")
    if seconds and not days:
        parts.append(f"{seconds} ثانية")
    return " و".join(parts)


def _is_expired(value: str | None) -> bool:
    try:
        parsed = datetime.datetime.fromisoformat(str(value))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=datetime.timezone.utc)
        return parsed.astimezone(datetime.timezone.utc) <= _utc_now()
    except (ValueError, TypeError):
        return True


def _snapshot(raw: str | dict) -> dict[str, dict[str, str]]:
    try:
        parsed = json.loads(raw) if isinstance(raw, str) else raw
    except (ValueError, TypeError):
        parsed = {}
    return {key: dict(value) for key, value in parsed.items() if key in OFFER_PAYMENT_METHODS and isinstance(value, dict)}


def _claim_payment_snapshot(claim: dict) -> dict[str, dict[str, str]]:
    saved = _snapshot(claim.get("payment_settings_json", "{}"))
    active = {}
    for method in METHOD_LABELS:
        current = db_get_offer_payment_settings(method)
        if not current.get("enabled") or not _method_ready(method, current):
            continue
        settings = dict(saved.get(method, current))
        if method == "visa":
            settings["public_visa_url"] = str(current.get("public_visa_url") or "")
        active[method] = settings
    return active


def _price_valid(value: str) -> bool:
    try:
        number = Decimal(value.strip())
        return len(value.strip()) <= 40 and number.is_finite() and number > 0
    except (InvalidOperation, AttributeError):
        return False


def _method_ready(method: str, settings: dict) -> bool:
    if not _price_valid(str(settings.get("price") or "")):
        return False
    if method.startswith("sham_"):
        return bool(str(settings.get("payment_code") or "").strip())
    if method == "usdt":
        return bool(str(settings.get("wallet_bep20") or "").strip() or str(settings.get("wallet_trc20") or "").strip())
    return method == "visa" and bool(str(settings.get("public_visa_url") or "").strip())


def _configured_methods(snapshot: dict[str, dict]) -> list[str]:
    return [method for method in METHOD_LABELS if _method_ready(method, snapshot.get(method, {}))]


def _enabled_configured_methods(snapshot: dict[str, dict]) -> list[str]:
    return [
        method for method in METHOD_LABELS
        if str(snapshot.get(method, {}).get("enabled", "0")) == "1"
        and _method_ready(method, snapshot.get(method, {}))
    ]


def _price_line(method: str, settings: dict) -> str:
    price = html.escape(str(settings.get("price") or "—"))
    if method == "sham_usd":
        currency = "USD"
    elif method == "sham_syp":
        currency = "ل.س"
    else:
        currency = "USDT" if method == "usdt" else "USD"
    return f"{price} {currency}"


def _expired_text() -> str:
    return "انتهت صلاحية هذا العرض. تابعنا وانتظر عروضنا القادمة."


def _offer_method_keyboard(claim: dict, snapshot: dict[str, dict]) -> InlineKeyboardMarkup:
    rows = []
    for method in _configured_methods(snapshot):
        rows.append([InlineKeyboardButton(
            f"{METHOD_EMOJI[method]} {METHOD_LABELS[method]} · {_price_line(method, snapshot[method])}",
            callback_data=f"offer:choose:{claim['id']}:{method}",
        )])
    return InlineKeyboardMarkup(rows) if rows else InlineKeyboardMarkup([])


def _claim_card(claim: dict, payment: dict | None) -> tuple[str, InlineKeyboardMarkup | None]:
    def with_details(text: str, keyboard: InlineKeyboardMarkup | None):
        description = str(claim.get("description") or "").strip()
        if not description:
            return text, keyboard
        rows = [list(row) for row in keyboard.inline_keyboard] if keyboard else []
        rows.append([InlineKeyboardButton("📄 تفاصيل الاشتراك", callback_data=f"offer:details:{claim['id']}")])
        return text, InlineKeyboardMarkup(rows)

    if payment and payment.get("status") in {"awaiting_txid", "awaiting_external_payment"}:
        snapshot = _snapshot(claim.get("payment_settings_json", "{}"))
        if "visa" in snapshot:
            current_visa = db_get_offer_payment_settings("visa")
            if current_visa.get("public_visa_url"):
                snapshot["visa"]["public_visa_url"] = current_visa["public_visa_url"]
    else:
        snapshot = _claim_payment_snapshot(claim)
    expires = claim.get("claim_expires_at") or claim.get("expires_at") or claim.get("offer_expires_at")
    title = html.escape(str(claim.get("title") or "عرض اشتراك"))
    duration = int(claim.get("duration_minutes") or 0)
    duration_label = f"{duration} دقيقة" if duration < 60 else (f"{duration // 60} ساعة" if duration % 60 == 0 else f"{duration // 60} ساعة و{duration % 60} دقيقة")
    started_at = claim.get("claimed_at")
    if not started_at and expires:
        try:
            end = datetime.datetime.fromisoformat(str(expires))
            if end.tzinfo is None:
                end = end.replace(tzinfo=datetime.timezone.utc)
            started_at = (end - datetime.timedelta(minutes=duration)).isoformat()
        except (ValueError, TypeError):
            started_at = None
    head = (
        f"🎁 <b>{title}</b>\nالعرض متاح لحسابك لمدة <b>{duration_label}</b> من لحظة دخولك.\n"
        f"بدأ العرض لحسابك الساعة <b>{_fmt_time(started_at)}</b>.\n"
        f"سينتهي في تمام الساعة <b>{_fmt_time(expires)}</b>.\n"
        f"باقي <b>{_remaining_label(expires)}</b>.\n\n"
    )
    reviewed_or_approved = bool(payment and payment.get("status") in {"pending", "approved"})
    if not reviewed_or_approved and (_is_expired(expires) or claim.get("offer_status") in {"expired", "closed"}):
        return _expired_text(), None
    if not payment:
        available = _configured_methods(snapshot)
        if not available:
            return with_details(head + "لا توجد وسائل دفع مفعّلة لهذا العرض حالياً. تواصل مع الإدارة.", None)
        return with_details(head + "اختر طريقة الدفع المناسبة لك:", _offer_method_keyboard(claim, snapshot))

    method = payment.get("gateway", "")
    label = html.escape(METHOD_LABELS.get(method, method))
    price_settings = dict(snapshot.get(method, {}))
    if payment.get("amount"):
        price_settings["price"] = payment["amount"]
    price = _price_line(method, price_settings)
    status = payment.get("status")
    if status == "pending":
        return with_details(head + f"تم استلام طلب الدفع عبر <b>{label}</b> بمبلغ <b>{price}</b>.\nطلبك قيد المراجعة اليدوية؛ ستصلك النتيجة هنا.", None)
    if status == "approved":
        return with_details(head + "✅ تمت الموافقة على الدفع وتفعيل اشتراك VIP.", None)
    if status == "rejected":
        reason = html.escape(str(payment.get("reject_reason") or "لم يتم تأكيد عملية الدفع."))
        return with_details(head + f"❌ لم تتم الموافقة على الدفع. السبب: {reason}\nيمكنك اختيار وسيلة أخرى ما دامت صلاحية العرض سارية.", _offer_method_keyboard(claim, snapshot))
    if status in {"expired", "cancelled"}:
        return with_details(head + "انتهت محاولة الدفع السابقة. اختر وسيلة أخرى:", _offer_method_keyboard(claim, snapshot))
    if status == "awaiting_admin_link":
        keyboard = InlineKeyboardMarkup([[InlineKeyboardButton("تغيير طريقة الدفع", callback_data=f"offer:methods:{claim['id']}")]])
        return with_details(head + f"اخترت <b>{label}</b> بمبلغ <b>{price}</b>.\nيرجى الانتظار؛ ستُنشئ الإدارة رابط صفحة الدفع وترسله إليك.", keyboard)
    if status == "awaiting_external_payment":
        keyboard_rows = []
        if payment.get("visa_url"):
            keyboard_rows.append([InlineKeyboardButton("فتح صفحة الدفع", url=payment["visa_url"])])
        keyboard_rows.append([InlineKeyboardButton("أتممت الدفع — أرسل للمراجعة", callback_data=f"offer:visa_paid:{payment['id']}")])
        keyboard_rows.append([InlineKeyboardButton("تغيير طريقة الدفع", callback_data=f"offer:methods:{claim['id']}")])
        return with_details(head + f"صفحة الدفع عبر:\n<b>ـ {label}</b> جاهزة.\n افتح زر «فتح صفحة الدفع».\nبعد الدفع اضغط «أتممت الدفع» لتتم المراجعة.\n\nالمبلغ: <b>{price}</b>", InlineKeyboardMarkup(keyboard_rows))
    if status == "awaiting_txid":
        details = snapshot.get(method, {})
        lines = [head + f"طريقة الدفع: <b>{label}</b>\n\nالمبلغ: <b>{price}</b>\n"]
        if method.startswith("sham_"):
            lines.append("حوّل إلى حساب الدفع التالي:\nانقر على الكود لنسخه.\n")
            lines.append(f"<code>{html.escape(str(details.get('payment_code') or ''))}</code>")
        elif method == "usdt":
            lines.append("أرسل USDT إلى إحدى الشبكتين المتاحتين:\nانقر على العنوان لنسخه.\n")
            if details.get("wallet_trc20"):
                lines.append(f"TRC20:\n <code>{html.escape(details['wallet_trc20'])}</code>\n")
            if details.get("wallet_bep20"):
                lines.append(f"BEP20:\n <code>{html.escape(details['wallet_bep20'])}</code>\n")
        if method.startswith("sham_"):
            lines.append("\nأرسل رقم العملية كتابةً، أو أرفق صورة التحويل أو ملف PDF للعملية.")
        elif method == "usdt":
            lines.append(f"\nأرسل TXID كتابةً (حتى {MAX_TXID_LENGTH} حرفاً)، أو أرفق صورة التحويل.")
        else:
            lines.append(f"\nأرسل رقم العملية كتابةً (حتى {MAX_TXID_LENGTH} حرفاً).")
        return with_details("\n".join(lines), InlineKeyboardMarkup([[InlineKeyboardButton("تغيير طريقة الدفع", callback_data=f"offer:methods:{claim['id']}")]]))
    return with_details(head + "اختر طريقة الدفع المناسبة لك:", _offer_method_keyboard(claim, snapshot))


async def _replace_claim_card_with_notification(context, claim: dict, payment: dict) -> None:
    """Send the updated card as one notifying message, then remove the stale card."""
    text, keyboard = _claim_card(claim, payment)
    chat_id = int(claim.get("view_chat_id") or claim["user_id"])
    previous_message_id = claim.get("view_message_id")
    sent = await context.bot.send_message(
        chat_id, text, reply_markup=keyboard, parse_mode=ParseMode.HTML,
        disable_web_page_preview=True,
    )
    db_set_offer_claim_view(
        int(claim["id"]), int(claim["user_id"]), chat_id, int(sent.message_id),
    )
    if previous_message_id and int(previous_message_id) != int(sent.message_id):
        try:
            await context.bot.delete_message(chat_id=chat_id, message_id=int(previous_message_id))
        except TelegramError:
            logger.info("Could not remove replaced offer card claim=%s", claim["id"], exc_info=True)


async def _edit_user_claim_card(context, claim: dict, payment: dict | None = None, query=None) -> None:
    text, keyboard = _claim_card(claim, payment)
    user_id = int(claim["user_id"])
    if query is not None:
        await query.edit_message_text(text, reply_markup=keyboard, parse_mode=ParseMode.HTML, disable_web_page_preview=True)
        db_set_offer_claim_view(int(claim["id"]), user_id, int(query.message.chat_id), int(query.message.message_id))
        return
    chat_id = claim.get("view_chat_id") or user_id
    message_id = claim.get("view_message_id")
    if not message_id:
        return
    try:
        await context.bot.edit_message_text(
            chat_id=int(chat_id), message_id=int(message_id), text=text,
            reply_markup=keyboard, parse_mode=ParseMode.HTML, disable_web_page_preview=True,
        )
    except TelegramError:
        logger.info("Could not refresh offer card claim=%s", claim["id"], exc_info=True)


async def start_offer_from_deeplink(update: Update, context: ContextTypes.DEFAULT_TYPE, arg: str) -> bool:
    if not arg.startswith("offer_"):
        return False
    message = update.effective_message
    user = update.effective_user
    if not user or not message:
        return True
    if message.chat.type != "private":
        await message.reply_text("افتح رابط العرض في المحادثة الخاصة مع البوت.")
        return True
    try:
        await message.delete()
    except TelegramError:
        pass
    raw_token = arg[len("offer_"):]
    if not raw_token or len(raw_token) > 100:
        await context.bot.send_message(user.id, "رابط العرض غير صالح.")
        return True
    token_hash = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()
    offer, claim, result = db_claim_offer(token_hash, user.id)
    if result == "missing":
        await context.bot.send_message(user.id, "رابط العرض غير صالح أو لم يعد متاحاً.")
        return True
    if result == "expired":
        await context.bot.send_message(user.id, _expired_text())
        return True
    if result == "closed":
        await context.bot.send_message(user.id, "أوقف هذا العرض من الإدارة. تابعنا وانتظر عروضنا القادمة.")
        return True
    if result == "sold_out":
        await context.bot.send_message(user.id, "اكتمل العدد المحدد لهذا العرض. تابعنا وانتظر عروضنا القادمة.")
        return True
    if not claim:
        await context.bot.send_message(user.id, "تعذر فتح العرض الآن. حاول مرة أخرى.")
        return True
    payment = db_get_latest_offer_payment(int(claim["id"]))
    if payment and payment.get("status") == "awaiting_txid":
        context.user_data["offer_waiting_payment_id"] = int(payment["id"])
    else:
        context.user_data.pop("offer_waiting_payment_id", None)
    claim = db_get_offer_claim(int(claim["id"]), user.id) or claim
    text, keyboard = _claim_card(claim, payment)
    sent = await context.bot.send_message(user.id, text, reply_markup=keyboard, parse_mode=ParseMode.HTML, disable_web_page_preview=True)
    db_set_offer_claim_view(int(claim["id"]), user.id, user.id, sent.message_id)
    return True


async def offer_user_callback(update: Update, context: ContextTypes.DEFAULT_TYPE, data: str) -> bool:
    if not data.startswith("offer:"):
        return False
    query = update.callback_query
    user_id = update.effective_user.id
    parts = data.split(":")
    try:
        if parts[1] == "details" and len(parts) == 3:
            claim_id = int(parts[2])
            claim = db_get_offer_claim(claim_id, user_id)
            if not claim:
                await query.answer("العرض غير متاح.", show_alert=True)
                return True
            description = str(claim.get("description") or "").strip()
            if not description:
                await query.answer("لا توجد تفاصيل إضافية لهذا العرض.", show_alert=True)
                return True
            text = f"📄 <b>تفاصيل الاشتراك</b>\n\n{html.escape(description)}"
            keyboard = InlineKeyboardMarkup([[InlineKeyboardButton("🔙 العودة إلى العرض", callback_data=f"offer:back:{claim_id}")]])
            await query.edit_message_text(text, reply_markup=keyboard, parse_mode=ParseMode.HTML, disable_web_page_preview=True)
            await query.answer()
            return True
        if parts[1] == "back" and len(parts) == 3:
            claim_id = int(parts[2])
            claim = db_get_offer_claim(claim_id, user_id)
            if not claim:
                await query.answer("العرض غير متاح.", show_alert=True)
                return True
            payment = db_get_latest_offer_payment(claim_id)
            if payment and payment.get("status") == "awaiting_txid":
                context.user_data["offer_waiting_payment_id"] = int(payment["id"])
            else:
                context.user_data.pop("offer_waiting_payment_id", None)
            await _edit_user_claim_card(context, claim, payment, query)
            await query.answer()
            return True
        if parts[1] == "methods" and len(parts) == 3:
            claim_id = int(parts[2])
            claim = db_get_offer_claim(claim_id, user_id)
            if not claim:
                await query.answer("العرض غير متاح.", show_alert=True)
                return True
            payment = db_get_latest_offer_payment(claim_id)
            if payment and payment.get("status") == "pending":
                await query.answer("طلب الدفع قيد المراجعة بالفعل.", show_alert=True)
                return True
            if _is_expired(claim.get("claim_expires_at") or claim.get("offer_expires_at")) or claim.get("offer_status") in {"closed", "expired"}:
                await query.edit_message_text(_expired_text())
                await query.answer()
                return True
            await _edit_user_claim_card(context, claim, None, query)
            await query.answer()
            return True
        if parts[1] == "choose" and len(parts) == 4:
            claim_id, method = int(parts[2]), parts[3]
            claim = db_get_offer_claim(claim_id, user_id)
            if not claim:
                await query.answer("العرض غير متاح.", show_alert=True)
                return True
            if _is_expired(claim.get("claim_expires_at") or claim.get("offer_expires_at")) or claim.get("offer_status") in {"closed", "expired"}:
                await query.edit_message_text(_expired_text())
                await query.answer()
                return True
            snapshot = _claim_payment_snapshot(claim)
            settings = snapshot.get(method, {})
            if method not in OFFER_PAYMENT_METHODS or not _method_ready(method, settings):
                await query.answer("طريقة الدفع غير مفعّلة لهذا العرض.", show_alert=True)
                return True
            payment_id, result = db_create_offer_payment(
                int(claim["offer_id"]), claim_id, user_id, method,
                str(settings.get("price", "")),
                visa_url=str(settings.get("public_visa_url") or "") if method == "visa" else "",
            )
            if result in {"expired", "not_found"}:
                await query.edit_message_text(_expired_text())
                await query.answer()
                return True
            if result == "pending":
                current = db_get_latest_offer_payment(claim_id)
                await _edit_user_claim_card(context, claim, current, query)
                await query.answer()
                return True
            if result == "approved":
                current = db_get_latest_offer_payment(claim_id)
                await _edit_user_claim_card(context, claim, current, query)
                await query.answer()
                return True
            payment = db_get_offer_payment(int(payment_id)) if payment_id else None
            if not payment:
                await query.answer("تعذر إنشاء طلب الدفع.", show_alert=True)
                return True
            if method == "visa" and payment.get("status") == "awaiting_admin_link":
                await _notify_admins_new_visa_request(context, payment)
            if payment.get("status") == "awaiting_txid":
                context.user_data["offer_waiting_payment_id"] = int(payment["id"])
            else:
                context.user_data.pop("offer_waiting_payment_id", None)
            claim = db_get_offer_claim(claim_id, user_id) or claim
            await _edit_user_claim_card(context, claim, payment, query)
            await query.answer()
            return True
        if parts[1] == "visa_paid" and len(parts) == 3:
            payment_id = int(parts[2])
            payment = db_get_offer_payment(payment_id)
            if not payment or int(payment["user_id"]) != user_id:
                await query.answer("طلب الدفع غير موجود.", show_alert=True)
                return True
            ok, result = db_submit_offer_visa_paid(payment_id, user_id)
            if not ok:
                if result == "expired" or _is_expired(payment.get("expires_at")):
                    await query.edit_message_text(_expired_text())
                    await query.answer()
                else:
                    await query.answer("تعذر تسجيل الطلب؛ تحقق من حالة الدفع أو أعد فتح العرض.", show_alert=True)
                return True
            updated = db_get_offer_payment(payment_id)
            context.user_data.pop("offer_waiting_payment_id", None)
            claim = db_get_offer_claim(int(payment["claim_id"]), user_id)
            await _edit_user_claim_card(context, claim, updated, query)
            await _notify_admins_txid(context, updated)
            await query.answer("تم إرسال إشعارك إلى الإدارة للمراجعة.")
            return True
    except (ValueError, IndexError):
        await query.answer("تعذر تنفيذ هذا الإجراء.", show_alert=True)
        return True
    return True


async def _notify_admins_new_visa_request(context, payment: dict) -> None:
    username = f"@{payment['username']}" if payment.get("username") else "غير متوفر"
    text = (
        "💳 طلب رابط دفع عرض — Visa/Mastercard\n\n"
        f"رقم الطلب: #{payment['id']}\n"
        f"العرض: {html.escape(str(payment.get('offer_title') or ''))}\n"
        f"المستخدم: {html.escape(str(payment.get('first_name') or ''))} ({html.escape(username)})\n"
        f"معرّف المستخدم: <code>{payment['user_id']}</code>\n"
        f"المبلغ: <b>{html.escape(str(payment['amount']))} USD</b>\n"
        f"تنتهي الصلاحية: {html.escape(_fmt_date(payment['expires_at']))}\n\n"
        "أرسل رابط HTTPS في هذه المحادثة بعد إنشائه، أو افتح الطلب للمراجعة.")
    keyboard = InlineKeyboardMarkup([[InlineKeyboardButton("فتح الطلب", callback_data=f"offer_admin:payment:{payment['id']}")]])
    for admin_id in ADMIN_IDS:
        try:
            await context.bot.send_message(int(admin_id), text, reply_markup=keyboard, parse_mode=ParseMode.HTML, disable_web_page_preview=True)
        except TelegramError:
            logger.warning("Could not notify admin %s about offer visa payment %s", admin_id, payment["id"], exc_info=True)


async def offer_user_text_input(update: Update, context: ContextTypes.DEFAULT_TYPE, text: str) -> bool:
    user = update.effective_user
    payment_id = context.user_data.get("offer_waiting_payment_id")
    if not payment_id:
        return False
    payment = db_get_offer_payment(int(payment_id))
    if not payment or int(payment["user_id"]) != int(user.id) or payment["status"] != "awaiting_txid":
        expired_offer_attempt = bool(payment and int(payment.get("user_id", -1)) == int(user.id) and payment.get("status") in {"expired", "cancelled"})
        context.user_data.pop("offer_waiting_payment_id", None)
        if expired_offer_attempt:
            try:
                await update.effective_message.delete()
            except TelegramError:
                pass
            await _edit_payment_claim(context, payment, _expired_text())
            return True
        return False
    message = update.effective_message
    try:
        await message.delete()
    except TelegramError:
        pass
    if payment["status"] == "awaiting_external_payment":
        await _edit_payment_claim(context, payment, "افتح صفحة الدفع من بطاقة العرض، ثم اضغط «دفعت — إدخال رقم العملية» قبل إرسال TXID.")
        return True
    ok, status = db_submit_offer_payment_txid(int(payment["id"]), user.id, text)
    if not ok:
        if status == "duplicate":
            await _edit_payment_claim(context, payment, "رقم العملية مستخدم مسبقاً في سجل الدفعات. أرسل TXID صحيحاً وفريداً.")
        elif status == "expired":
            context.user_data.pop("offer_waiting_payment_id", None)
            await _edit_payment_claim(context, payment, _expired_text())
        elif status == "invalid":
            await _edit_payment_claim(context, payment, f"صيغة رقم العملية غير صالحة؛ أرسل نصاً لا يتجاوز {MAX_TXID_LENGTH} حرفاً.")
        else:
            await _edit_payment_claim(context, payment, "لم أتمكن من ربط الرسالة بطلب دفع نشط. افتح رابط العرض من جديد.")
        return True
    updated = db_get_offer_payment(int(payment["id"]))
    context.user_data.pop("offer_waiting_payment_id", None)
    await _edit_payment_claim(context, updated, None)
    await _notify_admins_txid(context, updated)
    return True


async def offer_user_receipt_input(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    user = update.effective_user
    message = getattr(update, "effective_message", None) or getattr(update, "message", None)
    payment_id = context.user_data.get("offer_waiting_payment_id")
    if not user or not message or not payment_id:
        return False
    payment = db_get_offer_payment(int(payment_id))
    if not payment or int(payment["user_id"]) != int(user.id) or payment.get("status") != "awaiting_txid":
        expired_offer_attempt = bool(payment and int(payment.get("user_id", -1)) == int(user.id) and payment.get("status") in {"expired", "cancelled"})
        context.user_data.pop("offer_waiting_payment_id", None)
        if expired_offer_attempt:
            try:
                await message.delete()
            except TelegramError:
                pass
            await _edit_payment_claim(context, payment, _expired_text())
            return True
        return False

    file_id = ""
    proof_type = ""
    file_name = ""
    if message.photo:
        file_id = message.photo[-1].file_id
        proof_type = "photo"
    elif message.document:
        document = message.document
        mime = (document.mime_type or "").lower()
        name = (document.file_name or "").lower()
        if mime == "application/pdf" or name.endswith(".pdf"):
            file_id = document.file_id
            proof_type = "pdf"
            file_name = document.file_name or "receipt.pdf"

    if not file_id:
        if message.photo or message.document:
            try:
                await message.delete()
            except TelegramError:
                pass
            await _edit_payment_claim(context, payment, "هذا النوع من المرفقات غير مقبول لهذه الوسيلة. أرسل صورة، أو PDF لشام كاش فقط.")
            return True
        return False
    if payment.get("gateway") == "usdt" and proof_type != "photo":
        try:
            await message.delete()
        except TelegramError:
            pass
        await _edit_payment_claim(context, payment, "USDT يقبل صورة التحويل أو TXID نصياً؛ ملف PDF غير متاح لهذه الوسيلة.")
        return True
    if payment.get("gateway", "").startswith("sham_") and proof_type not in {"photo", "pdf"}:
        return False

    ok, status = db_submit_offer_payment_receipt(
        int(payment["id"]), int(user.id), file_id, proof_type,
        file_name, str(message.caption or ""),
    )
    try:
        await message.delete()
    except TelegramError:
        pass
    if not ok:
        if status == "expired":
            context.user_data.pop("offer_waiting_payment_id", None)
            await _edit_payment_claim(context, payment, _expired_text())
        else:
            await _edit_payment_claim(context, payment, "تعذر حفظ الإيصال. أرسل رقم العملية أو حاول مجدداً.")
        return True

    updated = db_get_offer_payment(int(payment["id"]))
    context.user_data.pop("offer_waiting_payment_id", None)
    await _edit_payment_claim(context, updated, None)
    await _notify_admins_txid(context, updated)
    return True


async def _edit_payment_claim(context, payment: dict, override_text: str | None) -> None:
    claim = db_get_offer_claim(int(payment["claim_id"]), int(payment["user_id"]))
    if not claim:
        return
    if override_text is None:
        await _edit_user_claim_card(context, claim, payment)
        return
    try:
        await context.bot.edit_message_text(
            chat_id=int(claim.get("view_chat_id") or claim["user_id"]),
            message_id=int(claim["view_message_id"]), text=override_text,
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("العودة إلى خيارات العرض", callback_data=f"offer:methods:{claim['id']}")]]),
            disable_web_page_preview=True,
        )
    except (TelegramError, TypeError, ValueError):
        logger.warning("Could not update user's offer card claim=%s", claim["id"], exc_info=True)


async def _notify_admins_txid(context, payment: dict) -> None:
    has_proof = bool(payment.get("proof_file_id"))
    if payment.get("gateway") == "visa" and not payment.get("txid"):
        detail = "أفاد المستخدم بإتمام الدفع عبر الرابط. يلزم التحقق من لوحة مزود الدفع قبل اتخاذ القرار."
    elif has_proof:
        detail = "وصل إيصال دفع مرفق للمراجعة."
    else:
        detail = f"TXID: <code>{html.escape(str(payment.get('txid') or '—'))}</code>"
    text = (
        "🧾 تحديث طلب دفع عرض\n\n"
        f"طلب الدفع: #{payment['id']}\nالعرض: {html.escape(str(payment.get('offer_title') or ''))}\n"
        f"المستخدم: <code>{payment['user_id']}</code>\nوسيلة الدفع: {html.escape(METHOD_LABELS.get(payment['gateway'], payment['gateway']))}\n"
        f"المبلغ: {html.escape(str(payment['amount']))}\n{detail}\n"
        f"الصلاحية حتى: {html.escape(_fmt_date(payment['expires_at']))}")
    keyboard = InlineKeyboardMarkup([[InlineKeyboardButton("مراجعة الطلب", callback_data=f"offer_admin:payment:{payment['id']}")]])
    for admin_id in ADMIN_IDS:
        try:
            if has_proof and payment.get("proof_type") == "photo":
                await context.bot.send_photo(int(admin_id), payment["proof_file_id"], caption=text, reply_markup=keyboard, parse_mode=ParseMode.HTML)
            elif has_proof and payment.get("proof_type") == "pdf":
                await context.bot.send_document(int(admin_id), payment["proof_file_id"], caption=text, reply_markup=keyboard, parse_mode=ParseMode.HTML)
            else:
                await context.bot.send_message(int(admin_id), text, reply_markup=keyboard, parse_mode=ParseMode.HTML, disable_web_page_preview=True)
        except TelegramError:
            logger.warning("Could not notify admin %s about offer payment %s", admin_id, payment["id"], exc_info=True)


async def _notify_user_offer_decision(context, payment: dict, approved: bool) -> None:
    title = html.escape(str(payment.get("offer_title") or "العرض"))
    if approved:
        text = f"✅ تمت الموافقة على دفعتك لعرض <b>{title}</b> وتم تفعيل اشتراكك بنجاح.\n\nاضغط الزر لفتح قائمة القنوات الخاصة."
        keyboard = InlineKeyboardMarkup([[InlineKeyboardButton("🔒 القنوات الخاصة", callback_data="private_channels")]])
    else:
        reason = html.escape(str(payment.get("reject_reason") or "لم يتم تأكيد عملية الدفع."))
        text = f"❌ لم تتم الموافقة على دفعتك لعرض <b>{title}</b>.\nالسبب: {reason}"
        keyboard = None
    try:
        sent = await context.bot.send_message(
            int(payment["user_id"]), text=text, parse_mode=ParseMode.HTML,
            reply_markup=keyboard, disable_web_page_preview=True,
        )
        if approved:
            claim = db_get_offer_claim(int(payment["claim_id"]), int(payment["user_id"]))
            if claim and claim.get("view_message_id"):
                chat_id = int(claim.get("view_chat_id") or payment["user_id"])
                db_set_offer_claim_view(
                    int(claim["id"]), int(payment["user_id"]), chat_id,
                    int(sent.message_id),
                )
                try:
                    await context.bot.delete_message(
                        chat_id=chat_id, message_id=int(claim["view_message_id"]),
                    )
                except BadRequest as exc:
                    if "message to delete not found" not in str(exc).lower():
                        logger.info("Could not remove approved offer card claim=%s: %s", claim["id"], exc)
                except TelegramError as exc:
                    logger.info("Could not remove approved offer card claim=%s: %s", claim["id"], exc)
    except TelegramError:
        logger.warning("Could not notify user %s about offer decision %s", payment["user_id"], payment["id"], exc_info=True)


async def expire_due_offer_claims_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Replace expired offer cards with a clear expiration notice."""
    for claim in db_expire_due_offer_claims():
        chat_id = claim.get("view_chat_id") or claim.get("user_id")
        message_id = claim.get("view_message_id")
        if message_id:
            try:
                await context.bot.delete_message(chat_id=int(chat_id), message_id=int(message_id))
            except BadRequest as exc:
                if "message to delete not found" not in str(exc).lower():
                    logger.warning(
                        "Could not delete expired offer card claim=%s: %s",
                        claim["id"], exc,
                    )
            except TelegramError as exc:
                logger.info(
                    "Could not delete expired offer card claim=%s: %s",
                    claim["id"], exc,
                )
        try:
            sent = await context.bot.send_message(int(chat_id), text=_expired_text())
            db_set_offer_claim_view(int(claim["id"]), int(claim["user_id"]), int(chat_id), int(sent.message_id))
        except Forbidden as exc:
            db_mark_user_blocked(int(claim["user_id"]))
            logger.info(
                "Skipped expiration notice for blocked user_id=%s claim=%s: %s",
                claim["user_id"], claim["id"], exc,
            )
        except TelegramError as exc:
            db_retry_offer_expiration_notice(int(claim["id"]))
            logger.warning(
                "Could not send expiration notice claim=%s; will retry: %s",
                claim["id"], exc,
            )


# ------------------------------- Admin UI ---------------------------------

def offer_admin_button() -> InlineKeyboardButton:
    return InlineKeyboardButton("🎁 إدارة العروض", callback_data="offer_admin:home")


def _offer_admin_home() -> tuple[str, InlineKeyboardMarkup]:
    settings = [db_get_offer_payment_settings(method) for method in METHOD_LABELS]
    active = sum(
        1 for method, row in zip(METHOD_LABELS, settings)
        if bool(row.get("enabled")) and _method_ready(method, row)
    )
    text = (
        "🎁 <b>إدارة العروض</b>\n\n"
        f"العروض المنشأة: <b>{db_count_offers()}</b>\n"
        f"وسائل الدفع الفعالة والجـاهزة للعروض الجديدة: <b>{active}/{len(METHOD_LABELS)}</b>\n\n"
        "تبدأ مدة كل مستخدم عند فتح الرابط لأول مرة. تُحجز الحصة لمستخدمين فريدين، ويبقى الرابط متاحاً حتى اكتمال الحصة أو إيقافه يدوياً."
    )
    keyboard = InlineKeyboardMarkup([
        [InlineKeyboardButton("➕ إنشاء رابط عرض", callback_data="offer_admin:create")],
        [InlineKeyboardButton("📋 العروض والسجلات", callback_data="offer_admin:list:0")],
        [InlineKeyboardButton("⚙️ إعداد وسائل دفع العروض", callback_data="offer_admin:settings")],
        [InlineKeyboardButton("🔙 رجوع", callback_data="offer_admin:admin_home")],
    ])
    return text, keyboard


def _settings_menu() -> tuple[str, InlineKeyboardMarkup]:
    rows = []
    lines = [
        "⚙️ <b>إعدادات الدفع المركزية للعروض</b>",
        "فعّل الطرق المتاحة هنا؛ يسري تفعيلها على العروض الحالية والجديدة دون اختيارها كل مرة.",
        "يحتفظ كل عرض بأسعاره وبيانات الدفع التي أُعدت له، ورابط Visa العام قابل للتغيير.",
        "",
    ]
    for method, label in METHOD_LABELS.items():
        config = db_get_offer_payment_settings(method)
        ready = _method_ready(method, config)
        enabled = bool(config.get("enabled"))
        status = "فعّالة" if enabled and ready else "متوقفة" if not enabled else "تحتاج إعداداً"
        lines.append(f"{METHOD_EMOJI[method]} {label}: {'جاهزة' if ready else 'غير مكتملة'} · {status}")
        toggle_label = "تعطيل" if enabled else "تفعيل"
        rows.append([
            InlineKeyboardButton(f"{toggle_label} · {label}", callback_data=f"offer_admin:toggle_active:{method}"),
            InlineKeyboardButton(f"إعداد السعر/البيانات", callback_data=f"offer_admin:setting:{method}"),
        ])
        if method == "visa":
            rows.append([InlineKeyboardButton(
                "🔗 تغيير رابط Visa/Mastercard العام",
                callback_data="offer_admin:public_visa_url",
            )])
    rows.extend([
        [InlineKeyboardButton("🔙 رجوع", callback_data="offer_admin:home")],
    ])
    return "\n".join(lines), InlineKeyboardMarkup(rows)


def _offer_list(page: int) -> tuple[str, InlineKeyboardMarkup]:
    page = max(0, int(page))
    rows = []
    offers = db_list_offers(6, page * 6)
    lines = ["📋 <b>العروض</b>", ""]
    if not offers:
        lines.append("لا توجد عروض محفوظة.")
    for offer in offers:
        exp = offer["expiration_mode"] != "per_user" and _is_expired(offer["expires_at"])
        status = "منتهٍ" if exp else {"active": "متاح", "sold_out": "اكتمل العدد", "closed": "متوقف", "expired": "منتهٍ"}.get(offer["status"], offer["status"])
        timer = f"مدة كل مستخدم: {offer['duration_minutes']} دقيقة من فتح الرابط" if offer["expiration_mode"] == "per_user" else f"ينتهي: {_fmt_date(offer['expires_at'])}"
        lines.append(f"<b>#{offer['id']} — {html.escape(offer['title'])}</b> | {status}\nالمقاعد: {offer['claimed_count']}/{offer['capacity']} | {timer}")
        rows.append([InlineKeyboardButton(f"عرض #{offer['id']} · {status}", callback_data=f"offer_admin:detail:{offer['id']}")])
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton("◀️ الأحدث", callback_data=f"offer_admin:list:{page-1}"))
    if db_count_offers() > (page + 1) * 6:
        nav.append(InlineKeyboardButton("الأقدم ▶️", callback_data=f"offer_admin:list:{page+1}"))
    if nav:
        rows.append(nav)
    rows.append([InlineKeyboardButton("🔙 رجوع", callback_data="offer_admin:home")])
    return "\n\n".join(lines), InlineKeyboardMarkup(rows)


def _offer_detail(offer_id: int) -> tuple[str, InlineKeyboardMarkup]:
    offer = db_get_offer(offer_id)
    if not offer:
        return "العرض غير موجود.", InlineKeyboardMarkup([[InlineKeyboardButton("🔙 رجوع", callback_data="offer_admin:list:0")]])
    campaign_expired = offer.get("expiration_mode", "global") != "per_user" and _is_expired(offer["expires_at"])
    status = "منتهٍ" if campaign_expired else {"active": "متاح", "sold_out": "اكتمل العدد", "closed": "متوقف", "expired": "منتهٍ"}.get(offer["status"], offer["status"])
    link = "يتطلب اسم مستخدم للبوت"
    active_methods = _configured_methods(_claim_payment_snapshot(offer))
    active_method_labels = ", ".join(METHOD_LABELS[method] for method in active_methods) or "لا توجد"
    text = (
        f"🎁 <b>العرض #{offer['id']}</b>\n\nالعنوان: {html.escape(offer['title'])}\n"
        f"تفاصيل الاشتراك: {html.escape(str(offer.get('description') or 'لم تُضف تفاصيل.'))}\n"
        f"الحالة: <b>{status}</b>\nالحجوزات: <b>{offer['claimed_count']}/{offer['capacity']}</b>\n"
        f"طرق الدفع الفعالة: {html.escape(active_method_labels)}\n"
        f"المدة المحددة: {offer['duration_minutes']} دقيقة من أول فتح لكل مستخدم\nتاريخ الإنشاء: {_fmt_date(offer['created_at'])}\n"
        f"{'ينتهي: ' + _fmt_date(offer['expires_at']) if offer.get('expiration_mode') != 'per_user' else 'الرابط يبقى متاحاً حتى اكتمال الحصة أو إيقافه يدوياً.'}\n\nالرابط السري يُعرض عند إنشائه فقط؛ تخزين قاعدة البيانات يحتفظ ببصمة الرمز لا بالرمز نفسه.\n"
        f"طلبات الدفع المسجلة: {db_count_offer_payments(offer_id)} (قيد المراجعة: {db_count_offer_payments(offer_id, 'pending')})"
    )
    rows = [
        [InlineKeyboardButton("🧾 سجل الدفعات", callback_data=f"offer_admin:logs:{offer_id}:0")],
    ]
    if offer["status"] in {"active", "sold_out"} and (offer.get("expiration_mode") == "per_user" or not _is_expired(offer["expires_at"])):
        rows.append([InlineKeyboardButton("⏹ إيقاف العرض", callback_data=f"offer_admin:close:{offer_id}")])
    rows.append([InlineKeyboardButton("🔙 رجوع", callback_data="offer_admin:list:0")])
    return text, InlineKeyboardMarkup(rows)


def _payment_log(offer_id: int, page: int) -> tuple[str, InlineKeyboardMarkup]:
    page = max(0, int(page))
    payments = db_list_offer_payments(offer_id, "all", 6, page * 6)
    rows = []
    lines = [f"🧾 <b>سجل دفعات العرض #{offer_id}</b>", ""]
    if not payments:
        lines.append("لا توجد طلبات دفع بعد.")
    status_label = {"pending": "مراجعة", "approved": "مقبول", "rejected": "مرفوض", "awaiting_admin_link": "بانتظار رابط الإدارة", "awaiting_external_payment": "بانتظار الدفع", "awaiting_txid": "بانتظار TXID", "expired": "منتهٍ", "cancelled": "ملغى"}
    for p in payments:
        name = p["username"] and "@" + p["username"] or str(p["first_name"] or p["user_id"])
        lines.append(f"<b>#{p['id']}</b> · {html.escape(name)} · {html.escape(METHOD_LABELS.get(p['gateway'], p['gateway']))} · {html.escape(status_label.get(p['status'], p['status']))} · {html.escape(str(p['amount']))}")
        rows.append([InlineKeyboardButton(f"طلب #{p['id']} — {status_label.get(p['status'], p['status'])}", callback_data=f"offer_admin:payment:{p['id']}")])
    count = db_count_offer_payments(offer_id)
    nav = []
    if page:
        nav.append(InlineKeyboardButton("◀️ أحدث", callback_data=f"offer_admin:logs:{offer_id}:{page-1}"))
    if count > (page + 1) * 6:
        nav.append(InlineKeyboardButton("أقدم ▶️", callback_data=f"offer_admin:logs:{offer_id}:{page+1}"))
    if nav:
        rows.append(nav)
    rows.append([InlineKeyboardButton("🔙 رجوع", callback_data=f"offer_admin:detail:{offer_id}")])
    return "\n".join(lines), InlineKeyboardMarkup(rows)


def _payment_admin_card(payment: dict) -> tuple[str, InlineKeyboardMarkup | None]:
    status_label = {"pending": "قيد المراجعة", "approved": "مقبول", "rejected": "مرفوض", "awaiting_admin_link": "بانتظار رابط الإدارة", "awaiting_external_payment": "بانتظار إتمام الدفع", "awaiting_txid": "بانتظار رقم العملية", "expired": "منتهٍ", "cancelled": "ملغى"}.get(payment["status"], payment["status"])
    username = "@" + payment["username"] if payment.get("username") else str(payment.get("first_name") or "غير معروف")
    text = (
        f"🧾 <b>طلب دفع عرض #{payment['id']}</b>\n\nالعرض: {html.escape(str(payment.get('offer_title') or ''))}\n"
        f"المستخدم: {html.escape(username)} (<code>{payment['user_id']}</code>)\n"
        f"الطريقة: {html.escape(METHOD_LABELS.get(payment['gateway'], payment['gateway']))}\n"
        f"المبلغ: <b>{html.escape(str(payment['amount']))}</b>\nالحالة: <b>{status_label}</b>\n"
        f"TXID: <code>{html.escape(str(payment.get('txid') or '—'))}</code>\n"
        f"ينتهي العرض: {_fmt_date(payment.get('expires_at'))}"
    )
    if payment.get("proof_file_id"):
        evidence = "صورة" if payment.get("proof_type") == "photo" else "PDF"
        text += f"\nالإيصال المرفق: <b>{evidence}</b>"
    if payment.get("gateway") == "visa" and payment.get("status") == "pending" and not payment.get("txid"):
        text += "\nتنبيه: أبلغ المستخدم بإتمام الدفع؛ تحقّق من مزود الدفع قبل الموافقة."
    rows = []
    if payment["status"] == "pending":
        rows.append([InlineKeyboardButton("✅ قبول وتفعيل VIP", callback_data=f"offer_admin:approve:{payment['id']}"), InlineKeyboardButton("❌ رفض", callback_data=f"offer_admin:reject:{payment['id']}")])
    elif payment["status"] == "awaiting_admin_link":
        rows.append([InlineKeyboardButton("🔗 إدخال رابط HTTPS", callback_data=f"offer_admin:visa_link:{payment['id']}")])
    rows.append([InlineKeyboardButton("📋 سجل العرض", callback_data=f"offer_admin:logs:{payment['offer_id']}:0")])
    return text, InlineKeyboardMarkup(rows)


async def _finish_offer_creation(context, admin_id: int, flow: dict) -> None:
    snapshot = flow.get("payment_snapshot")
    if snapshot is None:
        snapshot = {method: db_get_offer_payment_settings(method) for method in METHOD_LABELS}
        snapshot = {
            method: {key: str(value or "") for key, value in settings.items()}
            for method, settings in snapshot.items()
        }
    selected = flow.get("enabled_methods")
    if selected is None:
        selected = _configured_methods(snapshot)
    snapshot = {method: snapshot[method] for method in selected if method in snapshot}
    ready = _configured_methods(snapshot)
    if not ready:
        await _edit_admin_prompt(
            context, flow,
            "لم تُجهّز أي وسيلة دفع بعد. ألغِ الإنشاء ثم أعد إعداد بوابة واحدة على الأقل.",
        )
        return
    token = secrets.token_urlsafe(24)
    token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
    offer_id, expires = db_create_offer(
        token_hash, flow["title"], flow["capacity"], flow["duration"],
        snapshot, admin_id, description=flow.get("description", ""),
    )
    bot = await context.bot.get_me()
    if not bot.username:
        db_set_offer_status(offer_id, "closed")
        await _edit_admin_prompt(
            context, flow,
            "تعذر إنشاء الرابط لأن اسم المستخدم للبوت غير مضبوط. تم إيقاف العرض تلقائياً.",
        )
        context.user_data.pop("offer_admin_flow", None)
        return
    link = f"https://t.me/{bot.username}?start=offer_{token}"
    context.user_data.pop("offer_admin_flow", None)
    keyboard = InlineKeyboardMarkup([
        [InlineKeyboardButton("🔗 افتح الرابط", url=link)],
        [InlineKeyboardButton("📋 عرض تفاصيل الحملة", callback_data=f"offer_admin:detail:{offer_id}")],
        [InlineKeyboardButton("رجوع", callback_data="offer_admin:home")],
    ])
    description_line = (
        f"\nتفاصيل الاشتراك: {html.escape(flow['description'])}"
        if flow.get("description") else "\nتفاصيل الاشتراك: لم تُضف."
    )
    await _edit_admin_prompt(
        context, {},
        f"✅ تم إنشاء العرض #{offer_id}\n\nالعنوان: {html.escape(flow['title'])}"
        f"\nالحصة: {flow['capacity']} مستخدم\nالمدة: {flow['duration']} دقيقة"
        f"\nينتهي: {_fmt_date(expires)}\nوسائل الدفع: {', '.join(METHOD_LABELS[m] for m in ready)}"
        f"{description_line}\n\nالرابط (احتفظ به الآن؛ يظهر كاملاً مرة واحدة فقط):\n<code>{html.escape(link)}</code>",
        keyboard, ParseMode.HTML,
    )


async def offer_admin_callback(update: Update, context: ContextTypes.DEFAULT_TYPE, data: str) -> bool:
    if not data.startswith("offer_admin:"):
        return False
    query = update.callback_query
    if update.effective_user.id not in ADMIN_IDS:
        return True
    parts = data.split(":")
    action = parts[1] if len(parts) > 1 else ""
    try:
        if action == "home":
            text, keyboard = _offer_admin_home()
            await query.edit_message_text(text, reply_markup=keyboard, parse_mode=ParseMode.HTML)
        elif action == "settings":
            text, keyboard = _settings_menu()
            await query.edit_message_text(text, reply_markup=keyboard, parse_mode=ParseMode.HTML)
        elif action == "toggle_active" and len(parts) == 3:
            method = parts[2]
            if method not in METHOD_LABELS:
                return True
            settings = db_get_offer_payment_settings(method)
            currently_enabled = bool(settings.get("enabled"))
            if not currently_enabled and not _method_ready(method, settings):
                await query.answer("أكمل إعداد السعر وبيانات الدفع أولاً.", show_alert=True)
                return True
            db_set_offer_payment_enabled(method, not currently_enabled)
            text, keyboard = _settings_menu()
            await query.edit_message_text(text, reply_markup=keyboard, parse_mode=ParseMode.HTML)
        elif action == "public_visa_url":
            current = db_get_offer_payment_settings("visa").get("public_visa_url") or "غير مضبوط"
            context.user_data["offer_admin_flow"] = {"kind": "offer_public_visa_url"}
            await query.edit_message_text(
                f"أرسل رابط الدفع العام المشترك لبطاقات Visa/Mastercard بصيغة HTTPS.\n"
                f"الرابط الحالي: {html.escape(str(current))}\n"
                "سيظهر للمستخدمين كزر «فتح صفحة الدفع»؛ يمكنك إرسال الرابط الجديد لتغييره.",
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("إلغاء", callback_data="offer_admin:settings")]]),
                parse_mode=ParseMode.HTML, disable_web_page_preview=True,
            )
        elif action == "setting" and len(parts) == 3:
            method = parts[2]
            if method not in METHOD_LABELS:
                return True
            settings = db_get_offer_payment_settings(method)
            flow = {"kind": "offer_setting", "method": method, "step": "price", "values": settings}
            context.user_data["offer_admin_flow"] = flow
            text = f"إعداد {METHOD_LABELS[method]}\n\nالسعر الحالي: {settings.get('price') or 'غير محدد'}\nأرسل السعر رقمياً."
            await query.edit_message_text(text, reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("إلغاء", callback_data="offer_admin:settings")]]))
        elif action == "create":
            context.user_data["offer_admin_flow"] = {"kind": "offer_create", "step": "title"}
            await query.edit_message_text("أرسل عنواناً قصيراً للعرض (حتى 120 حرفاً).\n\nتُحجز حصة لكل مستخدم عند أول فتح ناجح، وتبدأ مدة صلاحيته الشخصية من تلك اللحظة. يبقى الرابط متاحاً حتى اكتمال الحصة أو إيقافه يدوياً.", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("إلغاء", callback_data="offer_admin:home")]]))
        elif action in {"toggle_method", "confirm_methods"}:
            await query.answer(
                "أصبحت وسائل الدفع تُدار من إعدادات الدفع المركزية للعروض.",
                show_alert=True,
            )
        elif action == "skip_details":
            flow = context.user_data.get("offer_admin_flow")
            if not flow or flow.get("kind") != "offer_create" or flow.get("step") != "description":
                await query.answer("انتهت خطوة إنشاء العرض.", show_alert=True)
                return True
            flow["description"] = ""
            await _finish_offer_creation(context, update.effective_user.id, flow)
        elif action == "list" and len(parts) == 3:
            text, keyboard = _offer_list(int(parts[2]))
            await query.edit_message_text(text, reply_markup=keyboard, parse_mode=ParseMode.HTML)
        elif action == "detail" and len(parts) == 3:
            text, keyboard = _offer_detail(int(parts[2]))
            await query.edit_message_text(text, reply_markup=keyboard, parse_mode=ParseMode.HTML, disable_web_page_preview=True)
        elif action == "logs" and len(parts) == 4:
            text, keyboard = _payment_log(int(parts[2]), int(parts[3]))
            await query.edit_message_text(text, reply_markup=keyboard, parse_mode=ParseMode.HTML)
        elif action == "close" and len(parts) == 3:
            db_set_offer_status(int(parts[2]), "closed")
            text, keyboard = _offer_detail(int(parts[2]))
            await query.edit_message_text(text, reply_markup=keyboard, parse_mode=ParseMode.HTML)
        elif action == "payment" and len(parts) == 3:
            payment = db_get_offer_payment(int(parts[2]))
            if not payment:
                await query.edit_message_text("طلب الدفع غير موجود.", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("رجوع", callback_data="offer_admin:list:0")]]))
            else:
                text, keyboard = _payment_admin_card(payment)
                await query.edit_message_text(text, reply_markup=keyboard, parse_mode=ParseMode.HTML, disable_web_page_preview=True)
        elif action in {"approve", "reject"} and len(parts) == 3:
            payment_id = int(parts[2])
            payment = db_get_offer_payment(payment_id)
            if not payment:
                return True
            if action == "reject":
                context.user_data["offer_admin_flow"] = {"kind": "offer_reject", "payment_id": payment_id}
                await query.edit_message_text(f"أرسل سبب رفض طلب العرض #{payment_id} (حتى 1000 حرف). القرار لن يُسجل إلا مرة واحدة.", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("إلغاء", callback_data=f"offer_admin:payment:{payment_id}")]]))
                return True
            if not db_decide_offer_payment(payment_id, True):
                current = db_get_offer_payment(payment_id)
                if current:
                    text, keyboard = _payment_admin_card(current)
                    await query.edit_message_text(text + "\n\nتمت مراجعة هذا الطلب مسبقاً.", reply_markup=keyboard, parse_mode=ParseMode.HTML)
                return True
            updated = db_get_offer_payment(payment_id)
            await _notify_user_offer_decision(context, updated, True)
            text, keyboard = _payment_admin_card(updated)
            await query.edit_message_text(text + "\n\n✅ تمت الموافقة وتفعيل VIP.", reply_markup=keyboard, parse_mode=ParseMode.HTML)
        elif action == "visa_link" and len(parts) == 3:
            payment_id = int(parts[2])
            payment = db_get_offer_payment(payment_id)
            if not payment or payment["gateway"] != "visa":
                return True
            context.user_data["offer_admin_flow"] = {"kind": "offer_visa_url", "payment_id": payment_id}
            await query.edit_message_text(f"أرسل رابط صفحة الدفع HTTPS لطلب #{payment_id}.\nتأكد من أن الرابط خاص بالمستخدم والمبلغ الصحيح.", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("إلغاء", callback_data=f"offer_admin:payment:{payment_id}")]]))
        else:
            pass
    except (ValueError, IndexError):
        return True
    return True


async def offer_admin_text_input(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    flow = context.user_data.get("offer_admin_flow")
    if not flow or update.effective_user.id not in ADMIN_IDS:
        return False
    message = update.effective_message
    if not message or not message.text:
        return False
    text = message.text.strip()
    kind = flow.get("kind")
    try:
        await message.delete()
    except TelegramError:
        pass
    if kind == "offer_create":
        step = flow["step"]
        if step == "title":
            if not text or len(text) > 120:
                await _edit_admin_prompt(context, flow, "العنوان مطلوب وبحد أقصى 120 حرفاً. أعد الإرسال.")
                return True
            flow.update(step="capacity", title=text)
            await _edit_admin_prompt(context, flow, "أدخل عدد المستخدمين المسموح، مثلاً 10 أو 20 أو 30. الحد من 1 إلى 10000.")
            return True
        if step == "capacity":
            try:
                capacity = int(text)
                if not 1 <= capacity <= 10000:
                    raise ValueError
            except ValueError:
                await _edit_admin_prompt(context, flow, "أدخل عدداً صحيحاً بين 1 و10000.")
                return True
            flow.update(step="duration", capacity=capacity)
            await _edit_admin_prompt(context, flow, "أدخل مدة صلاحية العرض بالدقائق (مثلاً 30 أو 60، بحد أقصى أسبوع).")
            return True
        if step == "duration":
            try:
                duration = int(text)
                if not 1 <= duration <= 10080:
                    raise ValueError
            except ValueError:
                await _edit_admin_prompt(context, flow, "أدخل عدداً صحيحاً من الدقائق بين 1 و10080.")
                return True
            snapshot = {method: db_get_offer_payment_settings(method) for method in METHOD_LABELS}
            snapshot = {
                method: {key: str(value or "") for key, value in settings.items()}
                for method, settings in snapshot.items()
            }
            ready = _enabled_configured_methods(snapshot)
            if not ready:
                await _edit_admin_prompt(
                    context, flow,
                    "لا توجد وسيلة دفع فعّالة وجاهزة. فعّل طريقة واحدة على الأقل من إعدادات الدفع المركزية ثم أعد إنشاء العرض.",
                )
                return True
            flow.update(
                step="description", duration=duration,
                payment_snapshot={method: snapshot[method] for method in ready},
                enabled_methods=ready.copy(),
            )
            await _edit_admin_prompt(
                context, flow,
                "طرق الدفع الفعّالة لهذا العرض: "
                + ", ".join(METHOD_LABELS[method] for method in ready)
                + "\n\nأرسل تفاصيل الاشتراك التي ستظهر للمستخدم عند الضغط على «تفاصيل الاشتراك» (حتى 500 حرف)، أو اختر تخطي.",
                InlineKeyboardMarkup([[InlineKeyboardButton("تخطي التفاصيل", callback_data="offer_admin:skip_details")]]),
            )
            return True
        if step == "description":
            if len(text) > 500:
                await _edit_admin_prompt(context, flow, "التفاصيل طويلة جداً؛ الحد الأقصى 500 حرف. أعد الإرسال أو اختر تخطي التفاصيل.", InlineKeyboardMarkup([[InlineKeyboardButton("تخطي التفاصيل", callback_data="offer_admin:skip_details")]]))
                return True
            flow["description"] = text
            await _finish_offer_creation(context, update.effective_user.id, flow)
            return True
    if kind == "offer_public_visa_url":
        parsed = urlparse(text)
        if (
            len(text) > 2000 or parsed.scheme != "https" or not parsed.hostname
            or parsed.username or parsed.password or any(character.isspace() for character in text)
        ):
            await _edit_admin_prompt(
                context, flow,
                "الرابط غير صالح. أرسل رابط HTTPS كاملاً دون بيانات دخول مضمنة (حتى 2000 حرف).",
            )
            return True
        db_set_offer_public_visa_url(text)
        context.user_data.pop("offer_admin_flow", None)
        view_text, keyboard = _settings_menu()
        await _replace_admin_current_card(
            context, update.effective_user.id,
            "✅ تم حفظ رابط Visa/Mastercard العام.\n\n" + view_text,
            keyboard, ParseMode.HTML, refresh_settings_snapshot=True,
        )
        return True
    if kind == "offer_setting":
        method = flow["method"]
        step = flow["step"]
        values = flow["values"]
        if step == "price":
            if not _price_valid(text):
                await _edit_admin_prompt(context, flow, "أرسل سعراً رقمياً أكبر من صفر، مثال: 5 أو 5.50.")
                return True
            values["price"] = text
            if method.startswith("sham_"):
                flow["step"] = "payment_code"
                await _edit_admin_prompt(context, flow, "أرسل معلومات الدفع الخاصة بعروض هذه العملة، مثل رقم الحساب/الهاتف. هذه البيانات مستقلة عن البوابة العامة.")
                return True
            if method == "usdt":
                flow["step"] = "wallet_trc20"
                await _edit_admin_prompt(context, flow, "أرسل عنوان محفظة USDT على TRC20، أو أرسل — لتجاوزه.")
                return True
            db_set_offer_payment_settings(method, values["price"])
        elif step == "payment_code":
            if not text or len(text) > 500:
                await _edit_admin_prompt(context, flow, "معلومات الدفع مطلوبة وبحد أقصى 500 حرف.")
                return True
            values["payment_code"] = text
            db_set_offer_payment_settings(method, values.get("price", ""), values["payment_code"])
        elif step == "wallet_trc20":
            values["wallet_trc20"] = "" if text == "—" else text
            if values["wallet_trc20"] and len(values["wallet_trc20"]) > 250:
                await _edit_admin_prompt(context, flow, "العنوان طويل جداً (الحد 250 حرفاً).")
                return True
            flow["step"] = "wallet_bep20"
            await _edit_admin_prompt(context, flow, "أرسل عنوان USDT على BEP20، أو أرسل — لتجاوزه.")
            return True
        elif step == "wallet_bep20":
            values["wallet_bep20"] = "" if text == "—" else text
            if values["wallet_bep20"] and len(values["wallet_bep20"]) > 250:
                await _edit_admin_prompt(context, flow, "العنوان طويل جداً (الحد 250 حرفاً).")
                return True
            if not values.get("wallet_bep20") and not values.get("wallet_trc20"):
                await _edit_admin_prompt(context, flow, "يجب إدخال عنوان محفظة واحد على الأقل. أرسل عنوان BEP20 أو عُد وعدّل TRC20.")
                return True
            db_set_offer_payment_settings(method, values.get("price", ""), "", values.get("wallet_bep20", ""), values.get("wallet_trc20", ""))
        context.user_data.pop("offer_admin_flow", None)
        view_text, keyboard = _settings_menu()
        await _replace_admin_current_card(
            context, update.effective_user.id, view_text, keyboard,
            ParseMode.HTML, refresh_settings_snapshot=True,
        )
        return True
    if kind == "offer_visa_url":
        parsed = urlparse(text)
        if parsed.scheme != "https" or not parsed.netloc or parsed.username or parsed.password:
            await _edit_admin_prompt(context, flow, "الرابط غير صالح. أرسل رابط HTTPS كاملاً دون بيانات دخول مضمنة.")
            return True
        ok, result = db_attach_offer_visa_url(int(flow["payment_id"]), text)
        payment = db_get_offer_payment(int(flow["payment_id"]))
        if not ok:
            context.user_data.pop("offer_admin_flow", None)
            await _replace_admin_current_card(context, update.effective_user.id, "تعذر حفظ الرابط: قد تكون المهلة انتهت أو تغيرت حالة الطلب.", InlineKeyboardMarkup([[InlineKeyboardButton("فتح الطلب", callback_data=f"offer_admin:payment:{flow['payment_id']}")]]))
            return True
        claim = db_get_offer_claim(int(payment["claim_id"]), int(payment["user_id"]))
        try:
            await _replace_claim_card_with_notification(context, claim, payment)
        except TelegramError:
            logger.warning("Could not deliver offer Visa URL to user %s", payment["user_id"], exc_info=True)
        context.user_data.pop("offer_admin_flow", None)
        card, keyboard = _payment_admin_card(payment)
        await _replace_admin_current_card(context, update.effective_user.id, card + "\n\n✅ تم حفظ الرابط وإرساله للمستخدم.", keyboard, ParseMode.HTML)
        return True
    if kind == "offer_reject":
        payment_id = int(flow["payment_id"])
        if not text or len(text) > 1000:
            await _edit_admin_prompt(context, flow, "سبب الرفض مطلوب وبحد أقصى 1000 حرف.")
            return True
        if not db_decide_offer_payment(payment_id, False, text):
            context.user_data.pop("offer_admin_flow", None)
            await _replace_admin_current_card(context, update.effective_user.id, "تم اتخاذ قرار بهذا الطلب مسبقاً.", InlineKeyboardMarkup([[InlineKeyboardButton("فتح الطلب", callback_data=f"offer_admin:payment:{payment_id}")]]))
            return True
        context.user_data.pop("offer_admin_flow", None)
        payment = db_get_offer_payment(payment_id)
        await _edit_payment_claim(context, payment, None)
        await _notify_user_offer_decision(context, payment, False)
        card, keyboard = _payment_admin_card(payment)
        await _replace_admin_current_card(context, update.effective_user.id, card + f"\n\n❌ رُفض الطلب. السبب: {html.escape(text)}", keyboard, ParseMode.HTML)
        return True
    return False


async def _edit_admin_prompt(context, flow: dict, text: str, keyboard=None, parse_mode=None) -> None:
    state = context.user_data.get("offer_admin_prompt")
    if not state:
        return
    try:
        await context.bot.edit_message_text(chat_id=state["chat_id"], message_id=state["message_id"], text=text, reply_markup=keyboard, parse_mode=parse_mode, disable_web_page_preview=True)
    except TelegramError:
        logger.warning("Could not edit offer admin prompt", exc_info=True)


async def _replace_admin_current_card(
    context, admin_id: int, text: str, keyboard=None, parse_mode=None,
    refresh_settings_snapshot: bool = False,
) -> None:
    state = context.user_data.get("offer_admin_prompt")
    if not state:
        return
    try:
        edited = await context.bot.edit_message_text(
            chat_id=state["chat_id"], message_id=state["message_id"], text=text,
            reply_markup=keyboard, parse_mode=parse_mode,
            disable_web_page_preview=True,
        )
        if refresh_settings_snapshot and edited:
            stack = context.user_data.get("admin_navigation_stack", [])
            if stack and (
                "بوابات دفع العروض المستقلة" in str(stack[-1].get("text") or "")
                or "إعدادات الدفع المركزية للعروض" in str(stack[-1].get("text") or "")
            ):
                stack[-1] = {
                    "text": getattr(edited, "text", text),
                    "entities": getattr(edited, "entities", None),
                    "reply_markup": getattr(edited, "reply_markup", keyboard),
                }
    except TelegramError:
        logger.warning("Could not edit admin offer card", exc_info=True)


async def remember_offer_admin_prompt(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if query and query.message:
        context.user_data["offer_admin_prompt"] = {"chat_id": query.message.chat_id, "message_id": query.message.message_id}