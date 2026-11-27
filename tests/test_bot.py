import asyncio
import datetime
import hashlib
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

# Use a disposable path before importing modules that load configuration.
os.environ.setdefault("BOT_DATABASE_PATH", str(Path(tempfile.gettempdir()) / "unused-bot-test.db"))

import database
import main


class FakeUser:
    def __init__(self, user_id=1001, first_name="Test_User", username="tester"):
        self.id = user_id
        self.first_name = first_name
        self.username = username
        self.last_name = ""


class FakeMessage:
    def __init__(self, text=""):
        self.text = text
        self.replies = []
        self.deleted = False
        self.message_id = 9001

    async def delete(self):
        self.deleted = True

    async def reply_text(self, text, **kwargs):
        self.replies.append((text, kwargs))
        return FakeStatusMessage()


class FakeStatusMessage:
    def __init__(self):
        self.edits = []

    async def edit_text(self, text, **kwargs):
        self.edits.append((text, kwargs))


class FakeBot:
    def __init__(self, forbidden_ids=()):
        self.sent = []
        self.forbidden_ids = set(forbidden_ids)
        self.deleted = []

    async def send_message(self, chat_id, **kwargs):
        self.sent.append((chat_id, kwargs))
        if chat_id in self.forbidden_ids:
            from telegram.error import Forbidden
            raise Forbidden("bot was blocked by the user")
        return SimpleNamespace(message_id=7000 + len(self.sent), chat=SimpleNamespace(id=chat_id))

    async def edit_message_text(self, chat_id, message_id, text, **kwargs):
        self.edited = getattr(self, "edited", [])
        self.edited.append((chat_id, message_id, text, kwargs))
        return SimpleNamespace(message_id=message_id, chat=SimpleNamespace(id=chat_id))

    async def delete_message(self, chat_id, message_id):
        self.deleted.append((chat_id, message_id))


class FakeQuery:
    def __init__(self, data):
        self.data = data
        self.answers = []
        self.edits = []
        self.message = SimpleNamespace(text="admin payment request", message_id=500, chat=SimpleNamespace(id=1001))

    async def answer(self, *args, **kwargs):
        self.answers.append((args, kwargs))

    async def edit_message_text(self, text, **kwargs):
        self.message.text = text
        self.edits.append((text, kwargs))


class BotIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory(prefix="telegram-bot-test-")
        database.close_db()
        database.DB_PATH = Path(self.temp_dir.name) / "database.db"
        database.init_db()
        main.ADMIN_IDS[:] = [777]
        main.spam_tracker.clear()
        main.spam_warned.clear()

    def tearDown(self):
        database.close_db()
        self.temp_dir.cleanup()

    def _new_offer(self, capacity=2, duration=60):
        raw_token = hashlib.sha256(os.urandom(24)).hexdigest()
        token_hash = hashlib.sha256(raw_token.encode()).hexdigest()
        offer_id, _ = database.db_create_offer(
            token_hash, "اختبار عرض", capacity, duration,
            {"usdt": {"price": "5", "wallet_trc20": "T-wallet"}}, 777,
        )
        return offer_id, token_hash

    def test_offer_capacity_is_unique_per_user_and_atomic(self):
        offer_id, token_hash = self._new_offer(capacity=2)
        first, first_claim, first_status = database.db_claim_offer(token_hash, 1101)
        repeated_offer, repeated_claim, repeated_status = database.db_claim_offer(token_hash, 1101)
        second_offer, second_claim, second_status = database.db_claim_offer(token_hash, 1102)
        full_offer, full_claim, full_status = database.db_claim_offer(token_hash, 1103)

        self.assertEqual(first_status, "claimed")
        self.assertEqual(repeated_status, "existing")
        self.assertEqual(first_claim["id"], repeated_claim["id"])
        self.assertEqual(second_status, "claimed")
        self.assertEqual(full_status, "sold_out")
        self.assertIsNone(full_claim)
        self.assertEqual(database.db_get_offer(offer_id)["claimed_count"], 2)
        self.assertEqual(second_offer["status"], "sold_out")

    def test_offer_expiry_is_enforced_before_claim(self):
        offer_id, token_hash = self._new_offer(capacity=5, duration=60)
        expired_at = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=5)).isoformat()
        with database.db_lock:
            conn = database.get_db()
            conn.execute("UPDATE offers SET expires_at=?,expiration_mode='global' WHERE id=?", (expired_at, offer_id))
            conn.commit()
        _, claim, status = database.db_claim_offer(token_hash, 1201)
        self.assertEqual(status, "expired")
        self.assertIsNone(claim)
        self.assertEqual(database.db_get_offer(offer_id)["status"], "expired")

    def test_offer_timer_starts_per_user_on_first_open(self):
        _, token_hash = self._new_offer(capacity=3, duration=30)
        before = datetime.datetime.now(datetime.timezone.utc)
        _, first_claim, first_status = database.db_claim_offer(token_hash, 1211)
        _, second_claim, second_status = database.db_claim_offer(token_hash, 1212)
        after = datetime.datetime.now(datetime.timezone.utc)
        self.assertEqual((first_status, second_status), ("claimed", "claimed"))
        first_expiry = datetime.datetime.fromisoformat(first_claim["expires_at"])
        second_expiry = datetime.datetime.fromisoformat(second_claim["expires_at"])
        self.assertGreaterEqual(first_expiry, before + datetime.timedelta(minutes=30))
        self.assertLessEqual(second_expiry, after + datetime.timedelta(minutes=30))
        self.assertNotEqual(first_claim["expires_at"], second_claim["expires_at"])

    def test_offer_card_shows_offer_times_and_hides_visa_url_in_button(self):
        import json
        from handlers.offers import _claim_card
        future = (datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(minutes=30)).isoformat()
        claim = {
            "id": 82, "user_id": 1282, "title": "عرض تجريبي", "duration_minutes": 30,
            "claim_expires_at": future, "offer_status": "active",
            "payment_settings_json": json.dumps({"visa": {"price": "12.50"}}, ensure_ascii=False),
        }
        text, _ = _claim_card(claim, None)
        self.assertIn("العرض متاح لمدة <b>30 دقيقة</b> من انطلاقه", text)
        self.assertIn("بدأ العرض الساعة <b>", text)
        self.assertIn("سينتهي في تمام الساعة <b>", text)
        self.assertIn("باقي <b>", text)
        self.assertNotIn("202", text)
        visa_payment = {"gateway": "visa", "status": "awaiting_external_payment", "visa_url": "https://payments.example.test/offer?a=1&b=2", "amount": "12.50", "id": 91}
        text, keyboard = _claim_card(claim, visa_payment)
        self.assertNotIn(visa_payment["visa_url"], text)
        self.assertNotIn("رابط الدفع:", text)
        self.assertTrue(any(button.url == visa_payment["visa_url"] for row in keyboard.inline_keyboard for button in row))

    def test_visa_link_update_notifies_with_one_replacement_card(self):
        from handlers.offers import _replace_claim_card_with_notification

        offer_id, token_hash = self._new_offer(capacity=1)
        _, claim, _ = database.db_claim_offer(token_hash, 1283)
        database.db_set_offer_claim_view(claim["id"], 1283, 1283, 8111)
        payment_id, _ = database.db_create_offer_payment(offer_id, claim["id"], 1283, "visa", "12.50")
        url = "https://payments.example.test/secure-card-page"
        self.assertTrue(database.db_attach_offer_visa_url(payment_id, url)[0])
        payment = database.db_get_offer_payment(payment_id)
        claim = database.db_get_offer_claim(claim["id"], 1283)
        bot = FakeBot()

        asyncio.run(_replace_claim_card_with_notification(SimpleNamespace(bot=bot), claim, payment))

        self.assertEqual(len(bot.sent), 1)
        self.assertEqual(bot.deleted, [(1283, 8111)])
        sent_text = bot.sent[0][1]["text"]
        self.assertNotIn(url, sent_text)
        buttons = [button for row in bot.sent[0][1]["reply_markup"].inline_keyboard for button in row]
        self.assertTrue(any(button.text == "فتح صفحة الدفع" and button.url == url for button in buttons))
        self.assertEqual(database.db_get_offer_claim(claim["id"], 1283)["view_message_id"], 7001)

    def test_offer_description_is_saved_shown_and_returns_to_current_payment_card(self):
        from handlers.offers import _claim_card, offer_user_callback

        raw_token = hashlib.sha256(os.urandom(24)).hexdigest()
        token_hash = hashlib.sha256(raw_token.encode()).hexdigest()
        offer_id, _ = database.db_create_offer(
            token_hash, "عرض التفاصيل", 2, 60,
            {"usdt": {"price": "5", "wallet_trc20": "T-wallet"}},
            777, description="وصف الاشتراك\nيشمل جميع المزايا.",
        )
        _, claim, result = database.db_claim_offer(token_hash, 1291)
        self.assertEqual(result, "claimed")
        saved = database.db_get_offer_claim(claim["id"], 1291)
        self.assertEqual(saved["description"], "وصف الاشتراك\nيشمل جميع المزايا.")
        text, keyboard = _claim_card(saved, None)
        detail_button = next(
            button for row in keyboard.inline_keyboard for button in row
            if button.callback_data == f"offer:details:{claim['id']}"
        )
        self.assertEqual(detail_button.text, "📄 تفاصيل الاشتراك")

        payment_id, status = database.db_create_offer_payment(
            offer_id, claim["id"], 1291, "usdt", "5"
        )
        self.assertEqual(status, "ok")
        self.assertTrue(database.db_submit_offer_payment_txid(payment_id, 1291, "details-test-txid")[0])
        context = SimpleNamespace(user_data={}, bot=FakeBot())
        update = SimpleNamespace(effective_user=FakeUser(1291))
        details_query = FakeQuery(f"offer:details:{claim['id']}")
        update.callback_query = details_query
        asyncio.run(offer_user_callback(update, context, details_query.data))
        self.assertIn("وصف الاشتراك", details_query.edits[0][0])
        self.assertIn("يشمل جميع المزايا.", details_query.edits[0][0])
        self.assertEqual(
            details_query.edits[0][1]["reply_markup"].inline_keyboard[-1][0].callback_data,
            f"offer:back:{claim['id']}",
        )

        back_query = FakeQuery(f"offer:back:{claim['id']}")
        back_query.message.chat_id = 1291
        update.callback_query = back_query
        asyncio.run(offer_user_callback(update, context, back_query.data))
        self.assertIn("قيد المراجعة اليدوية", back_query.edits[0][0])
        self.assertEqual(context.user_data.get("offer_waiting_payment_id"), None)
        self.assertEqual(back_query.edits[0][1]["reply_markup"].inline_keyboard[-1][0].callback_data,
                         f"offer:details:{claim['id']}")

    def test_offer_description_column_migrates_existing_offer_rows(self):
        offer_id, _ = self._new_offer(capacity=2)
        with database.db_lock:
            conn = database.get_db()
            conn.execute("ALTER TABLE offers DROP COLUMN description")
            conn.commit()
        database.init_db()
        offer = database.db_get_offer(offer_id)
        self.assertEqual(offer["title"], "اختبار عرض")
        self.assertEqual(offer["description"], "")

    def test_offer_payment_methods_are_enabled_globally_and_visa_link_is_shared(self):
        from handlers.offers import _enabled_configured_methods, _settings_menu, _claim_payment_snapshot

        database.db_set_offer_payment_settings("usdt", "5", wallet_trc20="T-wallet")
        database.db_set_offer_payment_settings("sham_usd", "10", payment_code="SHAM-CODE")
        database.db_set_offer_payment_enabled("usdt", True)
        database.db_set_offer_payment_enabled("sham_usd", False)

        settings = {method: database.db_get_offer_payment_settings(method) for method in ("usdt", "sham_usd", "visa")}
        self.assertEqual(_enabled_configured_methods(settings), ["usdt"])
        _, keyboard = _settings_menu()
        callbacks = [button.callback_data for row in keyboard.inline_keyboard for button in row]
        self.assertIn("offer_admin:toggle_active:usdt", callbacks)
        self.assertIn("offer_admin:toggle_active:sham_usd", callbacks)
        self.assertIn("offer_admin:public_visa_url", callbacks)

        visa_url = "https://payments.example.test/shared-checkout"
        database.db_set_offer_public_visa_url(visa_url)
        database.db_set_offer_payment_settings("visa", "12.50")
        visa_settings = database.db_get_offer_payment_settings("visa")
        self.assertEqual(visa_settings["public_visa_url"], visa_url)
        database.db_set_offer_payment_enabled("visa", True)

        offer_id, token_hash = self._new_offer(capacity=1)
        _, claim, _ = database.db_claim_offer(token_hash, 1288)
        with database.db_lock:
            database.get_db().execute(
                "UPDATE offers SET payment_settings_json=? WHERE id=?",
                ('{"visa":{"price":"12.50"}}', offer_id),
            )
            database.get_db().commit()
        claim = database.db_get_offer_claim(claim["id"], 1288)
        self.assertEqual(list(_claim_payment_snapshot(claim)), ["usdt", "visa"])
        self.assertEqual(_claim_payment_snapshot(claim)["visa"]["public_visa_url"], visa_url)
        payment_id, status = database.db_create_offer_payment(
            offer_id, claim["id"], 1288, "visa", "12.50", visa_url=visa_url
        )
        self.assertEqual(status, "ok")
        payment = database.db_get_offer_payment(payment_id)
        self.assertEqual(payment["status"], "awaiting_external_payment")
        self.assertEqual(payment["visa_url"], visa_url)

    def test_skip_offer_details_callback_creates_offer(self):
        class CreationBot(FakeBot):
            async def get_me(self):
                return SimpleNamespace(username="sample_offer_bot")

        user = FakeUser(777)
        database.db_set_offer_payment_settings("usdt", "5", wallet_trc20="T-wallet")
        database.db_set_offer_payment_enabled("usdt", True)
        context = SimpleNamespace(
            user_data={
                "offer_admin_flow": {
                    "kind": "offer_create", "step": "description",
                    "title": "عرض بلا تفاصيل", "capacity": 3, "duration": 60,
                    "payment_snapshot": {"usdt": database.db_get_offer_payment_settings("usdt")},
                    "enabled_methods": ["usdt"],
                },
                "offer_admin_prompt": {"chat_id": user.id, "message_id": 501},
            },
            bot=CreationBot(),
        )
        update = SimpleNamespace(effective_user=user)
        query = FakeQuery("offer_admin:skip_details")
        query.message.chat_id = user.id
        update.callback_query = query

        asyncio.run(main.handle_callback(update, context))

        offers = database.db_list_offers(limit=10)
        self.assertEqual(len(offers), 1)
        self.assertEqual(offers[0]["title"], "عرض بلا تفاصيل")
        self.assertEqual(offers[0]["description"], "")
        self.assertNotIn("offer_admin_flow", context.user_data)
        self.assertIn("تم إنشاء العرض", context.bot.edited[0][2])

    def test_legacy_offer_payment_settings_migrate_once_and_preserve_later_disable(self):
        database.db_set_offer_payment_settings("usdt", "5", wallet_trc20="T-wallet")
        with database.db_lock:
            conn = database.get_db()
            conn.execute("ALTER TABLE offer_payment_settings DROP COLUMN enabled")
            conn.execute("ALTER TABLE offer_payment_settings DROP COLUMN public_visa_url")
            conn.commit()

        database.init_db()
        self.assertEqual(database.db_get_offer_payment_settings("usdt")["enabled"], 1)
        database.db_set_offer_payment_enabled("usdt", False)
        database.init_db()
        self.assertEqual(database.db_get_offer_payment_settings("usdt")["enabled"], 0)

    def test_approved_offer_sends_success_with_private_channels_button_and_removes_offer_card(self):
        from handlers.offers import _notify_user_offer_decision

        user_id = 1292
        database.db_upsert_user(FakeUser(user_id))
        offer_id, token_hash = self._new_offer(capacity=1)
        _, claim, _ = database.db_claim_offer(token_hash, user_id)
        database.db_set_offer_claim_view(claim["id"], user_id, user_id, 8120)
        payment_id, _ = database.db_create_offer_payment(offer_id, claim["id"], user_id, "usdt", "5")
        self.assertTrue(database.db_submit_offer_payment_txid(payment_id, user_id, "approved-offer-txid")[0])
        self.assertTrue(database.db_decide_offer_payment(payment_id, True))
        payment = database.db_get_offer_payment(payment_id)
        bot = FakeBot()

        asyncio.run(_notify_user_offer_decision(SimpleNamespace(bot=bot), payment, True))

        self.assertEqual(len(bot.sent), 1)
        self.assertIn("تم تفعيل اشتراكك بنجاح", bot.sent[0][1]["text"])
        buttons = [button for row in bot.sent[0][1]["reply_markup"].inline_keyboard for button in row]
        self.assertEqual(buttons[0].callback_data, "private_channels")
        self.assertEqual(bot.deleted, [(user_id, 8120)])
        self.assertEqual(database.db_get_offer_claim(claim["id"], user_id)["view_message_id"], 7001)

    def test_offer_expiry_sweep_skips_submitted_review_requests(self):
        offer_id, token_hash = self._new_offer(capacity=2, duration=60)
        _, submitted_claim, _ = database.db_claim_offer(token_hash, 1221)
        _, unsubmitted_claim, _ = database.db_claim_offer(token_hash, 1222)
        submitted_payment, _ = database.db_create_offer_payment(offer_id, submitted_claim["id"], 1221, "usdt", "5")
        database.db_submit_offer_payment_txid(submitted_payment, 1221, "review-before-expiry")
        waiting_payment, _ = database.db_create_offer_payment(offer_id, unsubmitted_claim["id"], 1222, "usdt", "5")
        expired_at = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=5)).isoformat()
        with database.db_lock:
            conn = database.get_db()
            conn.execute("UPDATE offer_claims SET expires_at=? WHERE id=?", (expired_at, unsubmitted_claim["id"]))
            conn.execute("UPDATE offer_payments SET expires_at=? WHERE id=?", (expired_at, waiting_payment))
            conn.commit()
        expired = database.db_expire_due_offer_claims()
        self.assertEqual([row["id"] for row in expired], [unsubmitted_claim["id"]])
        self.assertEqual(database.db_get_offer_payment(submitted_payment)["status"], "pending")
        self.assertEqual(database.db_get_offer_payment(waiting_payment)["status"], "expired")

    def test_expired_offer_card_is_deleted_and_replaced_with_notice(self):
        from handlers.offers import expire_due_offer_claims_job
        offer_id, token_hash = self._new_offer(capacity=1, duration=30)
        _, claim, _ = database.db_claim_offer(token_hash, 1225)
        database.db_set_offer_claim_view(claim["id"], 1225, 1225, 8123)
        expired_at = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=2)).isoformat()
        with database.db_lock:
            database.get_db().execute("UPDATE offer_claims SET expires_at=? WHERE id=?", (expired_at, claim["id"]))
            database.get_db().commit()
        bot = FakeBot()
        asyncio.run(expire_due_offer_claims_job(SimpleNamespace(bot=bot)))
        self.assertEqual(bot.deleted, [(1225, 8123)])
        self.assertIn("انتهت صلاحية هذا العرض", bot.sent[0][1]["text"])
        saved = database.db_get_offer_claim(claim["id"], 1225)
        self.assertEqual(saved["view_message_id"], 7001)

    def test_missing_expired_offer_card_is_ignored_and_notice_is_sent_once(self):
        from telegram.error import BadRequest
        from handlers.offers import expire_due_offer_claims_job

        _, token_hash = self._new_offer(capacity=1, duration=30)
        _, claim, _ = database.db_claim_offer(token_hash, 1226)
        database.db_set_offer_claim_view(claim["id"], 1226, 1226, 8999)
        expired_at = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=2)).isoformat()
        with database.db_lock:
            database.get_db().execute("UPDATE offer_claims SET expires_at=? WHERE id=?", (expired_at, claim["id"]))
            database.get_db().commit()

        class MissingCardBot(FakeBot):
            async def delete_message(self, chat_id, message_id):
                self.deleted.append((chat_id, message_id))
                raise BadRequest("Message to delete not found")

        bot = MissingCardBot()
        context = SimpleNamespace(bot=bot)
        asyncio.run(expire_due_offer_claims_job(context))
        asyncio.run(expire_due_offer_claims_job(context))

        self.assertEqual(bot.deleted, [(1226, 8999)])
        self.assertEqual(len(bot.sent), 1)
        self.assertIn("انتهت صلاحية هذا العرض", bot.sent[0][1]["text"])
        self.assertEqual(database.db_get_offer_claim(claim["id"], 1226)["expiration_notice_sent"], 1)

    def test_blocked_user_expiration_notice_is_not_retried(self):
        from handlers.offers import expire_due_offer_claims_job

        user_id = 1227
        database.db_upsert_user(FakeUser(user_id))
        _, token_hash = self._new_offer(capacity=1, duration=30)
        _, claim, _ = database.db_claim_offer(token_hash, user_id)
        database.db_set_offer_claim_view(claim["id"], user_id, user_id, 9000)
        expired_at = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=2)).isoformat()
        with database.db_lock:
            database.get_db().execute("UPDATE offer_claims SET expires_at=? WHERE id=?", (expired_at, claim["id"]))
            database.get_db().commit()

        bot = FakeBot(forbidden_ids={user_id})
        context = SimpleNamespace(bot=bot)
        asyncio.run(expire_due_offer_claims_job(context))
        asyncio.run(expire_due_offer_claims_job(context))

        self.assertEqual(len(bot.sent), 1)
        with database.db_lock:
            status = database.get_db().execute(
                "SELECT expiration_notice_sent FROM offer_claims WHERE id=?", (claim["id"],)
            ).fetchone()[0]
            blocked = database.get_db().execute(
                "SELECT is_blocked FROM users WHERE user_id=?", (user_id,)
            ).fetchone()[0]
        self.assertEqual(status, 1)
        self.assertEqual(blocked, 1)

    def test_offer_txid_is_unique_and_decision_is_one_time(self):
        offer_id, token_hash = self._new_offer(capacity=2)
        _, claim, result = database.db_claim_offer(token_hash, 1301)
        self.assertEqual(result, "claimed")
        user = FakeUser(1301, "Offer_User", "offer_user")
        database.db_upsert_user(user)
        payment_id, status = database.db_create_offer_payment(offer_id, claim["id"], user.id, "usdt", "5")
        self.assertEqual(status, "ok")
        submitted, code = database.db_submit_offer_payment_txid(payment_id, user.id, "offer-txid-unique")
        self.assertTrue(submitted)
        self.assertEqual(code, "submitted")

        other_offer_id, other_token = self._new_offer(capacity=1)
        _, other_claim, _ = database.db_claim_offer(other_token, 1302)
        second_user = FakeUser(1302, "Other_User", "other_user")
        database.db_upsert_user(second_user)
        other_payment, other_status = database.db_create_offer_payment(
            other_offer_id, other_claim["id"], second_user.id, "usdt", "5"
        )
        self.assertEqual(other_status, "ok")
        duplicate, duplicate_code = database.db_submit_offer_payment_txid(
            other_payment, second_user.id, "offer-txid-unique"
        )
        self.assertFalse(duplicate)
        self.assertEqual(duplicate_code, "duplicate")

        self.assertTrue(database.db_decide_offer_payment(payment_id, True))
        self.assertFalse(database.db_decide_offer_payment(payment_id, True))
        with database.db_lock:
            vip = database.get_db().execute(
                "SELECT sub_status,sub_type FROM users WHERE user_id=?", (user.id,)
            ).fetchone()
        self.assertEqual(tuple(vip), ("active", "VIP"))

    def test_offer_visa_return_enters_manual_review_without_standard_payment_record(self):
        offer_id, token_hash = self._new_offer(capacity=1)
        _, claim, result = database.db_claim_offer(token_hash, 1401)
        self.assertEqual(result, "claimed")
        user = FakeUser(1401, "Visa_User", "visa_user")
        database.db_upsert_user(user)
        payment_id, status = database.db_create_offer_payment(
            offer_id, claim["id"], user.id, "visa", "12.50"
        )
        self.assertEqual(status, "ok")
        payment = database.db_get_offer_payment(payment_id)
        self.assertEqual(payment["status"], "awaiting_admin_link")
        attached, attach_status = database.db_attach_offer_visa_url(
            payment_id, "https://payments.example.test/offer/1401"
        )
        self.assertTrue(attached)
        self.assertEqual(attach_status, "ok")
        submitted, submit_status = database.db_submit_offer_visa_paid(payment_id, user.id)
        self.assertTrue(submitted)
        self.assertEqual(submit_status, "submitted")
        self.assertEqual(database.db_get_offer_payment(payment_id)["status"], "pending")
        with database.db_lock:
            conn = database.get_db()
            offer_rows = conn.execute("SELECT COUNT(*) FROM offer_payments WHERE id=?", (payment_id,)).fetchone()[0]
            standard_rows = conn.execute("SELECT COUNT(*) FROM payments WHERE user_id=?", (user.id,)).fetchone()[0]
        self.assertEqual(offer_rows, 1)
        self.assertEqual(standard_rows, 0)

    def test_offer_receipts_are_saved_only_in_offer_payments_with_gateway_rules(self):
        offer_id, token_hash = self._new_offer(capacity=4)
        _, sham_claim, _ = database.db_claim_offer(token_hash, 1501)
        _, usdt_claim, _ = database.db_claim_offer(token_hash, 1502)
        _, visa_claim, _ = database.db_claim_offer(token_hash, 1503)
        _, sham_pdf_claim, _ = database.db_claim_offer(token_hash, 1504)
        sham_id, _ = database.db_create_offer_payment(offer_id, sham_claim["id"], 1501, "sham_usd", "10")
        usdt_id, _ = database.db_create_offer_payment(offer_id, usdt_claim["id"], 1502, "usdt", "5")
        visa_id, _ = database.db_create_offer_payment(offer_id, visa_claim["id"], 1503, "visa", "12")
        sham_pdf_id, _ = database.db_create_offer_payment(offer_id, sham_pdf_claim["id"], 1504, "sham_syp", "1000")
        self.assertEqual(database.db_submit_offer_payment_receipt(sham_id, 1501, "telegram-photo", "photo")[0], True)
        self.assertEqual(database.db_submit_offer_payment_receipt(sham_pdf_id, 1504, "telegram-sham-pdf", "pdf", "receipt.pdf")[0], True)
        self.assertEqual(database.db_submit_offer_payment_receipt(usdt_id, 1502, "telegram-pdf", "pdf")[1], "invalid")
        self.assertEqual(database.db_submit_offer_payment_receipt(usdt_id, 1502, "telegram-usdt-photo", "photo")[0], True)
        self.assertEqual(database.db_submit_offer_payment_receipt(visa_id, 1503, "visa-photo", "photo")[1], "not_waiting")
        self.assertEqual(database.db_get_offer_payment(sham_id)["proof_file_id"], "telegram-photo")
        self.assertEqual(database.db_get_offer_payment(sham_pdf_id)["proof_type"], "pdf")
        self.assertEqual(database.db_get_offer_payment(usdt_id)["proof_type"], "photo")
        with database.db_lock:
            standard_rows = database.get_db().execute("SELECT COUNT(*) FROM payments").fetchone()[0]
        self.assertEqual(standard_rows, 0)

    def test_offer_payment_settings_save_refreshes_previous_navigation_snapshot(self):
        from handlers.offers import _replace_admin_current_card
        from telegram import InlineKeyboardMarkup, InlineKeyboardButton

        current = "⚙️ بوابات دفع العروض المستقلة\nشام كاش — دولار: جاهزة"
        context = SimpleNamespace(
            user_data={
                "offer_admin_prompt": {"chat_id": 777, "message_id": 501},
                "admin_navigation_stack": [{
                    "text": "⚙️ بوابات دفع العروض المستقلة\nشام كاش — دولار: غير مكتملة",
                    "entities": None,
                    "reply_markup": None,
                }],
            },
            bot=FakeBot(),
        )
        keyboard = InlineKeyboardMarkup([[InlineKeyboardButton("رجوع", callback_data="offer_admin:home")]])
        asyncio.run(_replace_admin_current_card(
            context, 777, current, keyboard, "HTML", refresh_settings_snapshot=True
        ))

        snapshot = context.user_data["admin_navigation_stack"][-1]
        self.assertEqual(snapshot["text"], current)
        self.assertIs(snapshot["reply_markup"], keyboard)

    def test_offer_admin_back_buttons_follow_explicit_hierarchy(self):
        from handlers.offers import _offer_admin_home, _settings_menu, _offer_list, _offer_detail, _payment_log

        def back_callback(markup):
            return markup.inline_keyboard[-1][0].callback_data

        _, home_keyboard = _offer_admin_home()
        _, settings_keyboard = _settings_menu()
        _, list_keyboard = _offer_list(0)
        offer_id, _ = self._new_offer(capacity=2)
        _, detail_keyboard = _offer_detail(offer_id)
        _, log_keyboard = _payment_log(offer_id, 0)
        self.assertEqual(back_callback(home_keyboard), "offer_admin:admin_home")
        self.assertEqual(back_callback(settings_keyboard), "offer_admin:home")
        self.assertEqual(back_callback(list_keyboard), "offer_admin:home")
        self.assertEqual(back_callback(detail_keyboard), "offer_admin:list:0")
        self.assertEqual(back_callback(log_keyboard), f"offer_admin:detail:{offer_id}")

    def test_offer_navigation_bypasses_stale_generic_admin_back_stack(self):
        from handlers.admin import handle_admin_callback

        context = SimpleNamespace(user_data={
            "admin_navigation_stack": [{"text": "stale page", "reply_markup": None}],
        }, bot=FakeBot())
        query = FakeQuery("offer_admin:home")
        query.message.chat_id = 777
        update = SimpleNamespace(callback_query=query, effective_user=FakeUser(777))
        asyncio.run(handle_admin_callback(update, context))
        self.assertIn("إدارة العروض", query.edits[-1][0])
        self.assertNotIn("admin_navigation_stack", context.user_data)

        context.user_data["admin_navigation_stack"] = [{"text": "stale page", "reply_markup": None}]
        root_query = FakeQuery("offer_admin:admin_home")
        root_update = SimpleNamespace(callback_query=root_query, effective_user=FakeUser(777))
        asyncio.run(handle_admin_callback(root_update, context))
        self.assertNotIn("stale page", root_query.edits[-1][0])
        self.assertNotIn("admin_navigation_stack", context.user_data)

        context.user_data["admin_navigation_stack"] = [{"text": "stale page", "reply_markup": None}]
        legacy_query = FakeQuery("adm_back")
        legacy_query.message.text = "🎁 إدارة العروض\n"
        legacy_update = SimpleNamespace(callback_query=legacy_query, effective_user=FakeUser(777))
        asyncio.run(handle_admin_callback(legacy_update, context))
        self.assertNotIn("stale page", legacy_query.edits[-1][0])
        self.assertNotIn("admin_navigation_stack", context.user_data)

    def test_01_fresh_schema_matches_advanced_schema(self):
        conn = database.get_db()
        expected = {
            "payments": {"phone", "updated_at", "pay_code", "reject_reason"},
            "messages_log": {"msg_type"},
            "broadcast_log": {"targets_json", "last_index", "status", "blocked_count"},
            "users": {"is_blocked", "is_banned"},
            "support_tickets": {"user_id", "status", "created_at", "closed_at"},
            "support_ticket_messages": {"ticket_id", "sender_id", "sender_role", "message"},
        }
        for table, required in expected.items():
            actual = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
            self.assertTrue(required <= actual, f"{table} missing {required - actual}")

    def test_02_legacy_schema_migrates_without_data_loss(self):
        database.close_db()
        legacy_path = Path(self.temp_dir.name) / "legacy.db"
        conn = sqlite3.connect(legacy_path)
        conn.executescript("""
            CREATE TABLE users(user_id INTEGER PRIMARY KEY, username TEXT, first_name TEXT, last_name TEXT,
              phone TEXT, points INTEGER DEFAULT 0, referred_by INTEGER, join_date TEXT, last_seen TEXT,
              is_banned INTEGER DEFAULT 0, sub_status TEXT DEFAULT 'none', sub_type TEXT DEFAULT '');
            CREATE TABLE payments(id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER, sub_type TEXT,
              pay_method TEXT, pay_code TEXT, status TEXT DEFAULT 'pending', created_at TEXT);
            CREATE TABLE messages_log(id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER, username TEXT,
              first_name TEXT, message TEXT, created_at TEXT);
            INSERT INTO users(user_id,first_name) VALUES (456,'Existing');
        """)
        conn.commit()
        conn.close()
        database.DB_PATH = legacy_path
        database.init_db()
        row = database.get_db().execute("SELECT first_name,is_blocked FROM users WHERE user_id=456").fetchone()
        self.assertEqual(row["first_name"], "Existing")
        self.assertEqual(row["is_blocked"], 0)
        self.assertTrue(
            {"updated_at", "reject_reason"}
            <= {r[1] for r in database.get_db().execute("PRAGMA table_info(payments)")}
        )

    def test_03_payment_txid_is_inserted_once_case_insensitively(self):
        database.db_upsert_user(FakeUser())
        first_id, duplicate = database.db_insert_payment_if_new(1001, "VIP", "usdt", "TxID-ABC")
        second_id, duplicate_again = database.db_insert_payment_if_new(2002, "VIP", "usdt", "txid-abc")
        self.assertIsNotNone(first_id)
        self.assertFalse(duplicate)
        self.assertIsNone(second_id)
        self.assertTrue(duplicate_again)
        count = database.get_db().execute("SELECT COUNT(*) FROM payments").fetchone()[0]
        self.assertEqual(count, 1)

    def test_04_payment_decision_is_atomic_and_only_pending_once(self):
        database.db_upsert_user(FakeUser())
        payment_id, _ = database.db_insert_payment_if_new(1001, "VIP", "usdt", "unique-001")
        self.assertFalse(database.db_decide_payment(payment_id, 2002, approved=True))
        self.assertTrue(database.db_decide_payment(payment_id, 1001, approved=True))
        self.assertFalse(database.db_decide_payment(payment_id, 1001, approved=False))
        row = database.get_db().execute(
            "SELECT status FROM payments WHERE id=?", (payment_id,)
        ).fetchone()
        user = database.get_db().execute(
            "SELECT sub_status FROM users WHERE user_id=1001"
        ).fetchone()
        self.assertEqual(row["status"], "approved")
        self.assertEqual(user["sub_status"], "active")

    def test_05_non_admin_cannot_trigger_admin_callback(self):
        database.db_upsert_user(FakeUser())
        payment_id, _ = database.db_insert_payment_if_new(1001, "VIP", "usdt", "admin-check")
        query = FakeQuery(f"adm_ok_1001_{payment_id}")
        update = SimpleNamespace(callback_query=query, effective_user=FakeUser(9000))
        context = SimpleNamespace(user_data={}, bot=FakeBot())
        asyncio.run(main.handle_callback(update, context))
        status = database.get_db().execute(
            "SELECT status FROM payments WHERE id=?", (payment_id,)
        ).fetchone()[0]
        self.assertEqual(status, "pending")
        self.assertEqual(len(query.answers), 1)

    def test_06_payment_input_escapes_markdown_and_duplicate_sends_no_admin_alert(self):
        user = FakeUser(1001, "Name_[x]")
        bot = FakeBot()
        context = SimpleNamespace(user_data={
            "waiting_code": True, "pay_method": "usdt", "sub_type": "VIP"
        }, bot=bot)
        first_message = FakeMessage("https://example.test/tx?id=1&tag=*x*")
        update = SimpleNamespace(effective_user=user, message=first_message)
        asyncio.run(main.handle_text(update, context))
        self.assertEqual(len(bot.sent), 1)
        self.assertIn(r"\*x\*", bot.sent[0][1]["text"])
        self.assertEqual(len(first_message.replies), 1)
        duplicate_message = FakeMessage("https://example.test/tx?id=1&tag=*x*")
        update.message = duplicate_message
        asyncio.run(main.handle_text(update, context))
        self.assertEqual(len(bot.sent), 1)
        self.assertFalse(context.user_data["waiting_code"])
        self.assertEqual(database.get_db().execute("SELECT COUNT(*) FROM payments").fetchone()[0], 1)

    def test_07_overlong_txid_is_not_persisted_or_forwarded(self):
        bot = FakeBot()
        context = SimpleNamespace(user_data={"waiting_code": True}, bot=bot)
        message = FakeMessage("x" * (database.MAX_TXID_LENGTH + 1))
        update = SimpleNamespace(effective_user=FakeUser(), message=message)
        asyncio.run(main.handle_text(update, context))
        self.assertEqual(bot.sent, [])
        self.assertEqual(database.get_db().execute("SELECT COUNT(*) FROM payments").fetchone()[0], 0)
        self.assertTrue(context.user_data["waiting_code"])

    def test_08_broadcast_progress_resumes_and_marks_blocked_user(self):
        database.db_upsert_user(FakeUser(1001))
        database.db_upsert_user(FakeUser(1002))
        targets = [1001, 1002]
        broadcast_id = database.db_create_broadcast(777, "hello *users*", targets)
        bot = FakeBot(forbidden_ids={1002})
        status_message = FakeStatusMessage()
        asyncio.run(main.run_broadcast(bot, broadcast_id, "hello *users*", targets, 0, 0, 0, status_message))
        record = database.get_db().execute(
            "SELECT last_index,sent_count,fail_count,status FROM broadcast_log WHERE id=?",
            (broadcast_id,),
        ).fetchone()
        blocked = database.get_db().execute(
            "SELECT is_blocked FROM users WHERE user_id=1002"
        ).fetchone()[0]
        self.assertEqual(tuple(record), (2, 1, 1, "completed"))
        self.assertEqual(blocked, 1)
        self.assertIn(r"\*users\*", bot.sent[0][1]["text"])
        self.assertEqual(len(status_message.edits), 1)

    def test_09_welcome_copy_includes_formatted_first_name(self):
        welcome = main.TEXT["welcome"].format(first_name="Alice")

        self.assertTrue(
            welcome.startswith("✨ *أهـلاً و سـهـلاً Alice!* ✨")
        )
        self.assertNotIn("{first_name}", welcome)

    def test_10_channel_buttons_keep_three_columns_and_main_actions_last(self):
        markup = main.build_channels_keyboard()
        rows = markup.inline_keyboard
        channel_rows = rows[:-3]
        self.assertTrue(all(1 <= len(row) <= 3 for row in channel_rows))
        self.assertTrue(all(len(row) == 3 for row in channel_rows[:-1]))
        self.assertEqual(rows[-3][0].callback_data, "noop")
        self.assertEqual(rows[-2][0].callback_data, "private_sub")
        self.assertEqual(rows[-1][0].callback_data, "support")

    def test_11_start_command_renders_welcome_and_keyboard(self):
        user = FakeUser(1101, "Alice")
        message = FakeMessage()
        update = SimpleNamespace(effective_user=user, message=message)
        asyncio.run(main.cmd_start(update, SimpleNamespace(user_data={}, args=[])))
        self.assertEqual(message.replies[0][0], main.TEXT["welcome"].format(first_name="Alice"))
        self.assertIsNotNone(message.replies[0][1]["reply_markup"])
        self.assertEqual(message.replies[0][1]["parse_mode"], main.ParseMode.MARKDOWN)
        asyncio.run(
            main.cmd_start(update, SimpleNamespace(user_data={}, args=[]))
        )
    def test_12_help_command_points_to_support_memos(self):
        message = FakeMessage()
        update = SimpleNamespace(effective_user=FakeUser(1201), message=message)
        asyncio.run(main.cmd_help(update, SimpleNamespace(user_data={})))
        self.assertIn("فتح المحادثة", message.replies[0][0])
        self.assertIn("سجل المحادثة", message.replies[0][0])
        self.assertNotIn("@VNBNV", message.replies[0][0])

    def test_13_admin_approval_callback_notifies_user_and_replay_is_ignored(self):
        database.db_upsert_user(FakeUser(1301))
        payment_id, _ = database.db_insert_payment_if_new(1301, "VIP", "usdt", "approve-once")
        bot = FakeBot()
        context = SimpleNamespace(user_data={}, bot=bot)
        update = SimpleNamespace(
            effective_user=FakeUser(777),
            callback_query=FakeQuery(f"adm_ok_1301_{payment_id}"),
        )
        asyncio.run(main.handle_callback(update, context))
        self.assertEqual(len(bot.sent), 1)
        self.assertEqual(update.callback_query.edits, [("admin payment request\n\n🟢 تم القبول والتفعيل ✅", {})])
        replay = FakeQuery(f"adm_ok_1301_{payment_id}")
        update.callback_query = replay
        asyncio.run(main.handle_callback(update, context))
        self.assertEqual(len(bot.sent), 1)
        self.assertEqual(replay.edits, [])

    def test_14_support_and_start_callbacks_remain_functional(self):
        context = SimpleNamespace(user_data={}, bot=FakeBot())
        update = SimpleNamespace(effective_user=FakeUser(1401))
        support = FakeQuery("support")
        update.callback_query = support
        asyncio.run(main.handle_callback(update, context))
        self.assertIn("المحادثة مع الدعم", support.edits[0][0])
        support_buttons = [
            button
            for row in support.edits[0][1]["reply_markup"].inline_keyboard
            for button in row
        ]
        self.assertIn("conversation:send:", support_buttons[0].callback_data)
        self.assertFalse(any(button.url for button in support_buttons))
        context.user_data.update({
            "admin_action": "broadcast_normal",
            "waiting_code": True,
            "broadcast_flow": {"message": "pending"},
        })
        start = FakeQuery("main_menu")
        update.callback_query = start
        asyncio.run(main.handle_callback(update, context))
        self.assertTrue(start.edits)
        self.assertIn("Test", start.edits[0][0])
        self.assertIsNotNone(start.edits[0][1].get("reply_markup"))
        main_keyboard = start.edits[0][1]["reply_markup"].inline_keyboard
        self.assertTrue(
            any(button.callback_data == "support" for row in main_keyboard for button in row)
        )
        self.assertNotIn("admin_action", context.user_data)
        self.assertNotIn("broadcast_flow", context.user_data)
        self.assertFalse(context.user_data["waiting_code"])

    def test_15_regular_link_message_is_escaped_before_admin_forwarding(self):
        bot = FakeBot()
        message = FakeMessage("[click](https://example.test/a_b) and *bold*")
        update = SimpleNamespace(effective_user=FakeUser(1501), message=message)
        context = SimpleNamespace(user_data={}, bot=bot)
        asyncio.run(main.handle_text(update, context))
        self.assertEqual(len(bot.sent), 1)
        forwarded = bot.sent[0][1]["text"]
        self.assertIn(r"\[click]", forwarded)
        self.assertIn(r"\*bold\*", forwarded)

    def test_16_payment_rejection_reason_is_saved_and_decision_is_one_time(self):
        database.db_upsert_user(FakeUser(1601, "Reject_Test"))
        payment_id, duplicate = database.db_insert_payment_if_new(
            1601, "VIP", "usdt", "reject-reason-1601"
        )
        self.assertFalse(duplicate)
        self.assertTrue(database.db_decide_payment(
            payment_id,
            1601,
            approved=False,
            reject_reason="إثبات الدفع غير واضح",
        ))
        self.assertFalse(database.db_decide_payment(
            payment_id,
            1601,
            approved=False,
            reject_reason="محاولة ثانية",
        ))
        payment = database.get_db().execute(
            "SELECT status,reject_reason FROM payments WHERE id=?", (payment_id,)
        ).fetchone()
        self.assertEqual(payment["status"], "rejected")
        self.assertEqual(payment["reject_reason"], "إثبات الدفع غير واضح")
        self.assertEqual(database.db_get_stats()["rejected_total"], 1)

    def test_17_payment_filters_search_names_codes_and_statuses(self):
        database.db_upsert_user(FakeUser(1701, "Filter_Name", "filter_user"))
        database.db_upsert_user(FakeUser(1702, "Other_Name", "other_user"))
        first_id, _ = database.db_insert_payment_if_new(
            1701, "VIP", "usdt", "searchable-code-1701"
        )
        second_id, _ = database.db_insert_payment_if_new(
            1702, "VIP", "visa", "searchable-code-1702"
        )
        self.assertTrue(database.db_decide_payment(first_id, 1701, approved=True))
        self.assertEqual(database.db_count_payments("pending"), 1)
        self.assertEqual(database.db_count_payments("approved"), 1)
        self.assertEqual(database.db_count_payments("all"), 2)
        matches = database.db_get_payments(
            status="all", query="searchable-code-1702", limit=10
        )
        self.assertEqual([row["id"] for row in matches], [second_id])
        named_matches = database.db_get_payments(
            status="pending", query="other_user", limit=10
        )
        self.assertEqual([row["user_id"] for row in named_matches], [1702])

    def test_18_broadcast_blocked_count_is_persisted_with_progress(self):
        broadcast_id = database.db_create_broadcast(777, "report", [1801, 1802])
        database.db_broadcast_progress(
            broadcast_id,
            last_index=2,
            sent_count=1,
            fail_count=1,
            blocked_count=1,
        )
        row = database.get_db().execute(
            "SELECT last_index,sent_count,fail_count,blocked_count FROM broadcast_log WHERE id=?",
            (broadcast_id,),
        ).fetchone()
        self.assertEqual(tuple(row), (2, 1, 1, 1))

    def test_19_one_permanent_conversation_and_legacy_migration_is_idempotent(self):
        user = FakeUser(1901, "Memo_User")
        ticket_id, _ = database.db_create_support_ticket_with_message(
            1901, "memo_user", "Memo User", "رسالة قديمة محفوظة"
        )
        database.db_add_support_ticket_message(ticket_id, 777, "admin", "رد قديم")
        database.init_db()
        conversation = database.db_get_or_create_support_conversation(
            user.id, user.username, user.first_name
        )
        database.init_db()
        same = database.db_get_user_support_conversation(user.id)
        self.assertEqual(same["id"], conversation["id"])
        messages = database.db_get_support_conversation_messages(conversation["id"])
        self.assertEqual([row["message"] for row in messages], ["رسالة قديمة محفوظة", "رد قديم"])
        self.assertEqual(database.db_count_support_conversations(), 1)

    def test_20_user_support_input_is_saved_deleted_and_existing_message_updated(self):
        user = FakeUser(2001, "Ticket_User")
        database.db_upsert_user(user)
        conversation = database.db_get_or_create_support_conversation(
            user.id, user.username, user.first_name
        )
        context = SimpleNamespace(user_data={}, bot=FakeBot())
        update = SimpleNamespace(effective_user=user)
        query = FakeQuery("support")
        update.callback_query = query
        asyncio.run(main.handle_callback(update, context))
        self.assertIn("المحادثة مع الدعم", query.edits[0][0])
        send_query = FakeQuery(f"conversation:send:{conversation['id']}")
        update.callback_query = send_query
        asyncio.run(main.handle_callback(update, context))
        pending = database.db_get_pending_support_input("user", user.id)
        self.assertIsNotNone(pending)
        message = FakeMessage("أواجه مشكلة في الاشتراك")
        update.message = message
        update.effective_message = message
        asyncio.run(main.handle_text(update, context))
        saved = database.db_get_support_conversation_messages(conversation["id"])
        self.assertEqual(saved[-1]["message"], "أواجه مشكلة في الاشتراك")
        self.assertTrue(message.deleted)
        self.assertEqual(message.replies, [])
        self.assertTrue(context.bot.edited)
        self.assertEqual(context.bot.edited[0][1], send_query.message.message_id)
        self.assertEqual(database.db_get_pending_support_input("user", user.id), None)

    def test_21_admin_can_reply_in_persistent_conversation_and_user_view_is_refreshed(self):
        user = FakeUser(2101, "Admin_Ticket_User")
        database.db_upsert_user(user)
        conversation = database.db_get_or_create_support_conversation(
            user.id, user.username, user.first_name
        )
        database.db_add_support_conversation_message(conversation["id"], user.id, "user", "طلب دعم")
        database.db_set_support_conversation_view(
            conversation["id"], "user", user.id, user.id, 3001, False
        )
        context = SimpleNamespace(user_data={}, bot=FakeBot())
        update = SimpleNamespace(effective_user=FakeUser(777))
        panel_query = FakeQuery("adm_conversations:0")
        update.callback_query = panel_query
        asyncio.run(main.handle_callback(update, context))
        self.assertIn(str(user.id), panel_query.edits[0][0])
        view_query = FakeQuery(f"adm_conversation:view:{conversation['id']}:0")
        update.callback_query = view_query
        asyncio.run(main.handle_callback(update, context))
        reply_query = FakeQuery(f"adm_conversation:send:{conversation['id']}")
        update.callback_query = reply_query
        asyncio.run(main.handle_callback(update, context))
        self.assertIsNotNone(database.db_get_pending_support_input("admin", 777))
        message = FakeMessage("سأراجع طلبك الآن")
        update.message = message
        update.effective_message = message
        asyncio.run(main.handle_text(update, context))
        messages = database.db_get_support_conversation_messages(conversation["id"])
        self.assertEqual(messages[-1]["message"], "سأراجع طلبك الآن")
        self.assertEqual(messages[-1]["sender_role"], "admin")
        self.assertTrue(message.deleted)
        self.assertEqual(context.bot.sent, [])
        self.assertTrue(context.bot.edited)
        self.assertEqual(database.db_get_pending_support_input("admin", 777), None)

    def test_22_support_message_remains_saved_when_telegram_delete_fails(self):
        from telegram.error import Forbidden

        user = FakeUser(2201, "Delete_Failure_User")
        database.db_upsert_user(user)
        conversation = database.db_get_or_create_support_conversation(
            user.id, user.username, user.first_name
        )
        context = SimpleNamespace(user_data={}, bot=FakeBot())
        update = SimpleNamespace(effective_user=user)
        send_query = FakeQuery(f"conversation:send:{conversation['id']}")
        update.callback_query = send_query
        asyncio.run(main.handle_callback(update, context))

        message = FakeMessage("احفظ الرسالة قبل محاولة حذفها")

        async def deny_delete():
            raise Forbidden("message cannot be deleted")

        message.delete = deny_delete
        update.message = message
        update.effective_message = message
        asyncio.run(main.handle_text(update, context))

        saved = database.db_get_support_conversation_messages(conversation["id"])
        self.assertEqual(saved[-1]["message"], "احفظ الرسالة قبل محاولة حذفها")
        self.assertFalse(message.deleted)


if __name__ == "__main__":
    unittest.main(verbosity=2)
