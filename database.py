"""SQLite storage and schema migration helpers for the bot."""

import datetime
import json
import logging
import sqlite3
import threading
from pathlib import Path
from typing import Any

from config import DB_PATH

logger = logging.getLogger(__name__)
db_lock = threading.RLock()
_connection: sqlite3.Connection | None = None
MAX_TXID_LENGTH = 256


def get_db() -> sqlite3.Connection:
    """Return the process-wide SQLite connection (callers must hold db_lock)."""
    global _connection
    if _connection is None:
        Path(DB_PATH).parent.mkdir(parents=True, exist_ok=True)
        _connection = sqlite3.connect(
            DB_PATH, timeout=30, check_same_thread=False
        )
        _connection.row_factory = sqlite3.Row
        _connection.execute("PRAGMA busy_timeout = 30000")
        _connection.execute("PRAGMA journal_mode = WAL")
        _connection.execute("PRAGMA foreign_keys = ON")
    return _connection


def _ensure_column(conn: sqlite3.Connection, table: str, column: str, declaration: str) -> None:
    columns = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
    if column not in columns:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {declaration}")


def _migrate_legacy_support_tickets(conn: sqlite3.Connection) -> None:
    """Merge any ticket-era records into one permanent conversation per user."""
    legacy_rows = conn.execute(
        "SELECT * FROM support_tickets ORDER BY created_at,id"
    ).fetchall()
    for legacy in legacy_rows:
        created_at = str(legacy["created_at"] or datetime.datetime.now(datetime.timezone.utc).isoformat())
        updated_at = str(legacy["updated_at"] or created_at)
        conn.execute(
            """INSERT INTO support_conversations
               (user_id,username,first_name,created_at,updated_at)
               VALUES (?,?,?,?,?)
               ON CONFLICT(user_id) DO UPDATE SET
                 username=CASE WHEN excluded.username!='' THEN excluded.username ELSE support_conversations.username END,
                 first_name=CASE WHEN excluded.first_name!='' THEN excluded.first_name ELSE support_conversations.first_name END,
                 created_at=MIN(support_conversations.created_at,excluded.created_at),
                 updated_at=MAX(support_conversations.updated_at,excluded.updated_at)""",
            (
                int(legacy["user_id"]), str(legacy["username"] or ""),
                str(legacy["first_name"] or ""), created_at, updated_at,
            ),
        )
    conn.execute(
        """INSERT OR IGNORE INTO support_conversation_messages
           (conversation_id,sender_id,sender_role,message,created_at,legacy_message_id)
           SELECT c.id,m.sender_id,m.sender_role,m.message,m.created_at,m.id
           FROM support_ticket_messages AS m
           JOIN support_tickets AS t ON t.id=m.ticket_id
           JOIN support_conversations AS c ON c.user_id=t.user_id
           ORDER BY m.created_at,m.id"""
    )


def init_db() -> None:
    """Create a fresh schema or migrate the existing schema in place."""
    with db_lock:
        conn = get_db()
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                username TEXT,
                first_name TEXT,
                last_name TEXT,
                phone TEXT,
                points INTEGER DEFAULT 0,
                referred_by INTEGER,
                join_date TEXT,
                last_seen TEXT,
                is_banned INTEGER DEFAULT 0,
                sub_status TEXT DEFAULT 'none',
                sub_type TEXT DEFAULT '',
                is_blocked INTEGER DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS payments (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER,
                sub_type TEXT,
                pay_method TEXT,
                pay_code TEXT,
                phone TEXT,
                status TEXT DEFAULT 'pending',
                reject_reason TEXT NOT NULL DEFAULT '',
                created_at TEXT,
                updated_at TEXT
            );
            CREATE TABLE IF NOT EXISTS payment_gateway_settings (
                gateway TEXT PRIMARY KEY,
                payment_code TEXT NOT NULL DEFAULT '',
                duration_minutes INTEGER NOT NULL DEFAULT 10,
                price_syp INTEGER NOT NULL DEFAULT 0,
                price_usd REAL NOT NULL DEFAULT 0,
                visa_label TEXT NOT NULL DEFAULT '',
                visa_url TEXT NOT NULL DEFAULT '',
                visa_ready INTEGER NOT NULL DEFAULT 0,
                updated_at TEXT NOT NULL DEFAULT ''
            );
            CREATE TABLE IF NOT EXISTS temporary_payment_links (
                token_hash TEXT PRIMARY KEY,
                gateway TEXT NOT NULL,
                link_seq INTEGER NOT NULL DEFAULT 0,
                payload_json TEXT NOT NULL DEFAULT '{}',
                duration_minutes INTEGER NOT NULL,
                created_at TEXT NOT NULL,
                expires_at TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'active',
                claimed_user_id INTEGER,
                payment_message_ids_json TEXT NOT NULL DEFAULT '[]',
                payment_id INTEGER,
                delete_attempts INTEGER NOT NULL DEFAULT 0,
                expiry_notice_sent INTEGER NOT NULL DEFAULT 0
                );
            CREATE TABLE IF NOT EXISTS payment_link_counters (
                gateway TEXT PRIMARY KEY,
                last_seq INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS payment_link_history (
                gateway TEXT NOT NULL,
                link_seq INTEGER NOT NULL,
                created_at TEXT NOT NULL,
                expires_at TEXT NOT NULL,
                duration_minutes INTEGER NOT NULL,
                price_syp INTEGER NOT NULL DEFAULT 0,
                price_usd TEXT NOT NULL DEFAULT '0',
                status TEXT NOT NULL DEFAULT 'active',
                claimed_user_id INTEGER,
                payment_id INTEGER,
                last_updated_at TEXT NOT NULL,
                PRIMARY KEY (gateway, link_seq)
            );
            CREATE TABLE IF NOT EXISTS payment_link_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                gateway TEXT NOT NULL,
                link_seq INTEGER NOT NULL,
                event TEXT NOT NULL,
                status TEXT NOT NULL,
                user_id INTEGER,
                payment_id INTEGER,
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS variable_payment_details (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                text TEXT NOT NULL DEFAULT '',
                entities_json TEXT NOT NULL DEFAULT '[]',
                url TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL DEFAULT ''
            );
            CREATE TABLE IF NOT EXISTS offers (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                token_hash TEXT NOT NULL UNIQUE,
                title TEXT NOT NULL,
                capacity INTEGER NOT NULL CHECK (capacity > 0),
                duration_minutes INTEGER NOT NULL CHECK (duration_minutes > 0),
                payment_settings_json TEXT NOT NULL DEFAULT '{}',
                created_at TEXT NOT NULL,
                expires_at TEXT NOT NULL,
                expiration_mode TEXT NOT NULL DEFAULT 'global',
                status TEXT NOT NULL DEFAULT 'active',
                created_by INTEGER
            );
            CREATE TABLE IF NOT EXISTS offer_claims (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                offer_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                claimed_at TEXT NOT NULL,
                expires_at TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'open',
                expiration_notice_sent INTEGER NOT NULL DEFAULT 0,
                view_chat_id INTEGER,
                view_message_id INTEGER,
                UNIQUE (offer_id, user_id),
                FOREIGN KEY (offer_id) REFERENCES offers(id) ON DELETE CASCADE
            );
            CREATE TABLE IF NOT EXISTS offer_payment_settings (
                method TEXT PRIMARY KEY,
                price TEXT NOT NULL DEFAULT '',
                payment_code TEXT NOT NULL DEFAULT '',
                wallet_bep20 TEXT NOT NULL DEFAULT '',
                wallet_trc20 TEXT NOT NULL DEFAULT '',
                enabled INTEGER NOT NULL DEFAULT 0,
                public_visa_url TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL DEFAULT ''
            );
            CREATE TABLE IF NOT EXISTS offer_payments (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                offer_id INTEGER NOT NULL,
                claim_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                gateway TEXT NOT NULL,
                amount TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL,
                txid TEXT NOT NULL DEFAULT '',
                visa_url TEXT NOT NULL DEFAULT '',
                proof_file_id TEXT NOT NULL DEFAULT '',
                proof_type TEXT NOT NULL DEFAULT '',
                proof_file_name TEXT NOT NULL DEFAULT '',
                proof_caption TEXT NOT NULL DEFAULT '',
                expires_at TEXT NOT NULL,
                reject_reason TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                FOREIGN KEY (offer_id) REFERENCES offers(id) ON DELETE CASCADE,
                FOREIGN KEY (claim_id) REFERENCES offer_claims(id) ON DELETE CASCADE
            );
            CREATE UNIQUE INDEX IF NOT EXISTS idx_offer_payment_txid_unique
                ON offer_payments(txid COLLATE NOCASE) WHERE txid <> '';
            CREATE INDEX IF NOT EXISTS idx_offer_payments_status
                ON offer_payments(status, created_at);
            CREATE TABLE IF NOT EXISTS messages_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER,
                username TEXT,
                first_name TEXT,
                message TEXT,
                msg_type TEXT DEFAULT 'text',
                created_at TEXT
            );
            CREATE TABLE IF NOT EXISTS broadcast_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                admin_id INTEGER,
                message TEXT,
                target TEXT,
                sent_count INTEGER DEFAULT 0,
                fail_count INTEGER DEFAULT 0,
                created_at TEXT,
                targets_json TEXT DEFAULT '[]',
                last_index INTEGER DEFAULT 0,
                status TEXT DEFAULT 'pending',
                blocked_count INTEGER NOT NULL DEFAULT 0,
                delete_after_minutes INTEGER DEFAULT 0,
                source_chat_id INTEGER,
                source_message_id INTEGER
            );
            CREATE TABLE IF NOT EXISTS temp_broadcast_deletions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                chat_id INTEGER NOT NULL,
                message_id INTEGER NOT NULL,
                delete_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS linked_channels (
                chat_id INTEGER PRIMARY KEY,
                title TEXT NOT NULL DEFAULT '',
                username TEXT NOT NULL DEFAULT '',
                enabled INTEGER NOT NULL DEFAULT 0,
                can_restrict INTEGER NOT NULL DEFAULT 0,
                updated_at TEXT NOT NULL DEFAULT ''
            );
            
            CREATE TABLE IF NOT EXISTS channel_ban_log (
                user_id INTEGER NOT NULL,
                chat_id INTEGER NOT NULL,
                status TEXT NOT NULL,
                detail TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL,
                PRIMARY KEY (user_id, chat_id)
            );
            
            CREATE TABLE IF NOT EXISTS global_bans (
                user_id INTEGER PRIMARY KEY,
                admin_id INTEGER NOT NULL,
                created_at TEXT NOT NULL
            ); 
            CREATE TABLE IF NOT EXISTS bot_bans (
                user_id INTEGER PRIMARY KEY,
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS channel_ban_reports (
                report_id TEXT PRIMARY KEY,
                admin_id INTEGER NOT NULL,
                pages_json TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            -- Publisher channels are intentionally separate from linked_channels,
            -- which the existing bot uses for channel-ban operations.
            CREATE TABLE IF NOT EXISTS publisher_channels (
                chat_id INTEGER PRIMARY KEY,
                title TEXT NOT NULL DEFAULT '',
                username TEXT NOT NULL DEFAULT '',
                enabled INTEGER NOT NULL DEFAULT 1,
                can_post INTEGER NOT NULL DEFAULT 0,
                can_edit INTEGER NOT NULL DEFAULT 0,
                updated_at TEXT NOT NULL DEFAULT ''
            );
            CREATE TABLE IF NOT EXISTS managed_posts (
                chat_id INTEGER NOT NULL,
                message_id INTEGER NOT NULL,
                kind TEXT NOT NULL DEFAULT 'unknown',
                text TEXT NOT NULL DEFAULT '',
                caption TEXT NOT NULL DEFAULT '',
                parse_mode TEXT NOT NULL DEFAULT 'HTML',
                media_file_id TEXT NOT NULL DEFAULT '',
                buttons_json TEXT NOT NULL DEFAULT '[]',
                reactions_enabled INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL DEFAULT '',
                PRIMARY KEY (chat_id, message_id)
            );
            CREATE TABLE IF NOT EXISTS post_reactions (
                chat_id INTEGER NOT NULL,
                message_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                reaction TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (chat_id, message_id, user_id),
                FOREIGN KEY (chat_id, message_id)
                    REFERENCES managed_posts(chat_id, message_id)
                    ON DELETE CASCADE
            );
            CREATE TABLE IF NOT EXISTS support_tickets (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                username TEXT NOT NULL DEFAULT '',
                first_name TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'waiting_admin',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                closed_at TEXT NOT NULL DEFAULT '',
                closed_by INTEGER,
                closed_by_role TEXT NOT NULL DEFAULT ''
            );
            CREATE TABLE IF NOT EXISTS support_ticket_messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ticket_id INTEGER NOT NULL,
                sender_id INTEGER NOT NULL,
                sender_role TEXT NOT NULL,
                message TEXT NOT NULL,
                created_at TEXT NOT NULL,
                FOREIGN KEY (ticket_id) REFERENCES support_tickets(id)
                    ON DELETE CASCADE
            );
            CREATE TABLE IF NOT EXISTS support_conversations (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL UNIQUE,
                username TEXT NOT NULL DEFAULT '',
                first_name TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS support_conversation_messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                conversation_id INTEGER NOT NULL,
                sender_id INTEGER NOT NULL,
                sender_role TEXT NOT NULL,
                message TEXT NOT NULL,
                created_at TEXT NOT NULL,
                legacy_message_id INTEGER UNIQUE,
                FOREIGN KEY (conversation_id) REFERENCES support_conversations(id)
                    ON DELETE CASCADE
            );
            CREATE TABLE IF NOT EXISTS support_conversation_views (
                conversation_id INTEGER NOT NULL,
                viewer_role TEXT NOT NULL,
                viewer_id INTEGER NOT NULL,
                chat_id INTEGER NOT NULL,
                message_id INTEGER NOT NULL,
                input_mode INTEGER NOT NULL DEFAULT 0,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (conversation_id, viewer_role, viewer_id),
                FOREIGN KEY (conversation_id) REFERENCES support_conversations(id)
                    ON DELETE CASCADE
            );
            CREATE TABLE IF NOT EXISTS support_conversation_notifications (
                conversation_id INTEGER NOT NULL,
                recipient_role TEXT NOT NULL,
                recipient_id INTEGER NOT NULL,
                sender_role TEXT NOT NULL,
                chat_id INTEGER NOT NULL,
                message_id INTEGER NOT NULL,
                message_count INTEGER NOT NULL DEFAULT 1,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (conversation_id, recipient_role, recipient_id),
                FOREIGN KEY (conversation_id) REFERENCES support_conversations(id)
                    ON DELETE CASCADE
            );
        """)
        # Migrate databases created by earlier bot versions or partially initialized.
        for column, declaration in (
            ("is_blocked", "INTEGER DEFAULT 0"),
        ):
            _ensure_column(conn, "users", column, declaration)
        for column, declaration in (
            ("phone", "TEXT"),
            ("updated_at", "TEXT"),
            ("reject_reason", "TEXT NOT NULL DEFAULT ''"),
        ):
            _ensure_column(conn, "payments", column, declaration)
        _ensure_column(conn, "managed_posts", "reaction_keys_json", "TEXT NOT NULL DEFAULT '[]'")
        _ensure_column(conn, "temporary_payment_links", "delete_attempts", "INTEGER NOT NULL DEFAULT 0")
        _ensure_column(conn, "temporary_payment_links", "expiry_notice_sent", "INTEGER NOT NULL DEFAULT 0")
        _ensure_column(conn, "temporary_payment_links", "link_seq", "INTEGER NOT NULL DEFAULT 0")
        old_unsequenced_links = conn.execute(
            "SELECT token_hash, gateway FROM temporary_payment_links WHERE link_seq=0 ORDER BY created_at, token_hash"
        ).fetchall()
        for old_link in old_unsequenced_links:
            current_max = conn.execute(
                "SELECT COALESCE(MAX(link_seq), 0) FROM temporary_payment_links WHERE gateway=?",
                (old_link["gateway"],),
            ).fetchone()[0]
            conn.execute(
                "UPDATE temporary_payment_links SET link_seq=? WHERE token_hash=?",
                (int(current_max) + 1, old_link["token_hash"]),
            )
        now_text = _payment_utc_now().isoformat()
        for legacy in conn.execute("SELECT * FROM temporary_payment_links ORDER BY created_at, link_seq"):
            try:
                old_payload = json.loads(legacy["payload_json"] or "{}")
                if not isinstance(old_payload, dict):
                    old_payload = {}
            except (TypeError, json.JSONDecodeError):
                old_payload = {}
            legacy_status = str(legacy["status"] or "active")
            if legacy_status not in {"active", "claimed", "submitted", "expired", "approved", "rejected"}:
                legacy_status = "active"
            conn.execute(
                """INSERT OR IGNORE INTO payment_link_history
                   (gateway, link_seq, created_at, expires_at, duration_minutes,
                    price_syp, price_usd, status, claimed_user_id, payment_id, last_updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    legacy["gateway"], int(legacy["link_seq"]), legacy["created_at"],
                    legacy["expires_at"], int(legacy["duration_minutes"]),
                    int(old_payload.get("price_syp") or 0),
                    str(old_payload.get("price_usd") or "0"), legacy_status,
                    legacy["claimed_user_id"], legacy["payment_id"],
                    legacy["expires_at"] if legacy_status == "expired" else now_text,
                ),
            )
            conn.execute(
                "INSERT OR IGNORE INTO payment_link_events "
                "(gateway, link_seq, event, status, user_id, payment_id, created_at) "
                "VALUES (?, ?, 'migrated', ?, ?, ?, ?)",
                (legacy["gateway"], int(legacy["link_seq"]), legacy_status,
                 legacy["claimed_user_id"], legacy["payment_id"], legacy["created_at"]),
            )
            conn.execute(
                """INSERT INTO payment_link_counters(gateway, last_seq) VALUES (?, ?)
                   ON CONFLICT(gateway) DO UPDATE SET last_seq=MAX(last_seq, excluded.last_seq)""",
                (legacy["gateway"], int(legacy["link_seq"])),
            )
        _ensure_column(conn, "payment_gateway_settings", "price_syp", "INTEGER NOT NULL DEFAULT 0")
        _ensure_column(conn, "payment_gateway_settings", "price_usd", "REAL NOT NULL DEFAULT 0")
        _ensure_column(conn, "messages_log", "msg_type", "TEXT DEFAULT 'text'")
        _ensure_column(conn, "offers", "expiration_mode", "TEXT NOT NULL DEFAULT 'global'")
        _ensure_column(conn, "offers", "description", "TEXT NOT NULL DEFAULT ''")
        _ensure_column(conn, "offer_claims", "expires_at", "TEXT NOT NULL DEFAULT ''")
        _ensure_column(conn, "offer_claims", "expiration_notice_sent", "INTEGER NOT NULL DEFAULT 0")
        offer_settings_columns = {
            row[1] for row in conn.execute("PRAGMA table_info(offer_payment_settings)")
        }
        _ensure_column(conn, "offer_payment_settings", "enabled", "INTEGER NOT NULL DEFAULT 0")
        _ensure_column(conn, "offer_payment_settings", "public_visa_url", "TEXT NOT NULL DEFAULT ''")
        if "enabled" not in offer_settings_columns:
            conn.execute(
                """UPDATE offer_payment_settings SET enabled=1
                   WHERE price<>'' AND (
                     (method IN ('sham_usd','sham_syp') AND payment_code<>'') OR
                     (method='usdt' AND (wallet_bep20<>'' OR wallet_trc20<>''))
                   )"""
            )
        for column, declaration in (
            ("proof_file_id", "TEXT NOT NULL DEFAULT ''"),
            ("proof_type", "TEXT NOT NULL DEFAULT ''"),
            ("proof_file_name", "TEXT NOT NULL DEFAULT ''"),
            ("proof_caption", "TEXT NOT NULL DEFAULT ''"),
        ):
            _ensure_column(conn, "offer_payments", column, declaration)
        conn.execute("CREATE INDEX IF NOT EXISTS idx_offer_claims_expiry ON offer_claims(status, expires_at)")
        _ensure_column(
            conn,
            "temp_broadcast_deletions",
            "attempts",
            "INTEGER NOT NULL DEFAULT 0",
        )
        for column, declaration in (
            ("targets_json", "TEXT DEFAULT '[]'"),
            ("last_index", "INTEGER DEFAULT 0"),
            ("status", "TEXT DEFAULT 'pending'"),
            ("blocked_count", "INTEGER NOT NULL DEFAULT 0"),
            ("delete_after_minutes", "INTEGER DEFAULT 0"),
            ("source_chat_id", "INTEGER"),
            ("source_message_id", "INTEGER"),
        ):
            _ensure_column(conn, "broadcast_log", column, declaration)
        conn.execute("CREATE INDEX IF NOT EXISTS idx_payments_status ON payments(status)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_payments_pay_code ON payments(pay_code)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_temp_payment_expiry ON temporary_payment_links(status, expires_at)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_payment_history_status ON payment_link_history(gateway, status, link_seq DESC)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_payment_history_user ON payment_link_history(gateway, claimed_user_id)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_payment_history_payment ON payment_link_history(payment_id)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_payment_link_events_key ON payment_link_events(gateway, link_seq, id)")
        conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_temp_payment_gateway_seq ON temporary_payment_links(gateway, link_seq)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_broadcast_status ON broadcast_log(status)")
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_support_tickets_user_updated "
            "ON support_tickets(user_id, updated_at DESC, id DESC)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_support_tickets_status_updated "
            "ON support_tickets(status, updated_at DESC, id DESC)"
        )
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_support_one_open_per_user "
            "ON support_tickets(user_id) WHERE status != 'closed'"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_support_messages_ticket "
            "ON support_ticket_messages(ticket_id, id)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_support_conversations_updated "
            "ON support_conversations(updated_at DESC, id DESC)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_support_messages_conversation "
            "ON support_conversation_messages(conversation_id, id)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_support_views_viewer "
            "ON support_conversation_views(viewer_role, viewer_id, input_mode)"
        )
        _migrate_legacy_support_tickets(conn)
        conn.commit()


def close_db() -> None:
    global _connection
    with db_lock:
        if _connection is not None:
            try:
                _connection.close()
            finally:
                _connection = None


def db_upsert_user(user: Any) -> bool:
    now = datetime.datetime.now(datetime.timezone.utc).isoformat()
    with db_lock:
        conn = get_db()
        existing = conn.execute("SELECT user_id FROM users WHERE user_id=?", (user.id,)).fetchone()
        is_new = existing is None
        if is_new:
            conn.execute(
                "INSERT INTO users (user_id,username,first_name,last_name,join_date,last_seen) VALUES (?,?,?,?,?,?)",
                (user.id, user.username or "", user.first_name or "", user.last_name or "", now, now),
            )
        else:
            conn.execute(
                "UPDATE users SET username=?,first_name=?,last_name=?,last_seen=? WHERE user_id=?",
                (user.username or "", user.first_name or "", user.last_name or "", now, user.id),
            )
        conn.commit()
        return is_new


def db_get_stats() -> dict[str, int]:
    with db_lock:
        conn = get_db()

        today = datetime.date.today()
        tomorrow = today + datetime.timedelta(days=1)

        # آخر 7 أيام تشمل اليوم، والفترة السابقة هي الأيام السبعة التي قبلها.
        week_start = today - datetime.timedelta(days=6)
        previous_week_start = today - datetime.timedelta(days=13)

        # آخر 30 يومًا تشمل اليوم.
        month_start_30d = today - datetime.timedelta(days=29)

        # بداية الشهر الحالي لحساب قرارات الدفع خلال هذا الشهر.
        calendar_month_start = today.replace(day=1)

        total = conn.execute(
            "SELECT COUNT(*) FROM users"
        ).fetchone()[0]

        vip_active = conn.execute(
            """
            SELECT COUNT(*)
            FROM users
            WHERE lower(COALESCE(sub_status, '')) = 'active'
              AND upper(COALESCE(sub_type, '')) = 'VIP'
            """
        ).fetchone()[0]

        pending_payments = conn.execute(
            "SELECT COUNT(*) FROM payments WHERE status='pending'"
        ).fetchone()[0]

        approved_this_month = conn.execute(
            """
            SELECT COUNT(*)
            FROM payments
            WHERE status='approved'
              AND updated_at >= ?
            """,
            (calendar_month_start.isoformat(),),
        ).fetchone()[0]

        rejected_this_month = conn.execute(
            """
            SELECT COUNT(*)
            FROM payments
            WHERE status='rejected'
              AND updated_at >= ?
            """,
            (calendar_month_start.isoformat(),),
        ).fetchone()[0]

        approved_total = conn.execute(
            "SELECT COUNT(*) FROM payments WHERE status='approved'"
        ).fetchone()[0]
        rejected_total = conn.execute(
            "SELECT COUNT(*) FROM payments WHERE status='rejected'"
        ).fetchone()[0]

        new_today = conn.execute(
            """
            SELECT COUNT(*)
            FROM users
            WHERE join_date >= ? AND join_date < ?
            """,
            (today.isoformat(), tomorrow.isoformat()),
        ).fetchone()[0]

        new_week = conn.execute(
            """
            SELECT COUNT(*)
            FROM users
            WHERE join_date >= ? AND join_date < ?
            """,
            (week_start.isoformat(), tomorrow.isoformat()),
        ).fetchone()[0]

        new_previous_week = conn.execute(
            """
            SELECT COUNT(*)
            FROM users
            WHERE join_date >= ? AND join_date < ?
            """,
            (previous_week_start.isoformat(), week_start.isoformat()),
        ).fetchone()[0]

        new_month = conn.execute(
            """
            SELECT COUNT(*)
            FROM users
            WHERE join_date >= ? AND join_date < ?
            """,
            (month_start_30d.isoformat(), tomorrow.isoformat()),
        ).fetchone()[0]

        bot_banned = conn.execute(
            """
            SELECT COUNT(*)
            FROM (
                SELECT user_id FROM bot_bans
                UNION
                SELECT user_id
                FROM users
                WHERE COALESCE(is_banned, 0) = 1
            )
            """
        ).fetchone()[0]

        linked_channels = conn.execute(
            "SELECT COUNT(*) FROM linked_channels"
        ).fetchone()[0]

        enabled_channels = conn.execute(
            "SELECT COUNT(*) FROM linked_channels WHERE enabled=1"
        ).fetchone()[0]

        eligible_channels = conn.execute(
            """
            SELECT COUNT(*)
            FROM linked_channels
            WHERE enabled=1 AND can_restrict=1
            """
        ).fetchone()[0]

        broadcast = conn.execute(
            """
            SELECT COALESCE(SUM(sent_count), 0),
                   COALESCE(SUM(fail_count), 0)
            FROM broadcast_log
            """
        ).fetchone()

        return {
            # الإبقاء على المفاتيح القديمة حتى لا تتعطل لوحة الأدمن الحالية.
            "total": int(total),
            "active": int(vip_active),
            "pending": int(pending_payments),
            "new_today": int(new_today),
            "new_week": int(new_week),
            "new_month": int(new_month),

            # الإحصائيات الإضافية.
            "vip_active": int(vip_active),
            "new_previous_week": int(new_previous_week),
            "approved_this_month": int(approved_this_month),
            "rejected_this_month": int(rejected_this_month),
            "approved_total": int(approved_total),
            "rejected_total": int(rejected_total),
            "bot_banned": int(bot_banned),
            "linked_channels": int(linked_channels),
            "enabled_channels": int(enabled_channels),
            "eligible_channels": int(eligible_channels),
            "broadcast_sent": int(broadcast[0]),
            "broadcast_failed": int(broadcast[1]),
        }

def db_log_message(user_id: int, username: str, first_name: str, message: str, msg_type: str = "text") -> int:
    now = datetime.datetime.now(datetime.timezone.utc).isoformat()
    with db_lock:
        conn = get_db()
        cursor = conn.execute(
            "INSERT INTO messages_log (user_id,username,first_name,message,msg_type,created_at) VALUES (?,?,?,?,?,?)",
            (user_id, username or "", first_name or "", message, msg_type, now),
        )
        conn.commit()
        return int(cursor.lastrowid)


def db_count_logged_messages(query: str = "") -> int:
    query = str(query or "").strip()[:100]
    pattern = f"%{query}%"
    with db_lock:
        row = get_db().execute(
            """SELECT COUNT(*) FROM messages_log
               WHERE ?='' OR message LIKE ? COLLATE NOCASE
                  OR username LIKE ? COLLATE NOCASE
                  OR first_name LIKE ? COLLATE NOCASE
                  OR CAST(user_id AS TEXT) LIKE ?""",
            (query, pattern, pattern, pattern, pattern),
        ).fetchone()
        return int(row[0])


def db_list_logged_messages(limit: int = 7, offset: int = 0, query: str = "") -> list[sqlite3.Row]:
    query = str(query or "").strip()[:100]
    pattern = f"%{query}%"
    with db_lock:
        return get_db().execute(
            """SELECT * FROM messages_log
               WHERE ?='' OR message LIKE ? COLLATE NOCASE
                  OR username LIKE ? COLLATE NOCASE
                  OR first_name LIKE ? COLLATE NOCASE
                  OR CAST(user_id AS TEXT) LIKE ?
               ORDER BY id DESC LIMIT ? OFFSET ?""",
            (query, pattern, pattern, pattern, pattern, limit, offset),
        ).fetchall()


def db_get_logged_message(log_id: int) -> sqlite3.Row | None:
    with db_lock:
        return get_db().execute(
            "SELECT * FROM messages_log WHERE id=?", (log_id,)
        ).fetchone()


def is_user_banned(user_id: int) -> bool:
    with db_lock:
        result = get_db().execute(
            """
            SELECT 1 FROM bot_bans WHERE user_id=?
            UNION ALL
            SELECT 1 FROM users WHERE user_id=? AND is_banned=1
            LIMIT 1
            """,
            (user_id, user_id),
        ).fetchone()
        return result is not None
def db_is_vip_active(user_id: int) -> bool:
    with db_lock:
        row = get_db().execute(
            """
            SELECT 1
            FROM users
            WHERE user_id = ?
              AND lower(COALESCE(sub_status, '')) = 'active'
              AND upper(COALESCE(sub_type, '')) = 'VIP'
            LIMIT 1
            """,
            (user_id,),
        ).fetchone()
        return row is not None

def db_set_banned(user_id: int, banned: bool) -> None:
    now = datetime.datetime.now(datetime.timezone.utc).isoformat()

    with db_lock:
        conn = get_db()

        if banned:
            conn.execute(
                """
                INSERT INTO bot_bans (user_id, created_at)
                VALUES (?, ?)
                ON CONFLICT(user_id) DO NOTHING
                """,
                (user_id, now),
            )
            conn.execute(
                "UPDATE users SET is_banned=1 WHERE user_id=?",
                (user_id,),
            )
        else:
            conn.execute(
                "DELETE FROM bot_bans WHERE user_id=?",
                (user_id,),
            )
            conn.execute(
                "UPDATE users SET is_banned=0 WHERE user_id=?",
                (user_id,),
            )

        conn.commit()

def db_get_bot_bans(limit: int = 20, offset: int = 0):
    with db_lock:
        rows = get_db().execute(
            """
            SELECT user_id,
                   COALESCE(username, '') AS username,
                   COALESCE(first_name, '') AS first_name,
                   COALESCE(last_name, '') AS last_name
            FROM users
            WHERE COALESCE(is_banned, 0)=1

            UNION

            SELECT b.user_id,
                   COALESCE(u.username, '') AS username,
                   COALESCE(u.first_name, '') AS first_name,
                   COALESCE(u.last_name, '') AS last_name
            FROM bot_bans AS b
            LEFT JOIN users AS u ON u.user_id=b.user_id

            ORDER BY user_id
            LIMIT ? OFFSET ?
            """,
            (limit, offset),
        ).fetchall()

        return [dict(row) for row in rows]


def db_count_bot_bans() -> int:
    with db_lock:
        row = get_db().execute(
            """
            SELECT COUNT(*)
            FROM (
                SELECT user_id
                FROM users
                WHERE COALESCE(is_banned, 0)=1

                UNION

                SELECT user_id
                FROM bot_bans
            )
            """
        ).fetchone()

        return int(row[0])

def db_upsert_linked_channel(chat_id: int, title: str, username: str,
                             can_restrict: bool) -> None:
    import datetime
    now = datetime.datetime.now(datetime.timezone.utc).isoformat()
    with db_lock:
        conn = get_db()
        conn.execute(
            """
            INSERT INTO linked_channels
                (chat_id, title, username, enabled, can_restrict, updated_at)
            VALUES (?, ?, ?, 0, ?, ?)
            ON CONFLICT(chat_id) DO UPDATE SET
                title=excluded.title,
                username=excluded.username,
                can_restrict=excluded.can_restrict,
                updated_at=excluded.updated_at
            """,
            (chat_id, title or "", username or "", int(can_restrict), now),
        )
        conn.commit()


def db_get_linked_channels():
    with db_lock:
        rows = get_db().execute(
            "SELECT * FROM linked_channels ORDER BY title COLLATE NOCASE"
        ).fetchall()
        return [dict(row) for row in rows]


def db_toggle_linked_channel(chat_id: int) -> bool:
    with db_lock:
        conn = get_db()
        row = conn.execute(
            "SELECT enabled, can_restrict FROM linked_channels WHERE chat_id=?",
            (chat_id,),
        ).fetchone()
        if not row or not row["can_restrict"]:
            return False
        new_value = 0 if row["enabled"] else 1
        conn.execute(
            "UPDATE linked_channels SET enabled=? WHERE chat_id=?",
            (new_value, chat_id),
        )
        conn.commit()
        return True


def db_get_user_for_ban(user_id: int):
    with db_lock:
        row = get_db().execute(
            "SELECT user_id, username, first_name, last_name FROM users WHERE user_id=?",
            (user_id,),
        ).fetchone()
        return dict(row) if row else None
def db_find_user_id_by_username(username: str) -> int | None:
    username = username.strip().lstrip("@").strip()

    if not username:
        return None

    with db_lock:
        rows = get_db().execute(
            """
            SELECT user_id
            FROM users
            WHERE lower(trim(COALESCE(username, ''))) = lower(?)
            LIMIT 2
            """,
            (username,),
        ).fetchall()

    # إذا كان الاسم غير موجود أو ظهر على أكثر من سجل، لا نخمن هوية المستخدم.
    if len(rows) != 1:
        return None

    return int(rows[0]["user_id"])

def db_add_global_ban(user_id: int, admin_id: int) -> None:
    import datetime
    now = datetime.datetime.now(datetime.timezone.utc).isoformat()
    with db_lock:
        conn = get_db()
        conn.execute(
            """
            INSERT INTO global_bans (user_id, admin_id, created_at)
            VALUES (?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                admin_id=excluded.admin_id,
                created_at=excluded.created_at
            """,
            (user_id, admin_id, now),
        )
        conn.commit()

def db_save_channel_ban_result(user_id: int, chat_id: int,
                               status: str, detail: str = "") -> None:
    import datetime
    now = datetime.datetime.now(datetime.timezone.utc).isoformat()
    with db_lock:
        conn = get_db()
        conn.execute(
            """
            INSERT INTO channel_ban_log (user_id, chat_id, status, detail, updated_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(user_id, chat_id) DO UPDATE SET
                status=excluded.status,
                detail=excluded.detail,
                updated_at=excluded.updated_at
            """,
            (user_id, chat_id, status, detail[:500], now),
        )
        conn.commit()

def db_remove_global_ban(user_id: int) -> None:
    with db_lock:
        conn = get_db()
        conn.execute("DELETE FROM global_bans WHERE user_id=?", (user_id,))
        conn.commit()
def db_insert_payment_if_new(user_id: int, sub_type: str, pay_method: str, pay_code: str) -> tuple[int | None, bool]:
    """Atomically insert a payment unless its transaction code was already submitted."""
    code = pay_code.strip()
    if not code or len(code) > MAX_TXID_LENGTH:
        raise ValueError("Invalid transaction code length")
    now = datetime.datetime.now(datetime.timezone.utc).isoformat()
    with db_lock:
        conn = get_db()
        try:
            conn.execute("BEGIN IMMEDIATE")
            existing = conn.execute(
                "SELECT id FROM payments WHERE pay_code=? COLLATE NOCASE LIMIT 1", (code,)
            ).fetchone()
            if existing:
                conn.commit()
                return None, True
            cursor = conn.execute(
                "INSERT INTO payments (user_id,sub_type,pay_method,pay_code,status,created_at,updated_at) VALUES (?,?,?,?,?,?,?)",
                (user_id, sub_type, pay_method, code, "pending", now, now),
            )
            payment_id = cursor.lastrowid
            conn.commit()
            return int(payment_id), False
        except Exception:
            conn.rollback()
            raise


def db_payment_code_exists(pay_code: str) -> bool:
    code = pay_code.strip()
    if not code or len(code) > MAX_TXID_LENGTH:
        return False
    with db_lock:
        return get_db().execute(
            "SELECT 1 FROM payments WHERE pay_code=? COLLATE NOCASE LIMIT 1", (code,)
        ).fetchone() is not None


def db_decide_payment(
    payment_id: int,
    user_id: int,
    approved: bool,
    reject_reason: str = "",
) -> bool:
    """Apply an admin decision once, and only to a pending payment for that user."""
    now = datetime.datetime.now(datetime.timezone.utc).isoformat()
    status = "approved" if approved else "rejected"
    with db_lock:
        conn = get_db()
        try:
            conn.execute("BEGIN IMMEDIATE")
            cursor = conn.execute(
                "UPDATE payments SET status=?,updated_at=?,reject_reason=? "
                "WHERE id=? AND user_id=? AND status='pending'",
                (status, now, (reject_reason or "")[:1000] if not approved else "", payment_id, user_id),
            )
            changed = cursor.rowcount == 1
            if changed and approved:
                conn.execute(
                    "UPDATE users SET sub_status='active',sub_type='VIP' WHERE user_id=?", (user_id,)
                )
            if changed:
                link = conn.execute(
                    "SELECT gateway, link_seq FROM payment_link_history WHERE payment_id=?",
                    (int(payment_id),),
                ).fetchone()
                if link:
                    conn.execute(
                        "UPDATE payment_link_history SET status=?,last_updated_at=? "
                        "WHERE gateway=? AND link_seq=?",
                        (status, now, link["gateway"], int(link["link_seq"])),
                    )
                    conn.execute(
                        "INSERT INTO payment_link_events "
                        "(gateway,link_seq,event,status,user_id,payment_id,created_at) "
                        "VALUES (?,?,?,?,?,?,?)",
                        (link["gateway"], int(link["link_seq"]), status, status,
                         int(user_id), int(payment_id), now),
                    )
            conn.commit()
            return changed
        except Exception:
            conn.rollback()
            raise


PAYMENT_GATEWAYS = {"sham", "syriatel", "visa"}


def _payment_utc_now() -> datetime.datetime:
    return datetime.datetime.now(datetime.timezone.utc)


def db_get_payment_gateway_settings(gateway: str) -> dict[str, Any]:
    if gateway not in PAYMENT_GATEWAYS:
        raise ValueError("Unknown payment gateway")
    now = _payment_utc_now().isoformat()
    with db_lock:
        conn = get_db()
        conn.execute(
            "INSERT OR IGNORE INTO payment_gateway_settings (gateway, updated_at) VALUES (?, ?)",
            (gateway, now),
        )
        conn.commit()
        row = conn.execute(
            "SELECT * FROM payment_gateway_settings WHERE gateway=?", (gateway,)
        ).fetchone()
        return dict(row)


def db_set_payment_gateway_code(gateway: str, payment_code: str) -> None:
    if gateway not in {"sham", "syriatel"}:
        raise ValueError("Cash payment code is only supported for cash gateways")
    code = payment_code.strip()
    if not code or len(code) > 500:
        raise ValueError("Payment code must contain 1 to 500 characters")
    now = _payment_utc_now().isoformat()
    with db_lock:
        conn = get_db()
        conn.execute(
            """INSERT INTO payment_gateway_settings
               (gateway, payment_code, duration_minutes, updated_at)
               VALUES (?, ?, 10, ?)
               ON CONFLICT(gateway) DO UPDATE SET
                   payment_code=excluded.payment_code, updated_at=excluded.updated_at""",
            (gateway, code, now),
        )
        conn.commit()


def db_set_payment_gateway_duration(gateway: str, duration_minutes: int) -> None:
    if gateway not in PAYMENT_GATEWAYS:
        raise ValueError("Unknown payment gateway")
    if not 1 <= int(duration_minutes) <= 1440:
        raise ValueError("Duration must be between 1 and 1440 minutes")
    now = _payment_utc_now().isoformat()
    with db_lock:
        conn = get_db()
        conn.execute(
            """INSERT INTO payment_gateway_settings
               (gateway, duration_minutes, updated_at)
               VALUES (?, ?, ?)
               ON CONFLICT(gateway) DO UPDATE SET
                   duration_minutes=excluded.duration_minutes,
                   updated_at=excluded.updated_at""",
            (gateway, int(duration_minutes), now),
        )
        conn.commit()


def db_set_visa_payment_info(label: str, url: str) -> None:
    safe_label = label.strip()
    safe_url = url.strip()
    if not safe_label or len(safe_label) > 64 or not safe_url.startswith("https://"):
        raise ValueError("Visa information requires a label and an HTTPS URL")
    now = _payment_utc_now().isoformat()
    with db_lock:
        conn = get_db()
        conn.execute(
            """INSERT INTO payment_gateway_settings
               (gateway, duration_minutes, visa_label, visa_url, visa_ready, updated_at)
               VALUES ('visa', 10, ?, ?, 1, ?)
               ON CONFLICT(gateway) DO UPDATE SET
                   visa_label=excluded.visa_label,
                   visa_url=excluded.visa_url,
                   visa_ready=1,
                   updated_at=excluded.updated_at""",
            (safe_label, safe_url, now),
        )
        conn.commit()


def db_create_temporary_payment_link(
    token_hash: str,
    gateway: str,
    payload: dict[str, str],
    duration_minutes: int,
    consume_visa_info: bool = False,
) -> str | None:
    if gateway not in PAYMENT_GATEWAYS:
        raise ValueError("Unknown payment gateway")
    now = _payment_utc_now()
    expires = now + datetime.timedelta(minutes=int(duration_minutes))
    with db_lock:
        conn = get_db()
        try:
            conn.execute("BEGIN IMMEDIATE")
            if consume_visa_info:
                row = conn.execute(
                    "SELECT visa_ready FROM payment_gateway_settings WHERE gateway='visa'"
                ).fetchone()
                if not row or not row["visa_ready"]:
                    conn.rollback()
                    return None
            counter_row = conn.execute(
                "SELECT last_seq FROM payment_link_counters WHERE gateway=?",
                (gateway,),
            ).fetchone()
            link_seq = int(counter_row["last_seq"] if counter_row else 0) + 1
            conn.execute(
                """INSERT INTO payment_link_counters(gateway,last_seq) VALUES (?,?)
                   ON CONFLICT(gateway) DO UPDATE SET last_seq=excluded.last_seq""",
                (gateway, link_seq),
            )
            conn.execute(
                """INSERT INTO temporary_payment_links
                   (token_hash, gateway, link_seq, payload_json, duration_minutes, created_at, expires_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (
                    token_hash,
                    gateway,
                    link_seq,
                    json.dumps(payload, ensure_ascii=False),
                    int(duration_minutes),
                    now.isoformat(),
                    expires.isoformat(),
                ),
            )
            conn.execute(
                """INSERT INTO payment_link_history
                   (gateway,link_seq,created_at,expires_at,duration_minutes,price_syp,
                    price_usd,status,last_updated_at)
                   VALUES (?,?,?,?,?,?,?,'active',?)""",
                (gateway, link_seq, now.isoformat(), expires.isoformat(), int(duration_minutes),
                 int(payload.get("price_syp") or 0), str(payload.get("price_usd") or "0"),
                 now.isoformat()),
            )
            conn.execute(
                "INSERT INTO payment_link_events "
                "(gateway,link_seq,event,status,created_at) VALUES (?,?,'created','active',?)",
                (gateway, link_seq, now.isoformat()),
            )
            if consume_visa_info:
                conn.execute(
                    """UPDATE payment_gateway_settings
                       SET visa_ready=0, visa_label='', visa_url='', updated_at=?
                       WHERE gateway='visa'""",
                    (now.isoformat(),),
                )
            conn.commit()
            return expires.isoformat()
        except Exception:
            conn.rollback()
            raise


def db_claim_temporary_payment_link(
    token_hash: str, user_id: int
) -> tuple[dict[str, Any] | None, str]:
    now = _payment_utc_now()
    with db_lock:
        conn = get_db()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT * FROM temporary_payment_links WHERE token_hash=?",
                (token_hash,),
            ).fetchone()
            if row is None:
                conn.commit()
                return None, "missing"
            result = dict(row)
            expires = datetime.datetime.fromisoformat(result["expires_at"])
            if result["status"] == "expired" or expires <= now:
                conn.execute(
                    "UPDATE temporary_payment_links SET status='expired', payload_json='{}' WHERE token_hash=?",
                    (token_hash,),
                )
                hist = conn.execute(
                    "SELECT status FROM payment_link_history WHERE gateway=? AND link_seq=?",
                    (result["gateway"], int(result["link_seq"])),
                ).fetchone()
                if hist and hist["status"] in {"active", "claimed"}:
                    conn.execute(
                        "UPDATE payment_link_history SET status='expired',last_updated_at=? WHERE gateway=? AND link_seq=?",
                        (now.isoformat(), result["gateway"], int(result["link_seq"])),
                    )
                    conn.execute(
                        "INSERT INTO payment_link_events "
                        "(gateway,link_seq,event,status,user_id,payment_id,created_at) "
                        "VALUES (?,?, 'expired','expired',?,?,?)",
                        (result["gateway"], int(result["link_seq"]),
                         result["claimed_user_id"], result["payment_id"], now.isoformat()),
                    )
                conn.commit()
                result["status"] = "expired"
                result["payload_json"] = "{}"
                return result, "expired"
            if result["status"] == "submitted":
                conn.commit()
                return result, "submitted"
            if result["claimed_user_id"] not in (None, int(user_id)):
                conn.commit()
                return result, "claimed_other"
            previous_status = str(result["status"])
            conn.execute(
                """UPDATE temporary_payment_links
                   SET claimed_user_id=?, status='claimed'
                   WHERE token_hash=?""",
                (int(user_id), token_hash),
            )
            if previous_status == "active":
                conn.execute(
                    """UPDATE payment_link_history SET status='claimed',claimed_user_id=?,last_updated_at=?
                       WHERE gateway=? AND link_seq=?""",
                    (int(user_id), now.isoformat(), result["gateway"], int(result["link_seq"])),
                )
                conn.execute(
                    "INSERT INTO payment_link_events "
                    "(gateway,link_seq,event,status,user_id,created_at) VALUES (?,?,'opened','claimed',?,?)",
                    (result["gateway"], int(result["link_seq"]), int(user_id), now.isoformat()),
                )
            conn.commit()
            result["claimed_user_id"] = int(user_id)
            result["status"] = "claimed"
            return result, "ok"
        except Exception:
            conn.rollback()
            raise


def db_get_temporary_payment_link(token_hash: str) -> dict[str, Any] | None:
    with db_lock:
        row = get_db().execute(
            "SELECT * FROM temporary_payment_links WHERE token_hash=?",
            (token_hash,),
        ).fetchone()
        return dict(row) if row else None


def db_get_active_temporary_payment_for_user(user_id: int) -> dict[str, Any] | None:
    with db_lock:
        row = get_db().execute(
            """SELECT * FROM temporary_payment_links
               WHERE claimed_user_id=? AND status='claimed' AND payment_id IS NULL
               ORDER BY created_at DESC LIMIT 1""",
            (int(user_id),),
        ).fetchone()
        return dict(row) if row else None


def db_add_temporary_payment_message(token_hash: str, message_id: int) -> None:
    with db_lock:
        conn = get_db()
        row = conn.execute(
            "SELECT payment_message_ids_json FROM temporary_payment_links WHERE token_hash=?",
            (token_hash,),
        ).fetchone()
        if not row:
            return
        try:
            ids = json.loads(row["payment_message_ids_json"] or "[]")
        except (TypeError, json.JSONDecodeError):
            ids = []
        ids.append(int(message_id))
        conn.execute(
            "UPDATE temporary_payment_links SET payment_message_ids_json=? WHERE token_hash=?",
            (json.dumps(ids), token_hash),
        )
        conn.commit()


def db_mark_temporary_payment_submitted(
    token_hash: str, user_id: int, payment_id: int
) -> bool:
    with db_lock:
        conn = get_db()
        cursor = conn.execute(
            """UPDATE temporary_payment_links
               SET status='submitted', payment_id=?
               WHERE token_hash=? AND claimed_user_id=? AND status='claimed'""",
            (int(payment_id), token_hash, int(user_id)),
        )
        conn.commit()
        return cursor.rowcount == 1


def db_insert_temporary_payment_if_new(
    token_hash: str,
    user_id: int,
    sub_type: str,
    pay_method: str,
    pay_code: str,
) -> tuple[int | None, bool, bool]:
    """Insert a payment and consume its temporary link atomically.

    Returns (payment_id, duplicate_code, expired_or_unusable_link).
    """
    code = pay_code.strip()
    if not code or len(code) > MAX_TXID_LENGTH:
        raise ValueError("Invalid transaction code length")
    now = _payment_utc_now()
    now_text = now.isoformat()
    with db_lock:
        conn = get_db()
        try:
            conn.execute("BEGIN IMMEDIATE")
            link = conn.execute(
                """SELECT status, claimed_user_id, expires_at
                   FROM temporary_payment_links WHERE token_hash=?""",
                (token_hash,),
            ).fetchone()
            if (
                not link
                or link["status"] != "claimed"
                or int(link["claimed_user_id"] or 0) != int(user_id)
                or datetime.datetime.fromisoformat(link["expires_at"]) <= now
            ):
                conn.execute(
                    "UPDATE temporary_payment_links SET payload_json='{}' WHERE token_hash=? AND expires_at<=?",
                    (token_hash, now_text),
                )
                conn.commit()
                return None, False, True
            existing = conn.execute(
                "SELECT id FROM payments WHERE pay_code=? COLLATE NOCASE LIMIT 1",
                (code,),
            ).fetchone()
            if existing:
                conn.commit()
                return None, True, False
            cursor = conn.execute(
                """INSERT INTO payments
                   (user_id,sub_type,pay_method,pay_code,status,created_at,updated_at)
                   VALUES (?,?,?,?,?,?,?)""",
                (int(user_id), sub_type, pay_method, code, "pending", now_text, now_text),
            )
            payment_id = int(cursor.lastrowid)
            link_row = conn.execute(
                "SELECT gateway,link_seq FROM temporary_payment_links WHERE token_hash=?",
                (token_hash,),
            ).fetchone()
            conn.execute(
                """UPDATE temporary_payment_links
                   SET status='submitted', payment_id=?
                   WHERE token_hash=? AND claimed_user_id=?""",
                (payment_id, token_hash, int(user_id)),
            )
            if link_row:
                conn.execute(
                    """UPDATE payment_link_history SET status='submitted',payment_id=?,claimed_user_id=?,last_updated_at=?
                       WHERE gateway=? AND link_seq=?""",
                    (payment_id, int(user_id), now_text, link_row["gateway"], int(link_row["link_seq"])),
                )
                conn.execute(
                    "INSERT INTO payment_link_events "
                    "(gateway,link_seq,event,status,user_id,payment_id,created_at) "
                    "VALUES (?,?, 'submitted','submitted',?,?,?)",
                    (link_row["gateway"], int(link_row["link_seq"]), int(user_id), payment_id, now_text),
                )
            conn.commit()
            return payment_id, False, False
        except Exception:
            conn.rollback()
            raise


def db_get_expired_temporary_payment_links() -> list[dict[str, Any]]:
    now = _payment_utc_now().isoformat()
    with db_lock:
        rows = get_db().execute(
            """SELECT * FROM temporary_payment_links
               WHERE expires_at<=? AND (
                   status IN ('active','claimed','submitted')
                   OR (
                       status='expired' AND (
                           (payment_message_ids_json!='[]' AND delete_attempts<20)
                           OR (
                               claimed_user_id IS NOT NULL
                               AND payment_id IS NULL
                               AND expiry_notice_sent=0
                           )
                       )
                   )
               )""",
            (now,),
        ).fetchall()
        return [dict(row) for row in rows]


def db_expire_temporary_payment_link(token_hash: str) -> bool:
    now = _payment_utc_now().isoformat()
    with db_lock:
        conn = get_db()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT gateway,link_seq,claimed_user_id,payment_id,status FROM temporary_payment_links WHERE token_hash=?",
                (token_hash,),
            ).fetchone()
            if not row:
                conn.commit()
                return False
            cursor = conn.execute(
                """UPDATE temporary_payment_links
                   SET status='expired', payload_json='{}'
                   WHERE token_hash=? AND status!='expired'""",
                (token_hash,),
            )
            hist = conn.execute(
                "SELECT status FROM payment_link_history WHERE gateway=? AND link_seq=?",
                (row["gateway"], int(row["link_seq"])),
            ).fetchone()
            if hist and hist["status"] in {"active", "claimed"}:
                conn.execute(
                    "UPDATE payment_link_history SET status='expired',last_updated_at=? WHERE gateway=? AND link_seq=?",
                    (now, row["gateway"], int(row["link_seq"])),
                )
                conn.execute(
                    "INSERT INTO payment_link_events "
                    "(gateway,link_seq,event,status,user_id,payment_id,created_at) "
                    "VALUES (?,?, 'expired','expired',?,?,?)",
                    (row["gateway"], int(row["link_seq"]), row["claimed_user_id"], row["payment_id"], now),
                )
            conn.commit()
            return cursor.rowcount == 1
        except Exception:
            conn.rollback()
            raise

def db_mark_temporary_payment_expiry_notice_sent(token_hash: str) -> bool:
    with db_lock:
        conn = get_db()
        cursor = conn.execute(
            """UPDATE temporary_payment_links
               SET expiry_notice_sent=1
               WHERE token_hash=? AND expiry_notice_sent=0""",
            (token_hash,),
        )
        conn.commit()
        return cursor.rowcount == 1

def db_clear_temporary_payment_messages(token_hash: str) -> None:
    with db_lock:
        conn = get_db()
        conn.execute(
            "UPDATE temporary_payment_links SET payment_message_ids_json='[]' WHERE token_hash=?",
            (token_hash,),
        )
        conn.commit()


def db_remove_temporary_payment_message(token_hash: str, message_id: int) -> None:
    with db_lock:
        conn = get_db()
        row = conn.execute(
            "SELECT payment_message_ids_json FROM temporary_payment_links WHERE token_hash=?",
            (token_hash,),
        ).fetchone()
        if not row:
            return
        try:
            ids = json.loads(row["payment_message_ids_json"] or "[]")
        except (TypeError, json.JSONDecodeError):
            ids = []
        ids = [int(item) for item in ids if int(item) != int(message_id)]
        conn.execute(
            "UPDATE temporary_payment_links SET payment_message_ids_json=? WHERE token_hash=?",
            (json.dumps(ids), token_hash),
        )
        conn.commit()


def db_increment_temporary_payment_delete_attempts(token_hash: str) -> int:
    with db_lock:
        conn = get_db()
        conn.execute(
            "UPDATE temporary_payment_links SET delete_attempts=delete_attempts+1 WHERE token_hash=?",
            (token_hash,),
        )
        conn.commit()
        row = conn.execute(
            "SELECT delete_attempts FROM temporary_payment_links WHERE token_hash=?",
            (token_hash,),
        ).fetchone()
        return int(row["delete_attempts"]) if row else 20


def db_refresh_expired_temporary_payment_links(gateway: str) -> int:
    """Reconcile expired links for one gateway and record their final transitions."""
    if gateway not in PAYMENT_GATEWAYS:
        raise ValueError("Unknown payment gateway")
    now = _payment_utc_now().isoformat()
    with db_lock:
        rows = get_db().execute(
            "SELECT token_hash FROM temporary_payment_links "
            "WHERE gateway=? AND expires_at<=? AND status!='expired'",
            (gateway, now),
        ).fetchall()
    changed = 0
    for row in rows:
        if db_expire_temporary_payment_link(str(row["token_hash"])):
            changed += 1
    return changed


def db_get_active_temporary_payment_links(gateway: str) -> list[dict[str, Any]]:
    if gateway not in PAYMENT_GATEWAYS:
        raise ValueError("Unknown payment gateway")
    now = _payment_utc_now().isoformat()
    with db_lock:
        rows = get_db().execute(
            """SELECT link_seq, gateway, status, claimed_user_id, payment_id,
                      created_at, expires_at, duration_minutes
               FROM temporary_payment_links
               WHERE gateway=? AND expires_at>? AND status IN ('active','claimed','submitted')
               ORDER BY link_seq""",
            (gateway, now),
        ).fetchall()
        return [dict(row) for row in rows]


PAYMENT_LINK_HISTORY_STATUSES = {"all", "active", "claimed", "submitted", "expired", "approved", "rejected"}


def db_count_payment_link_history(gateway: str, status: str = "all", search: str = "") -> int:
    if gateway not in PAYMENT_GATEWAYS or status not in PAYMENT_LINK_HISTORY_STATUSES:
        raise ValueError("Invalid payment-link history filter")
    clauses = ["gateway=?"]
    params: list[Any] = [gateway]
    if status != "all":
        clauses.append("status=?")
        params.append(status)
    term = str(search or "").strip()
    if term:
        if not term.isdigit():
            return 0
        number = int(term)
        clauses.append("(link_seq=? OR claimed_user_id=?)")
        params.extend([number, number])
    with db_lock:
        row = get_db().execute(
            "SELECT COUNT(*) FROM payment_link_history WHERE " + " AND ".join(clauses),
            params,
        ).fetchone()
        return int(row[0])


def db_get_payment_link_history(
    gateway: str,
    status: str = "all",
    search: str = "",
    limit: int = 3,
    offset: int = 0,
) -> list[dict[str, Any]]:
    if gateway not in PAYMENT_GATEWAYS or status not in PAYMENT_LINK_HISTORY_STATUSES:
        raise ValueError("Invalid payment-link history filter")
    clauses = ["gateway=?"]
    params: list[Any] = [gateway]
    if status != "all":
        clauses.append("status=?")
        params.append(status)
    term = str(search or "").strip()
    if term:
        if not term.isdigit():
            return []
        number = int(term)
        clauses.append("(link_seq=? OR claimed_user_id=?)")
        params.extend([number, number])
    params.extend([max(1, min(int(limit), 10)), max(0, int(offset))])
    with db_lock:
        rows = get_db().execute(
            "SELECT * FROM payment_link_history WHERE " + " AND ".join(clauses) +
            " ORDER BY link_seq DESC LIMIT ? OFFSET ?",
            params,
        ).fetchall()
        return [dict(row) for row in rows]


def db_get_payment_link_history_by_sequence(gateway: str, link_seq: int) -> dict[str, Any] | None:
    if gateway not in PAYMENT_GATEWAYS:
        raise ValueError("Invalid payment gateway")
    with db_lock:
        row = get_db().execute(
            "SELECT * FROM payment_link_history WHERE gateway=? AND link_seq=?",
            (gateway, int(link_seq)),
        ).fetchone()
        return dict(row) if row else None


def db_get_payment_link_events(gateway: str, link_seq: int) -> list[dict[str, Any]]:
    if gateway not in PAYMENT_GATEWAYS:
        raise ValueError("Unknown payment gateway")
    with db_lock:
        rows = get_db().execute(
            """SELECT event,status,user_id,payment_id,created_at
               FROM payment_link_events WHERE gateway=? AND link_seq=? ORDER BY id""",
            (gateway, int(link_seq)),
        ).fetchall()
        return [dict(row) for row in rows]


def db_get_temporary_payment_link_by_hash(token_hash: str) -> dict[str, Any] | None:
    with db_lock:
        row = get_db().execute(
            "SELECT * FROM temporary_payment_links WHERE token_hash=?", (token_hash,)
        ).fetchone()
        return dict(row) if row else None


def db_set_payment_gateway_prices(gateway: str, price_syp: int = 0, price_usd: float = 0) -> None:
    if gateway not in PAYMENT_GATEWAYS:
        raise ValueError("Unknown payment gateway")
    if price_syp < 0 or price_usd < 0:
        raise ValueError("Prices cannot be negative")
    now = _payment_utc_now().isoformat()
    with db_lock:
        conn = get_db()
        conn.execute(
            """INSERT INTO payment_gateway_settings
               (gateway, price_syp, price_usd, updated_at) VALUES (?, ?, ?, ?)
               ON CONFLICT(gateway) DO UPDATE SET
                   price_syp=excluded.price_syp, price_usd=excluded.price_usd,
                   updated_at=excluded.updated_at""",
            (gateway, int(price_syp), float(price_usd), now),
        )
        conn.commit()


def db_get_variable_payment_details() -> dict[str, Any]:
    with db_lock:
        conn = get_db()
        conn.execute("INSERT OR IGNORE INTO variable_payment_details (id) VALUES (1)")
        conn.commit()
        row = conn.execute("SELECT * FROM variable_payment_details WHERE id=1").fetchone()
        result = dict(row)
        try:
            result["entities"] = json.loads(result.pop("entities_json") or "[]")
        except (TypeError, json.JSONDecodeError):
            result["entities"] = []
        return result


def db_set_variable_payment_details(text: str, entities: list[dict[str, Any]]) -> None:
    now = _payment_utc_now().isoformat()
    with db_lock:
        conn = get_db()
        conn.execute(
            """INSERT INTO variable_payment_details (id, text, entities_json, updated_at)
               VALUES (1, ?, ?, ?)
               ON CONFLICT(id) DO UPDATE SET text=excluded.text,
                   entities_json=excluded.entities_json, updated_at=excluded.updated_at""",
            (text, json.dumps(entities, ensure_ascii=False), now),
        )
        conn.commit()


def db_set_variable_payment_url(url: str) -> None:
    now = _payment_utc_now().isoformat()
    with db_lock:
        conn = get_db()
        conn.execute(
            """INSERT INTO variable_payment_details (id, url, updated_at)
               VALUES (1, ?, ?)
               ON CONFLICT(id) DO UPDATE SET url=excluded.url, updated_at=excluded.updated_at""",
            (url, now),
        )
        conn.commit()


def db_create_broadcast(
    admin_id: int,
    message: str,
    targets: list[int],
    delete_after_minutes: int = 0,
    source_chat_id: int | None = None,
    source_message_id: int | None = None,
) -> int:
    now = datetime.datetime.now(datetime.timezone.utc).isoformat()
    with db_lock:
        conn = get_db()
        cursor = conn.execute(
            """
            INSERT INTO broadcast_log
                (admin_id, message, target, sent_count, fail_count,
                 created_at, targets_json, last_index, status,
                 delete_after_minutes, source_chat_id, source_message_id)
            VALUES (?, ?, 'all', 0, 0, ?, ?, 0, 'running', ?, ?, ?)
            """,
            (
                admin_id,
                message,
                now,
                json.dumps(targets),
                delete_after_minutes,
                source_chat_id,
                source_message_id,
            ),
        )
        conn.commit()
        return int(cursor.lastrowid)


def db_broadcast_progress(
    broadcast_id: int,
    last_index: int,
    sent_count: int,
    fail_count: int,
    blocked_count: int = 0,
) -> None:
    with db_lock:
        conn = get_db()
        conn.execute(
            "UPDATE broadcast_log SET last_index=?,sent_count=?,fail_count=?,blocked_count=? WHERE id=?",
            (last_index, sent_count, fail_count, blocked_count, broadcast_id),
        )
        conn.commit()


def db_finish_broadcast(broadcast_id: int) -> None:
    with db_lock:
        conn = get_db()
        conn.execute("UPDATE broadcast_log SET status='completed' WHERE id=?", (broadcast_id,))
        conn.commit()


def db_pending_broadcasts() -> list[sqlite3.Row]:
    with db_lock:
        return get_db().execute(
            "SELECT * FROM broadcast_log WHERE status IN ('running','pending') ORDER BY id"
        ).fetchall()
def db_schedule_temp_message_deletion(
    chat_id: int,
    message_id: int,
    delete_at: str,
) -> None:
    with db_lock:
        conn = get_db()
        conn.execute(
            """
            INSERT INTO temp_broadcast_deletions
                (chat_id, message_id, delete_at)
            VALUES (?, ?, ?)
            """,
            (chat_id, message_id, delete_at),
        )
        conn.commit()


def db_get_due_temp_message_deletions(
    now: str,
    limit: int = 200,
) -> list[sqlite3.Row]:
    with db_lock:
        return get_db().execute(
            """
            SELECT id, chat_id, message_id
            FROM temp_broadcast_deletions
            WHERE delete_at <= ?
            ORDER BY delete_at
            LIMIT ?
            """,
            (now, limit),
        ).fetchall()


def db_remove_temp_message_deletion(task_id: int) -> None:
    with db_lock:
        conn = get_db()
        conn.execute(
            "DELETE FROM temp_broadcast_deletions WHERE id=?",
            (task_id,),
        )
        conn.commit()
def db_increment_temp_message_deletion_attempt(task_id: int) -> int:
    with db_lock:
        conn = get_db()
        conn.execute(
            """
            UPDATE temp_broadcast_deletions
            SET attempts = attempts + 1
            WHERE id = ?
            """,
            (task_id,),
        )
        row = conn.execute(
            "SELECT attempts FROM temp_broadcast_deletions WHERE id = ?",
            (task_id,),
        ).fetchone()
        conn.commit()
        return int(row[0]) if row else 0
def db_mark_user_blocked(user_id: int) -> None:
    with db_lock:
        conn = get_db()
        conn.execute("UPDATE users SET is_blocked=1 WHERE user_id=?", (user_id,))
        conn.commit()


def db_broadcast_targets() -> list[int]:
    with db_lock:
        return [
            int(row[0]) for row in get_db().execute(
                """
                SELECT user_id
                FROM users
                WHERE COALESCE(is_blocked, 0)=0
                  AND COALESCE(is_banned, 0)=0
                  AND NOT EXISTS (
                      SELECT 1 FROM bot_bans
                      WHERE bot_bans.user_id = users.user_id
                  )
                ORDER BY user_id
                """
            ).fetchall()
        ]

def db_get_payments(
    status: str = "pending",
    query: str = "",
    limit: int = 5,
    offset: int = 0,
) -> list[sqlite3.Row]:
    allowed_statuses = {"pending", "approved", "rejected", "all"}
    if status not in allowed_statuses:
        raise ValueError("Unsupported payment status filter")
    search = query.strip()[:100]
    search_pattern = f"%{search}%"
    with db_lock:
        return get_db().execute(
            """
            SELECT p.*,
                   COALESCE(u.first_name, '') AS first_name,
                   COALESCE(u.last_name, '') AS last_name,
                   COALESCE(u.username, '') AS username,
                   COALESCE(p.reject_reason, '') AS reject_reason
            FROM payments AS p
            LEFT JOIN users AS u ON p.user_id = u.user_id
            WHERE (?='all' OR p.status=?)
              AND (
                  ?='' OR CAST(p.id AS TEXT) LIKE ?
                  OR CAST(p.user_id AS TEXT) LIKE ?
                  OR COALESCE(p.pay_code, '') LIKE ? COLLATE NOCASE
                  OR COALESCE(p.pay_method, '') LIKE ? COLLATE NOCASE
                  OR COALESCE(p.sub_type, '') LIKE ? COLLATE NOCASE
                  OR COALESCE(u.username, '') LIKE ? COLLATE NOCASE
                  OR COALESCE(u.first_name, '') LIKE ? COLLATE NOCASE
                  OR COALESCE(u.last_name, '') LIKE ? COLLATE NOCASE
              )
            ORDER BY p.id DESC
            LIMIT ? OFFSET ?
            """,
            (status, status, search, *(search_pattern for _ in range(8)), limit, offset),
        ).fetchall()


def db_count_payments(status: str = "pending", query: str = "") -> int:
    allowed_statuses = {"pending", "approved", "rejected", "all"}
    if status not in allowed_statuses:
        raise ValueError("Unsupported payment status filter")
    search = query.strip()[:100]
    search_pattern = f"%{search}%"
    with db_lock:
        row = get_db().execute(
            """
            SELECT COUNT(*)
            FROM payments AS p
            LEFT JOIN users AS u ON p.user_id = u.user_id
            WHERE (?='all' OR p.status=?)
              AND (
                  ?='' OR CAST(p.id AS TEXT) LIKE ?
                  OR CAST(p.user_id AS TEXT) LIKE ?
                  OR COALESCE(p.pay_code, '') LIKE ? COLLATE NOCASE
                  OR COALESCE(p.pay_method, '') LIKE ? COLLATE NOCASE
                  OR COALESCE(p.sub_type, '') LIKE ? COLLATE NOCASE
                  OR COALESCE(u.username, '') LIKE ? COLLATE NOCASE
                  OR COALESCE(u.first_name, '') LIKE ? COLLATE NOCASE
                  OR COALESCE(u.last_name, '') LIKE ? COLLATE NOCASE
              )
            """,
            (status, status, search, *(search_pattern for _ in range(8))),
        ).fetchone()
        return int(row[0])


def db_get_pending_payments(
    limit: int = 5,
    offset: int = 0,
) -> list[sqlite3.Row]:
    """Keep the original pending-only query API for existing callers."""
    return db_get_payments(status="pending", limit=limit, offset=offset)


def db_count_pending_payments() -> int:
    with db_lock:
        row = get_db().execute(
            "SELECT COUNT(*) FROM payments WHERE status = 'pending'"
        ).fetchone()
        return int(row[0])

def db_backup_to(destination: str | Path) -> None:
    """Create a consistent SQLite snapshot, including committed WAL contents."""
    with db_lock:
        source = get_db()
        target = sqlite3.connect(str(destination), timeout=30)
        try:
            source.backup(target)
        finally:
            target.close()


# Publisher feature storage. These tables do not share data with linked_channels.
def db_upsert_publisher_channel(
    chat_id: int, title: str, username: str, enabled: bool, can_post: bool, can_edit: bool,
) -> None:
    now = datetime.datetime.now(datetime.timezone.utc).isoformat()
    with db_lock:
        conn = get_db()
        conn.execute(
            """
            INSERT INTO publisher_channels
                (chat_id, title, username, enabled, can_post, can_edit, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(chat_id) DO UPDATE SET
                title=excluded.title, username=excluded.username,
                enabled=excluded.enabled, can_post=excluded.can_post,
                can_edit=excluded.can_edit, updated_at=excluded.updated_at
            """,
            (chat_id, title, username, int(enabled), int(can_post), int(can_edit), now),
        )
        conn.commit()


def db_get_publisher_channels() -> list[sqlite3.Row]:
    with db_lock:
        return get_db().execute(
            "SELECT * FROM publisher_channels ORDER BY title COLLATE NOCASE, chat_id"
        ).fetchall()


def db_toggle_publisher_channel(chat_id: int) -> bool:
    with db_lock:
        conn = get_db()
        row = conn.execute(
            "SELECT enabled FROM publisher_channels WHERE chat_id=?", (chat_id,)
        ).fetchone()
        if row is None:
            raise KeyError(chat_id)
        enabled = 0 if bool(row[0]) else 1
        conn.execute(
            "UPDATE publisher_channels SET enabled=?, updated_at=? WHERE chat_id=?",
            (enabled, datetime.datetime.now(datetime.timezone.utc).isoformat(), chat_id),
        )
        conn.commit()
        return bool(enabled)


def db_get_managed_post(chat_id: int, message_id: int) -> sqlite3.Row | None:
    with db_lock:
        return get_db().execute(
            "SELECT * FROM managed_posts WHERE chat_id=? AND message_id=?",
            (chat_id, message_id),
        ).fetchone()


def db_upsert_managed_post(
    chat_id: int, message_id: int, kind: str, text: str, caption: str,
    parse_mode: str, media_file_id: str, buttons_json: str, reactions_enabled: bool,
    reaction_keys_json: str = "[]",
) -> None:
    now = datetime.datetime.now(datetime.timezone.utc).isoformat()
    with db_lock:
        conn = get_db()
        conn.execute(
            """
            INSERT INTO managed_posts
                (chat_id, message_id, kind, text, caption, parse_mode, media_file_id,
                 buttons_json, reactions_enabled, reaction_keys_json, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(chat_id, message_id) DO UPDATE SET
                kind=excluded.kind, text=excluded.text, caption=excluded.caption,
                parse_mode=excluded.parse_mode, media_file_id=excluded.media_file_id,
                buttons_json=excluded.buttons_json,
                reactions_enabled=excluded.reactions_enabled,
                reaction_keys_json=excluded.reaction_keys_json, updated_at=excluded.updated_at
            """,
            (chat_id, message_id, kind, text, caption, parse_mode, media_file_id,
             buttons_json, int(reactions_enabled), reaction_keys_json, now, now),
        )
        conn.commit()


def db_set_post_reaction(
    chat_id: int, message_id: int, user_id: int, reaction: str,
) -> dict[str, int]:
    """Toggle/change one owner's reaction and return aggregate reaction counts."""
    now = datetime.datetime.now(datetime.timezone.utc).isoformat()
    with db_lock:
        conn = get_db()
        current = conn.execute(
            "SELECT reaction FROM post_reactions WHERE chat_id=? AND message_id=? AND user_id=?",
            (chat_id, message_id, user_id),
        ).fetchone()
        if current and current[0] == reaction:
            conn.execute(
                "DELETE FROM post_reactions WHERE chat_id=? AND message_id=? AND user_id=?",
                (chat_id, message_id, user_id),
            )
        else:
            conn.execute(
                """
                INSERT INTO post_reactions(chat_id, message_id, user_id, reaction, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(chat_id, message_id, user_id) DO UPDATE SET
                    reaction=excluded.reaction, updated_at=excluded.updated_at
                """,
                (chat_id, message_id, user_id, reaction, now),
            )
        rows = conn.execute(
            "SELECT reaction, COUNT(*) FROM post_reactions WHERE chat_id=? AND message_id=? GROUP BY reaction",
            (chat_id, message_id),
        ).fetchall()
        conn.commit()
        return {str(row[0]): int(row[1]) for row in rows}
def db_save_channel_ban_report(
    report_id: str,
    admin_id: int,
    pages: list[str],
) -> None:
    with db_lock:
        conn = get_db()
        conn.execute(
            """
            INSERT OR REPLACE INTO channel_ban_reports
                (report_id, admin_id, pages_json, created_at)
            VALUES (?, ?, ?, ?)
            """,
            (
                report_id,
                admin_id,
                json.dumps(pages, ensure_ascii=False),
                datetime.datetime.now(datetime.timezone.utc).isoformat(),
            ),
        )
        conn.commit()


def db_get_channel_ban_report(
    report_id: str,
    admin_id: int,
) -> list[str] | None:
    with db_lock:
        row = get_db().execute(
            """
            SELECT pages_json
            FROM channel_ban_reports
            WHERE report_id=? AND admin_id=?
            """,
            (report_id, admin_id),
        ).fetchone()

        if row is None:
            return None

        try:
            pages = json.loads(row["pages_json"])
        except (TypeError, json.JSONDecodeError):
            logger.exception(
                "Invalid saved channel-ban report report_id=%s",
                report_id,
            )
            return None

        return pages if isinstance(pages, list) else None


SUPPORT_TICKET_OPEN_STATUSES = {"waiting_admin", "waiting_user"}


def db_create_support_ticket_with_message(
    user_id: int,
    username: str,
    first_name: str,
    message: str,
) -> tuple[int, bool]:
    """Create one open ticket per user, or append to their existing open ticket."""
    now = datetime.datetime.now(datetime.timezone.utc).isoformat()
    with db_lock:
        conn = get_db()
        conn.execute("BEGIN IMMEDIATE")
        try:
            current = conn.execute(
                "SELECT id FROM support_tickets WHERE user_id=? AND status!='closed'",
                (user_id,),
            ).fetchone()
            if current:
                ticket_id = int(current["id"])
                created = False
                conn.execute(
                    "UPDATE support_tickets SET username=?,first_name=?,status='waiting_admin',updated_at=? "
                    "WHERE id=?",
                    (username or "", first_name or "", now, ticket_id),
                )
            else:
                cursor = conn.execute(
                    """INSERT INTO support_tickets
                       (user_id,username,first_name,status,created_at,updated_at)
                       VALUES (?,?,?,'waiting_admin',?,?)""",
                    (user_id, username or "", first_name or "", now, now),
                )
                ticket_id = int(cursor.lastrowid)
                created = True
            conn.execute(
                """INSERT INTO support_ticket_messages
                   (ticket_id,sender_id,sender_role,message,created_at)
                   VALUES (?,?,'user',?,?)""",
                (ticket_id, user_id, message, now),
            )
            conn.commit()
            return ticket_id, created
        except Exception:
            conn.rollback()
            raise


def db_get_open_support_ticket(user_id: int) -> sqlite3.Row | None:
    with db_lock:
        return get_db().execute(
            "SELECT * FROM support_tickets WHERE user_id=? AND status!='closed' ORDER BY id DESC LIMIT 1",
            (user_id,),
        ).fetchone()


def db_get_support_ticket(ticket_id: int) -> sqlite3.Row | None:
    with db_lock:
        return get_db().execute(
            "SELECT * FROM support_tickets WHERE id=?", (ticket_id,)
        ).fetchone()


def db_list_user_support_tickets(
    user_id: int, limit: int = 5, offset: int = 0,
) -> list[sqlite3.Row]:
    with db_lock:
        return get_db().execute(
            """SELECT * FROM support_tickets WHERE user_id=?
               ORDER BY updated_at DESC,id DESC LIMIT ? OFFSET ?""",
            (user_id, limit, offset),
        ).fetchall()


def db_count_user_support_tickets(user_id: int) -> int:
    with db_lock:
        row = get_db().execute(
            "SELECT COUNT(*) FROM support_tickets WHERE user_id=?", (user_id,)
        ).fetchone()
        return int(row[0])


def db_list_support_tickets(
    scope: str = "open", query: str = "", limit: int = 5, offset: int = 0,
) -> list[sqlite3.Row]:
    if scope not in {"open", "closed", "all"}:
        raise ValueError("Unsupported support-ticket scope")
    search = query.strip()[:100]
    pattern = f"%{search}%"
    with db_lock:
        return get_db().execute(
            """SELECT * FROM support_tickets
               WHERE (?='all' OR (?='open' AND status!='closed') OR (?='closed' AND status='closed'))
                 AND (?='' OR CAST(id AS TEXT) LIKE ? OR CAST(user_id AS TEXT) LIKE ?
                      OR username LIKE ? COLLATE NOCASE OR first_name LIKE ? COLLATE NOCASE)
               ORDER BY CASE WHEN status='closed' THEN 1 ELSE 0 END,
                        updated_at DESC,id DESC LIMIT ? OFFSET ?""",
            (scope, scope, scope, search, *(pattern for _ in range(4)), limit, offset),
        ).fetchall()


def db_count_support_tickets(scope: str = "open", query: str = "") -> int:
    if scope not in {"open", "closed", "all"}:
        raise ValueError("Unsupported support-ticket scope")
    search = query.strip()[:100]
    pattern = f"%{search}%"
    with db_lock:
        row = get_db().execute(
            """SELECT COUNT(*) FROM support_tickets
               WHERE (?='all' OR (?='open' AND status!='closed') OR (?='closed' AND status='closed'))
                 AND (?='' OR CAST(id AS TEXT) LIKE ? OR CAST(user_id AS TEXT) LIKE ?
                      OR username LIKE ? COLLATE NOCASE OR first_name LIKE ? COLLATE NOCASE)""",
            (scope, scope, scope, search, *(pattern for _ in range(4))),
        ).fetchone()
        return int(row[0])


def db_get_support_ticket_messages(ticket_id: int) -> list[sqlite3.Row]:
    with db_lock:
        return get_db().execute(
            "SELECT * FROM support_ticket_messages WHERE ticket_id=? ORDER BY id",
            (ticket_id,),
        ).fetchall()


def db_add_support_ticket_message(
    ticket_id: int, sender_id: int, sender_role: str, message: str,
) -> bool:
    if sender_role not in {"user", "admin"}:
        raise ValueError("Unsupported support-ticket sender role")
    now = datetime.datetime.now(datetime.timezone.utc).isoformat()
    with db_lock:
        conn = get_db()
        conn.execute("BEGIN IMMEDIATE")
        try:
            ticket = conn.execute(
                "SELECT user_id,status FROM support_tickets WHERE id=?", (ticket_id,)
            ).fetchone()
            if ticket is None or ticket["status"] == "closed":
                conn.rollback()
                return False
            if sender_role == "user" and int(ticket["user_id"]) != int(sender_id):
                conn.rollback()
                return False
            next_status = "waiting_admin" if sender_role == "user" else "waiting_user"
            conn.execute(
                """INSERT INTO support_ticket_messages
                   (ticket_id,sender_id,sender_role,message,created_at)
                   VALUES (?,?,?,?,?)""",
                (ticket_id, sender_id, sender_role, message, now),
            )
            conn.execute(
                "UPDATE support_tickets SET status=?,updated_at=? WHERE id=?",
                (next_status, now, ticket_id),
            )
            conn.commit()
            return True
        except Exception:
            conn.rollback()
            raise


def db_close_support_ticket(
    ticket_id: int, actor_id: int, actor_role: str,
) -> bool:
    if actor_role not in {"user", "admin"}:
        raise ValueError("Unsupported support-ticket actor role")
    now = datetime.datetime.now(datetime.timezone.utc).isoformat()
    with db_lock:
        conn = get_db()
        conn.execute("BEGIN IMMEDIATE")
        try:
            ticket = conn.execute(
                "SELECT user_id,status FROM support_tickets WHERE id=?", (ticket_id,)
            ).fetchone()
            if ticket is None or ticket["status"] == "closed":
                conn.rollback()
                return False
            if actor_role == "user" and int(ticket["user_id"]) != int(actor_id):
                conn.rollback()
                return False
            conn.execute(
                """UPDATE support_tickets
                   SET status='closed',updated_at=?,closed_at=?,closed_by=?,closed_by_role=?
                   WHERE id=? AND status!='closed'""",
                (now, now, actor_id, actor_role, ticket_id),
            )
            actor_label = "المستخدم" if actor_role == "user" else "الإدارة"
            conn.execute(
                """INSERT INTO support_ticket_messages
                   (ticket_id,sender_id,sender_role,message,created_at)
                   VALUES (?,?,'system',?,?)""",
                (ticket_id, actor_id, f"أُغلقت المذكرة بواسطة {actor_label}.", now),
            )
            conn.commit()
            return True
        except Exception:
            conn.rollback()
            raise


# Persistent support conversations. The older support_tickets tables above are retained
# only as a migration source so existing records are merged without loss.
def db_get_or_create_support_conversation(
    user_id: int, username: str = "", first_name: str = "",
) -> sqlite3.Row:
    now = datetime.datetime.now(datetime.timezone.utc).isoformat()
    with db_lock:
        conn = get_db()
        conn.execute(
            """INSERT INTO support_conversations
               (user_id,username,first_name,created_at,updated_at)
               VALUES (?,?,?,?,?)
               ON CONFLICT(user_id) DO UPDATE SET
                 username=CASE WHEN excluded.username!='' THEN excluded.username ELSE support_conversations.username END,
                 first_name=CASE WHEN excluded.first_name!='' THEN excluded.first_name ELSE support_conversations.first_name END""",
            (user_id, username or "", first_name or "", now, now),
        )
        conn.commit()
        return conn.execute(
            "SELECT * FROM support_conversations WHERE user_id=?", (user_id,)
        ).fetchone()


def db_get_support_conversation(conversation_id: int) -> sqlite3.Row | None:
    with db_lock:
        return get_db().execute(
            "SELECT * FROM support_conversations WHERE id=?", (conversation_id,)
        ).fetchone()


def db_get_user_support_conversation(user_id: int) -> sqlite3.Row | None:
    with db_lock:
        return get_db().execute(
            "SELECT * FROM support_conversations WHERE user_id=?", (user_id,)
        ).fetchone()


def db_add_support_conversation_message(
    conversation_id: int, sender_id: int, sender_role: str, message: str,
) -> bool:
    if sender_role not in {"user", "admin"}:
        raise ValueError("Unsupported support-conversation sender role")
    now = datetime.datetime.now(datetime.timezone.utc).isoformat()
    with db_lock:
        conn = get_db()
        conn.execute("BEGIN IMMEDIATE")
        try:
            conversation = conn.execute(
                "SELECT user_id FROM support_conversations WHERE id=?",
                (conversation_id,),
            ).fetchone()
            if conversation is None:
                conn.rollback()
                return False
            if sender_role == "user" and int(conversation["user_id"]) != int(sender_id):
                conn.rollback()
                return False
            conn.execute(
                """INSERT INTO support_conversation_messages
                   (conversation_id,sender_id,sender_role,message,created_at)
                   VALUES (?,?,?,?,?)""",
                (conversation_id, sender_id, sender_role, message, now),
            )
            conn.execute(
                "UPDATE support_conversations SET updated_at=? WHERE id=?",
                (now, conversation_id),
            )
            conn.commit()
            return True
        except Exception:
            conn.rollback()
            raise


def db_get_support_conversation_messages(conversation_id: int) -> list[sqlite3.Row]:
    with db_lock:
        return get_db().execute(
            """SELECT * FROM support_conversation_messages
               WHERE conversation_id=? ORDER BY id""",
            (conversation_id,),
        ).fetchall()


def db_count_support_conversations(query: str = "") -> int:
    search = query.strip()[:100]
    pattern = f"%{search}%"
    with db_lock:
        row = get_db().execute(
            """SELECT COUNT(*) FROM support_conversations
               WHERE ?='' OR CAST(user_id AS TEXT) LIKE ?
                 OR username LIKE ? COLLATE NOCASE OR first_name LIKE ? COLLATE NOCASE""",
            (search, pattern, pattern, pattern),
        ).fetchone()
        return int(row[0])


def db_list_support_conversations(
    query: str = "", limit: int = 6, offset: int = 0,
) -> list[sqlite3.Row]:
    search = query.strip()[:100]
    pattern = f"%{search}%"
    with db_lock:
        return get_db().execute(
            """SELECT c.*,
                      COALESCE((SELECT sender_role FROM support_conversation_messages m
                                WHERE m.conversation_id=c.id ORDER BY m.id DESC LIMIT 1),'none') AS last_sender_role,
                      COALESCE((SELECT message FROM support_conversation_messages m
                                WHERE m.conversation_id=c.id ORDER BY m.id DESC LIMIT 1),'') AS last_message
               FROM support_conversations c
               WHERE ?='' OR CAST(c.user_id AS TEXT) LIKE ?
                 OR c.username LIKE ? COLLATE NOCASE OR c.first_name LIKE ? COLLATE NOCASE
               ORDER BY c.updated_at DESC,c.id DESC LIMIT ? OFFSET ?""",
            (search, pattern, pattern, pattern, limit, offset),
        ).fetchall()


def db_set_support_conversation_view(
    conversation_id: int,
    viewer_role: str,
    viewer_id: int,
    chat_id: int,
    message_id: int,
    input_mode: bool = False,
) -> None:
    if viewer_role not in {"user", "admin"}:
        raise ValueError("Unsupported support-conversation viewer role")
    now = datetime.datetime.now(datetime.timezone.utc).isoformat()
    with db_lock:
        conn = get_db()
        conn.execute(
            "DELETE FROM support_conversation_views WHERE viewer_role=? AND viewer_id=? AND conversation_id<>?",
            (viewer_role, viewer_id, conversation_id),
        )
        conn.execute(
            "UPDATE support_conversation_views SET input_mode=0 WHERE viewer_role=? AND viewer_id=?",
            (viewer_role, viewer_id),
        )
        conn.execute(
            """INSERT INTO support_conversation_views
               (conversation_id,viewer_role,viewer_id,chat_id,message_id,input_mode,updated_at)
               VALUES (?,?,?,?,?,?,?)
               ON CONFLICT(conversation_id,viewer_role,viewer_id) DO UPDATE SET
                 chat_id=excluded.chat_id,message_id=excluded.message_id,
                 input_mode=excluded.input_mode,updated_at=excluded.updated_at""",
            (conversation_id, viewer_role, viewer_id, chat_id, message_id, int(input_mode), now),
        )
        conn.commit()


def db_clear_support_input_mode(viewer_role: str, viewer_id: int) -> None:
    if viewer_role not in {"user", "admin"}:
        return
    with db_lock:
        conn = get_db()
        conn.execute(
            "UPDATE support_conversation_views SET input_mode=0 WHERE viewer_role=? AND viewer_id=?",
            (viewer_role, viewer_id),
        )
        conn.commit()


def db_get_pending_support_input(viewer_role: str, viewer_id: int) -> sqlite3.Row | None:
    with db_lock:
        return get_db().execute(
            """SELECT c.*,v.chat_id AS view_chat_id,v.message_id AS view_message_id
               FROM support_conversation_views v
               JOIN support_conversations c ON c.id=v.conversation_id
               WHERE v.viewer_role=? AND v.viewer_id=? AND v.input_mode=1
               ORDER BY v.updated_at DESC LIMIT 1""",
            (viewer_role, viewer_id),
        ).fetchone()


def db_get_support_conversation_view(
    conversation_id: int, viewer_role: str, viewer_id: int,
) -> sqlite3.Row | None:
    with db_lock:
        return get_db().execute(
            """SELECT * FROM support_conversation_views
               WHERE conversation_id=? AND viewer_role=? AND viewer_id=?""",
            (conversation_id, viewer_role, viewer_id),
        ).fetchone()


def db_list_support_conversation_views(
    conversation_id: int, viewer_role: str,
) -> list[sqlite3.Row]:
    with db_lock:
        return get_db().execute(
            """SELECT * FROM support_conversation_views
               WHERE conversation_id=? AND viewer_role=? ORDER BY viewer_id""",
            (conversation_id, viewer_role),
        ).fetchall()


def db_get_support_conversation_notification(
    conversation_id: int, recipient_role: str, recipient_id: int,
) -> sqlite3.Row | None:
    with db_lock:
        return get_db().execute(
            """SELECT * FROM support_conversation_notifications
               WHERE conversation_id=? AND recipient_role=? AND recipient_id=?""",
            (conversation_id, recipient_role, recipient_id),
        ).fetchone()


def db_list_support_conversation_notifications(
    conversation_id: int, recipient_role: str,
) -> list[sqlite3.Row]:
    with db_lock:
        return get_db().execute(
            """SELECT * FROM support_conversation_notifications
               WHERE conversation_id=? AND recipient_role=? ORDER BY recipient_id""",
            (conversation_id, recipient_role),
        ).fetchall()


def db_set_support_conversation_notification(
    conversation_id: int,
    recipient_role: str,
    recipient_id: int,
    sender_role: str,
    chat_id: int,
    message_id: int,
    message_count: int,
) -> None:
    if recipient_role not in {"user", "admin"} or sender_role not in {"user", "admin"}:
        raise ValueError("Unsupported support-conversation notification role")
    now = datetime.datetime.now(datetime.timezone.utc).isoformat()
    with db_lock:
        conn = get_db()
        conn.execute(
            """INSERT INTO support_conversation_notifications
               (conversation_id,recipient_role,recipient_id,sender_role,chat_id,message_id,message_count,updated_at)
               VALUES (?,?,?,?,?,?,?,?)
               ON CONFLICT(conversation_id,recipient_role,recipient_id) DO UPDATE SET
                 sender_role=excluded.sender_role,chat_id=excluded.chat_id,
                 message_id=excluded.message_id,message_count=excluded.message_count,
                 updated_at=excluded.updated_at""",
            (conversation_id, recipient_role, recipient_id, sender_role,
             chat_id, message_id, max(1, int(message_count)), now),
        )
        conn.commit()


def db_delete_support_conversation_notification(
    conversation_id: int, recipient_role: str, recipient_id: int | None = None,
) -> None:
    if recipient_role not in {"user", "admin"}:
        return
    with db_lock:
        conn = get_db()
        if recipient_id is None:
            conn.execute(
                "DELETE FROM support_conversation_notifications WHERE conversation_id=? AND recipient_role=?",
                (conversation_id, recipient_role),
            )
        else:
            conn.execute(
                """DELETE FROM support_conversation_notifications
                   WHERE conversation_id=? AND recipient_role=? AND recipient_id=?""",
                (conversation_id, recipient_role, recipient_id),
            )
        conn.commit()


# Limited-use offers and offer-only payment records. These remain separate from
# the standard payment gateway settings, temporary payment links, and payments queue.
OFFER_PAYMENT_METHODS = {"sham_usd", "sham_syp", "usdt", "visa"}
OFFER_PAYMENT_ACTIVE_STATUSES = {"awaiting_txid", "awaiting_admin_link", "awaiting_external_payment"}


def db_create_offer(
    token_hash: str,
    title: str,
    capacity: int,
    duration_minutes: int,
    payment_settings: dict[str, dict[str, str]],
    created_by: int | None = None,
    description: str = "",
) -> tuple[int, str]:
    if not token_hash or not title.strip():
        raise ValueError("Offer token and title are required")
    if not 1 <= int(capacity) <= 10000:
        raise ValueError("Offer capacity must be between 1 and 10000")
    if not 1 <= int(duration_minutes) <= 10080:
        raise ValueError("Offer duration must be between 1 and 10080 minutes")
    description = str(description or "").strip()
    if len(description) > 500:
        raise ValueError("Offer description must be at most 500 characters")
    now = datetime.datetime.now(datetime.timezone.utc)
    expires = now + datetime.timedelta(minutes=int(duration_minutes))
    with db_lock:
        conn = get_db()
        cursor = conn.execute(
            """INSERT INTO offers
               (token_hash,title,capacity,duration_minutes,payment_settings_json,created_at,expires_at,expiration_mode,status,created_by,description)
               VALUES (?,?,?,?,?,?,?,'per_user','active',?,?)""",
            (token_hash, title.strip()[:120], int(capacity), int(duration_minutes),
             json.dumps(payment_settings, ensure_ascii=False), now.isoformat(), expires.isoformat(), created_by, description),
        )
        conn.commit()
        return int(cursor.lastrowid), expires.isoformat()


def db_get_offer(offer_id: int) -> dict[str, Any] | None:
    with db_lock:
        row = get_db().execute(
            """SELECT o.*,
                      (SELECT COUNT(*) FROM offer_claims c WHERE c.offer_id=o.id) AS claimed_count
               FROM offers o WHERE o.id=?""",
            (int(offer_id),),
        ).fetchone()
        return dict(row) if row else None


def db_get_offer_by_token(token_hash: str) -> dict[str, Any] | None:
    with db_lock:
        row = get_db().execute("SELECT * FROM offers WHERE token_hash=?", (token_hash,)).fetchone()
        return dict(row) if row else None


def db_list_offers(limit: int = 6, offset: int = 0) -> list[sqlite3.Row]:
    with db_lock:
        return get_db().execute(
            """SELECT o.*,
                      (SELECT COUNT(*) FROM offer_claims c WHERE c.offer_id=o.id) AS claimed_count
               FROM offers o ORDER BY o.created_at DESC,o.id DESC LIMIT ? OFFSET ?""",
            (max(1, int(limit)), max(0, int(offset))),
        ).fetchall()


def db_count_offers() -> int:
    with db_lock:
        return int(get_db().execute("SELECT COUNT(*) FROM offers").fetchone()[0])


def db_set_offer_status(offer_id: int, status: str) -> bool:
    if status not in {"active", "closed"}:
        raise ValueError("Unsupported offer status")
    with db_lock:
        conn = get_db()
        cursor = conn.execute(
            "UPDATE offers SET status=? WHERE id=? AND status IN ('active','sold_out')",
            (status, int(offer_id)),
        )
        conn.commit()
        return cursor.rowcount == 1


def db_claim_offer(token_hash: str, user_id: int) -> tuple[dict[str, Any] | None, dict[str, Any] | None, str]:
    """Atomically reserve one unique user slot and start that user's offer timer."""
    now = datetime.datetime.now(datetime.timezone.utc)
    with db_lock:
        conn = get_db()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM offers WHERE token_hash=?", (token_hash,)).fetchone()
            if row is None:
                conn.commit()
                return None, None, "missing"
            offer = dict(row)
            expires = datetime.datetime.fromisoformat(offer["expires_at"])
            if offer["status"] == "closed":
                conn.commit()
                return offer, None, "closed"
            if offer["status"] == "expired" or (
                offer.get("expiration_mode", "global") != "per_user" and expires <= now
            ):
                conn.execute("UPDATE offers SET status='expired' WHERE id=? AND status IN ('active','sold_out')", (offer["id"],))
                conn.commit()
                offer["status"] = "expired"
                return offer, None, "expired"
            existing = conn.execute(
                "SELECT * FROM offer_claims WHERE offer_id=? AND user_id=?",
                (offer["id"], int(user_id)),
            ).fetchone()
            if existing:
                conn.commit()
                return offer, dict(existing), "existing"
            if offer["status"] == "sold_out":
                conn.commit()
                return offer, None, "sold_out"
            used = int(conn.execute(
                "SELECT COUNT(*) FROM offer_claims WHERE offer_id=?", (offer["id"],)
            ).fetchone()[0])
            if used >= int(offer["capacity"]):
                conn.execute("UPDATE offers SET status='sold_out' WHERE id=?", (offer["id"],))
                conn.commit()
                offer["status"] = "sold_out"
                return offer, None, "sold_out"
            claim_expires = now + datetime.timedelta(minutes=int(offer["duration_minutes"]))
            cursor = conn.execute(
                "INSERT INTO offer_claims(offer_id,user_id,claimed_at,expires_at,status) VALUES (?,?,?,?, 'open')",
                (offer["id"], int(user_id), now.isoformat(), claim_expires.isoformat()),
            )
            claim = conn.execute("SELECT * FROM offer_claims WHERE id=?", (cursor.lastrowid,)).fetchone()
            new_used = used + 1
            if new_used >= int(offer["capacity"]):
                conn.execute("UPDATE offers SET status='sold_out' WHERE id=?", (offer["id"],))
                offer["status"] = "sold_out"
            conn.commit()
            return offer, dict(claim), "claimed"
        except Exception:
            conn.rollback()
            raise


def db_get_offer_claim(claim_id: int, user_id: int | None = None) -> dict[str, Any] | None:
    query = """SELECT c.*,o.title,o.capacity,o.duration_minutes,o.expires_at AS offer_expires_at,
                      COALESCE(NULLIF(c.expires_at,''),o.expires_at) AS claim_expires_at,
                      o.expiration_mode,
                      o.status AS offer_status,o.payment_settings_json,o.token_hash,o.description
               FROM offer_claims c JOIN offers o ON o.id=c.offer_id WHERE c.id=?"""
    args: tuple[Any, ...] = (int(claim_id),)
    if user_id is not None:
        query += " AND c.user_id=?"
        args += (int(user_id),)
    with db_lock:
        row = get_db().execute(query, args).fetchone()
        return dict(row) if row else None


def db_set_offer_claim_view(claim_id: int, user_id: int, chat_id: int, message_id: int) -> bool:
    with db_lock:
        conn = get_db()
        cursor = conn.execute(
            "UPDATE offer_claims SET view_chat_id=?,view_message_id=? WHERE id=? AND user_id=?",
            (int(chat_id), int(message_id), int(claim_id), int(user_id)),
        )
        conn.commit()
        return cursor.rowcount == 1


def db_get_offer_payment_settings(method: str) -> dict[str, str]:
    if method not in OFFER_PAYMENT_METHODS:
        raise ValueError("Unknown offer payment method")
    with db_lock:
        conn = get_db()
        conn.execute("INSERT OR IGNORE INTO offer_payment_settings(method) VALUES (?)", (method,))
        conn.commit()
        row = conn.execute("SELECT * FROM offer_payment_settings WHERE method=?", (method,)).fetchone()
        return dict(row)


def db_set_offer_payment_settings(
    method: str, price: str, payment_code: str = "",
    wallet_bep20: str = "", wallet_trc20: str = "",
) -> None:
    if method not in OFFER_PAYMENT_METHODS:
        raise ValueError("Unknown offer payment method")
    if len(str(price)) > 40 or len(payment_code) > 500 or len(wallet_bep20) > 250 or len(wallet_trc20) > 250:
        raise ValueError("Offer payment setting exceeds its maximum length")
    now = datetime.datetime.now(datetime.timezone.utc).isoformat()
    with db_lock:
        conn = get_db()
        conn.execute(
            """INSERT INTO offer_payment_settings
               (method,price,payment_code,wallet_bep20,wallet_trc20,updated_at)
               VALUES (?,?,?,?,?,?)
               ON CONFLICT(method) DO UPDATE SET price=excluded.price,
                 payment_code=excluded.payment_code,wallet_bep20=excluded.wallet_bep20,
                 wallet_trc20=excluded.wallet_trc20,updated_at=excluded.updated_at""",
            (method, str(price).strip(), payment_code.strip(), wallet_bep20.strip(), wallet_trc20.strip(), now),
        )
        conn.commit()


def db_set_offer_payment_enabled(method: str, enabled: bool) -> None:
    if method not in OFFER_PAYMENT_METHODS:
        raise ValueError("Unknown offer payment method")
    now = datetime.datetime.now(datetime.timezone.utc).isoformat()
    with db_lock:
        conn = get_db()
        conn.execute(
            """INSERT INTO offer_payment_settings(method,enabled,updated_at) VALUES (?,?,?)
               ON CONFLICT(method) DO UPDATE SET enabled=excluded.enabled,updated_at=excluded.updated_at""",
            (method, int(bool(enabled)), now),
        )
        conn.commit()


def db_set_offer_public_visa_url(url: str) -> None:
    if len(url) > 2000:
        raise ValueError("Visa payment URL is too long")
    now = datetime.datetime.now(datetime.timezone.utc).isoformat()
    with db_lock:
        conn = get_db()
        conn.execute(
            """INSERT INTO offer_payment_settings(method,public_visa_url,updated_at)
               VALUES ('visa',?,?)
               ON CONFLICT(method) DO UPDATE SET
                 public_visa_url=excluded.public_visa_url,updated_at=excluded.updated_at""",
            (url.strip(), now),
        )
        conn.commit()


def db_create_offer_payment(
    offer_id: int, claim_id: int, user_id: int, gateway: str, amount: str,
    visa_url: str = "",
) -> tuple[int | None, str]:
    if gateway not in OFFER_PAYMENT_METHODS:
        return None, "invalid_method"
    now = datetime.datetime.now(datetime.timezone.utc)
    with db_lock:
        conn = get_db()
        try:
            conn.execute("BEGIN IMMEDIATE")
            claim = conn.execute(
                """SELECT c.*,COALESCE(NULLIF(c.expires_at,''),o.expires_at) AS claim_expires_at,
                          o.status AS offer_status FROM offer_claims c
                   JOIN offers o ON o.id=c.offer_id WHERE c.id=? AND c.offer_id=? AND c.user_id=?""",
                (int(claim_id), int(offer_id), int(user_id)),
            ).fetchone()
            if not claim:
                conn.rollback()
                return None, "not_found"
            if claim["offer_status"] in {"closed", "expired"} or datetime.datetime.fromisoformat(claim["claim_expires_at"]) <= now:
                conn.rollback()
                return None, "expired"
            if claim["status"] == "approved":
                conn.rollback()
                return None, "approved"
            active = conn.execute(
                """SELECT id,status FROM offer_payments WHERE claim_id=?
                   AND status IN ('pending','awaiting_txid','awaiting_admin_link','awaiting_external_payment')
                   ORDER BY id DESC LIMIT 1""",
                (int(claim_id),),
            ).fetchone()
            if active and active["status"] == "pending":
                conn.rollback()
                return int(active["id"]), "pending"
            if active:
                conn.execute("UPDATE offer_payments SET status='cancelled',updated_at=? WHERE id=?", (now.isoformat(), active["id"]))
            status = (
                "awaiting_external_payment" if gateway == "visa" and visa_url
                else "awaiting_admin_link" if gateway == "visa"
                else "awaiting_txid"
            )
            cursor = conn.execute(
                """INSERT INTO offer_payments
                   (offer_id,claim_id,user_id,gateway,amount,status,visa_url,expires_at,created_at,updated_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?)""",
                (int(offer_id), int(claim_id), int(user_id), gateway, str(amount), status, str(visa_url),
                 claim["claim_expires_at"], now.isoformat(), now.isoformat()),
            )
            conn.execute("UPDATE offer_claims SET status=? WHERE id=?", (status, int(claim_id)))
            conn.commit()
            return int(cursor.lastrowid), "ok"
        except Exception:
            conn.rollback()
            raise


def db_get_offer_payment(payment_id: int) -> dict[str, Any] | None:
    with db_lock:
        conn = get_db()
        _expire_offer_records_locked(conn)
        row = conn.execute(
            """SELECT p.*,o.title AS offer_title,o.expires_at AS offer_expires_at,
                      c.view_chat_id,c.view_message_id,u.username,u.first_name,u.last_name
               FROM offer_payments p JOIN offers o ON o.id=p.offer_id
               JOIN offer_claims c ON c.id=p.claim_id
               LEFT JOIN users u ON u.user_id=p.user_id WHERE p.id=?""",
            (int(payment_id),),
        ).fetchone()
        return dict(row) if row else None


def db_get_active_offer_payment_for_user(user_id: int) -> dict[str, Any] | None:
    now = datetime.datetime.now(datetime.timezone.utc).isoformat()
    with db_lock:
        row = get_db().execute(
            """SELECT p.* FROM offer_payments p WHERE p.user_id=?
               AND p.status IN ('awaiting_txid','awaiting_external_payment') AND p.expires_at>?
               ORDER BY p.id DESC LIMIT 1""",
            (int(user_id), now),
        ).fetchone()
        return dict(row) if row else None


def db_attach_offer_visa_url(payment_id: int, visa_url: str) -> tuple[bool, str]:
    now = datetime.datetime.now(datetime.timezone.utc).isoformat()
    with db_lock:
        conn = get_db()
        cursor = conn.execute(
            """UPDATE offer_payments SET visa_url=?,status='awaiting_external_payment',updated_at=?
               WHERE id=? AND status='awaiting_admin_link' AND expires_at>?""",
            (visa_url, now, int(payment_id), now),
        )
        if cursor.rowcount:
            conn.execute("UPDATE offer_claims SET status='awaiting_external_payment' WHERE id=(SELECT claim_id FROM offer_payments WHERE id=?)", (int(payment_id),))
            conn.commit()
            return True, "ok"
        row = conn.execute("SELECT status,expires_at FROM offer_payments WHERE id=?", (int(payment_id),)).fetchone()
        conn.commit()
        return False, "expired" if not row or str(row["expires_at"]) <= now else str(row["status"])


def db_mark_offer_visa_visited(payment_id: int, user_id: int) -> bool:
    now = datetime.datetime.now(datetime.timezone.utc).isoformat()
    with db_lock:
        conn = get_db()
        cursor = conn.execute(
            """UPDATE offer_payments SET status='awaiting_txid',updated_at=?
               WHERE id=? AND user_id=? AND status='awaiting_external_payment' AND expires_at>?""",
            (now, int(payment_id), int(user_id), now),
        )
        if cursor.rowcount:
            conn.execute("UPDATE offer_claims SET status='awaiting_txid' WHERE id=(SELECT claim_id FROM offer_payments WHERE id=?)", (int(payment_id),))
            conn.commit()
            return True
        conn.commit()
        return False


def db_submit_offer_payment_txid(payment_id: int, user_id: int, txid: str) -> tuple[bool, str]:
    code = txid.strip()
    if not code or len(code) > MAX_TXID_LENGTH:
        return False, "invalid"
    now = datetime.datetime.now(datetime.timezone.utc)
    with db_lock:
        conn = get_db()
        try:
            conn.execute("BEGIN IMMEDIATE")
            payment = conn.execute(
                "SELECT * FROM offer_payments WHERE id=? AND user_id=?",
                (int(payment_id), int(user_id)),
            ).fetchone()
            if not payment or payment["status"] != "awaiting_txid":
                conn.rollback()
                return False, "not_waiting"
            if datetime.datetime.fromisoformat(payment["expires_at"]) <= now:
                conn.execute("UPDATE offer_payments SET status='expired',updated_at=? WHERE id=?", (now.isoformat(), int(payment_id)))
                conn.commit()
                return False, "expired"
            duplicate = conn.execute(
                "SELECT 1 FROM payments WHERE pay_code=? COLLATE NOCASE LIMIT 1", (code,)
            ).fetchone() or conn.execute(
                "SELECT 1 FROM offer_payments WHERE txid=? COLLATE NOCASE LIMIT 1", (code,)
            ).fetchone()
            if duplicate:
                conn.rollback()
                return False, "duplicate"
            conn.execute(
                "UPDATE offer_payments SET txid=?,status='pending',updated_at=? WHERE id=?",
                (code, now.isoformat(), int(payment_id)),
            )
            conn.execute("UPDATE offer_claims SET status='pending' WHERE id=?", (int(payment["claim_id"]),))
            conn.commit()
            return True, "submitted"
        except Exception:
            conn.rollback()
            raise


def db_submit_offer_payment_receipt(
    payment_id: int, user_id: int, file_id: str, proof_type: str,
    file_name: str = "", caption: str = "",
) -> tuple[bool, str]:
    if not file_id or proof_type not in {"photo", "pdf"}:
        return False, "invalid"
    if len(file_name) > 250 or len(caption) > 1000:
        return False, "invalid"
    now = datetime.datetime.now(datetime.timezone.utc)
    with db_lock:
        conn = get_db()
        try:
            conn.execute("BEGIN IMMEDIATE")
            payment = conn.execute(
                "SELECT * FROM offer_payments WHERE id=? AND user_id=?",
                (int(payment_id), int(user_id)),
            ).fetchone()
            if not payment or payment["status"] != "awaiting_txid":
                conn.rollback()
                return False, "not_waiting"
            gateway = str(payment["gateway"] or "")
            if not ((gateway.startswith("sham_") and proof_type in {"photo", "pdf"}) or (gateway == "usdt" and proof_type == "photo")):
                conn.rollback()
                return False, "invalid"
            if datetime.datetime.fromisoformat(payment["expires_at"]) <= now:
                conn.execute("UPDATE offer_payments SET status='expired',updated_at=? WHERE id=?", (now.isoformat(), int(payment_id)))
                conn.commit()
                return False, "expired"
            conn.execute(
                """UPDATE offer_payments SET proof_file_id=?,proof_type=?,proof_file_name=?,
                   proof_caption=?,status='pending',updated_at=? WHERE id=? AND status='awaiting_txid'""",
                (file_id, proof_type, file_name[:250], caption[:1000], now.isoformat(), int(payment_id)),
            )
            conn.execute("UPDATE offer_claims SET status='pending' WHERE id=?", (int(payment["claim_id"]),))
            conn.commit()
            return True, "submitted"
        except Exception:
            conn.rollback()
            raise


def db_submit_offer_visa_paid(payment_id: int, user_id: int) -> tuple[bool, str]:
    """Record a user's return from Visa checkout; it does not verify provider payment."""
    now = datetime.datetime.now(datetime.timezone.utc)
    with db_lock:
        conn = get_db()
        try:
            conn.execute("BEGIN IMMEDIATE")
            payment = conn.execute(
                "SELECT claim_id,status,expires_at,gateway FROM offer_payments WHERE id=? AND user_id=?",
                (int(payment_id), int(user_id)),
            ).fetchone()
            if not payment or payment["gateway"] != "visa" or payment["status"] != "awaiting_external_payment":
                conn.rollback()
                return False, "not_waiting"
            if datetime.datetime.fromisoformat(payment["expires_at"]) <= now:
                conn.execute("UPDATE offer_payments SET status='expired',updated_at=? WHERE id=?", (now.isoformat(), int(payment_id)))
                conn.commit()
                return False, "expired"
            conn.execute(
                "UPDATE offer_payments SET status='pending',updated_at=? WHERE id=? AND status='awaiting_external_payment'",
                (now.isoformat(), int(payment_id)),
            )
            conn.execute("UPDATE offer_claims SET status='pending' WHERE id=?", (int(payment["claim_id"]),))
            conn.commit()
            return True, "submitted"
        except Exception:
            conn.rollback()
            raise


def db_decide_offer_payment(payment_id: int, approved: bool, reject_reason: str = "") -> bool:
    now = datetime.datetime.now(datetime.timezone.utc).isoformat()
    status = "approved" if approved else "rejected"
    with db_lock:
        conn = get_db()
        try:
            conn.execute("BEGIN IMMEDIATE")
            payment = conn.execute(
                "SELECT user_id,claim_id FROM offer_payments WHERE id=? AND status='pending'",
                (int(payment_id),),
            ).fetchone()
            if not payment:
                conn.rollback()
                return False
            conn.execute(
                """UPDATE offer_payments SET status=?,reject_reason=?,updated_at=?
                   WHERE id=? AND status='pending'""",
                (status, "" if approved else (reject_reason or "")[:1000], now, int(payment_id)),
            )
            conn.execute("UPDATE offer_claims SET status=? WHERE id=?", (status, int(payment["claim_id"])))
            if approved:
                conn.execute("UPDATE users SET sub_status='active',sub_type='VIP' WHERE user_id=?", (int(payment["user_id"]),))
            conn.commit()
            return True
        except Exception:
            conn.rollback()
            raise


def db_list_offer_payments(
    offer_id: int, status: str = "all", limit: int = 6, offset: int = 0,
) -> list[sqlite3.Row]:
    if status not in {"all", "pending", "approved", "rejected", "awaiting_admin_link", "awaiting_external_payment", "awaiting_txid"}:
        raise ValueError("Unsupported offer payment status")
    with db_lock:
        conn = get_db()
        _expire_offer_records_locked(conn, int(offer_id))
        return conn.execute(
            """SELECT p.*,u.username,u.first_name,u.last_name FROM offer_payments p
               LEFT JOIN users u ON u.user_id=p.user_id
               WHERE p.offer_id=? AND (?='all' OR p.status=?)
               ORDER BY p.id DESC LIMIT ? OFFSET ?""",
            (int(offer_id), status, status, max(1, int(limit)), max(0, int(offset))),
        ).fetchall()


def db_count_offer_payments(offer_id: int, status: str = "all") -> int:
    if status not in {"all", "pending", "approved", "rejected", "awaiting_admin_link", "awaiting_external_payment", "awaiting_txid"}:
        raise ValueError("Unsupported offer payment status")
    with db_lock:
        conn = get_db()
        _expire_offer_records_locked(conn, int(offer_id))
        return int(conn.execute(
            "SELECT COUNT(*) FROM offer_payments WHERE offer_id=? AND (?='all' OR status=?)",
            (int(offer_id), status, status),
        ).fetchone()[0])

def db_get_latest_offer_payment(claim_id: int) -> dict[str, Any] | None:
    with db_lock:
        row = get_db().execute(
            "SELECT * FROM offer_payments WHERE claim_id=? ORDER BY id DESC LIMIT 1",
            (int(claim_id),),
        ).fetchone()
        return dict(row) if row else None


def db_expire_due_offer_claims(limit: int = 100) -> list[dict[str, Any]]:
    """Expire unsubmitted user claims and return their saved Telegram card locations."""
    now = datetime.datetime.now(datetime.timezone.utc).isoformat()
    expirable = ("open", "awaiting_txid", "awaiting_admin_link", "awaiting_external_payment", "rejected", "expired")
    with db_lock:
        conn = get_db()
        try:
            conn.execute("BEGIN IMMEDIATE")
            rows = conn.execute(
                """SELECT c.id,c.offer_id,c.user_id,c.view_chat_id,c.view_message_id,
                          COALESCE(NULLIF(c.expires_at,''),o.expires_at) AS effective_expires_at
                   FROM offer_claims c JOIN offers o ON o.id=c.offer_id
                   WHERE c.status IN (?,?,?,?,?,?) AND c.expiration_notice_sent=0
                     AND COALESCE(NULLIF(c.expires_at,''),o.expires_at)<=?
                   ORDER BY COALESCE(NULLIF(c.expires_at,''),o.expires_at),c.id
                   LIMIT ?""",
                (*expirable, now, max(1, int(limit))),
            ).fetchall()
            for row in rows:
                conn.execute(
                    "UPDATE offer_claims SET status='expired',expiration_notice_sent=1 WHERE id=? AND status IN (?,?,?,?,?,?)",
                    (int(row["id"]), *expirable),
                )
                conn.execute(
                    """UPDATE offer_payments SET status='expired',updated_at=?
                       WHERE claim_id=? AND status IN ('awaiting_txid','awaiting_admin_link','awaiting_external_payment')""",
                    (now, int(row["id"])),
                )
            conn.commit()
            return [dict(row) for row in rows]
        except Exception:
            conn.rollback()
            raise


def db_retry_offer_expiration_notice(claim_id: int) -> None:
    with db_lock:
        conn = get_db()
        conn.execute("UPDATE offer_claims SET expiration_notice_sent=0 WHERE id=? AND status='expired'", (int(claim_id),))
        conn.commit()


def _expire_offer_records_locked(conn: sqlite3.Connection, offer_id: int | None = None) -> None:
    """Lazily persist expiry transitions before staff read offer/payment logs."""
    now = datetime.datetime.now(datetime.timezone.utc).isoformat()
    offer_clause = " AND offer_id=?" if offer_id is not None else ""
    args: tuple[Any, ...] = (now,)
    if offer_id is not None:
        args += (int(offer_id),)
    conn.execute(
        "UPDATE offers SET status='expired' WHERE expiration_mode='global' AND expires_at<=? AND status IN ('active','sold_out')"
        + (" AND id=?" if offer_id is not None else ""),
        args,
    )
    expired = conn.execute(
        "SELECT id,claim_id FROM offer_payments WHERE status IN ('awaiting_txid','awaiting_admin_link','awaiting_external_payment') "
        "AND expires_at<=?" + offer_clause,
        args,
    ).fetchall()
    if expired:
        ids = [int(row["id"]) for row in expired]
        claims = [int(row["claim_id"]) for row in expired]
        conn.executemany(
            "UPDATE offer_payments SET status='expired',updated_at=? WHERE id=?",
            [(now, payment_id) for payment_id in ids],
        )
        conn.executemany(
            "UPDATE offer_claims SET status='expired' WHERE id=? AND status IN ('awaiting_txid','awaiting_admin_link','awaiting_external_payment')",
            [(claim_id,) for claim_id in claims],
        )
    conn.commit()
