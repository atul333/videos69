import os
import html
import io
import random
import re
import json
import subprocess
import sys
import logging
import time as _time
import traceback
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from dotenv import load_dotenv, dotenv_values

# ── Force unbuffered output (essential for nohup to capture print() in real-time)
sys.stdout.reconfigure(line_buffering=True)
sys.stderr.reconfigure(line_buffering=True)
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup, ReplyKeyboardRemove, MessageEntity
from telegram.error import RetryAfter
from telegram.ext import (
    Application, CommandHandler, CallbackQueryHandler,
    ContextTypes, MessageHandler, ChatMemberHandler, filters,
    ConversationHandler, TypeHandler
)
from telegram.request import HTTPXRequest
import aiohttp
import asyncio
import aiosqlite

# Import persistent user state storage (SQLite-backed)
from user_state_storage import (
    load_user_states,
    save_user_states,
    init_db,
    start_flush_loop,
    stop_flush_loop,
    close_persistent_db,
    init_user_state_data,
    cleanup_expired_data,
    get_stats
)

# Import shared sync (cross-bot user, watch metrics, & token sync)
from premium_sync import (
    SHARED_DB_PATH,
    init_premium_sync,
    # Download & watch metrics sync
    get_synced_download_count,
    increment_synced_download,
    increment_synced_video_watch,
    # Bot tokens sync
    register_bot_token,
    # Central users sync (zero-load username tracking in premium_shared.db)
    record_user_bot_start,
    record_user_bot_reachable,
    get_bot_user_counts,
    get_users_for_bot,
    get_user_bot_routes,
    sync_user_action_fast,
    sync_existing_users_batch,
    load_all_shared_users,
    flush_shared_users_batch,
    delete_shared_users_batch,
)
from bot_fleet import (
    load_bot_configs,
    BotFleetManager,
    is_broadcast_only_bot_username,
    send_admin_bot_alert,
)
from ad_booking_db import (
    BROADCAST_TTL_HOURS,
    AD_SLOT_DURATION_HOURS,
    init_ad_booking_db,
    format_ist,
    save_broadcast_record,
    get_active_broadcast_records,
    get_broadcast_record_with_deliveries,
    claim_due_broadcast_deletions,
    mark_broadcast_deleted,
    get_active_slot_bookings,
    is_slot_available,
    get_earliest_available_start_ist,
    get_available_times_for_date_ist,
    parse_custom_ist_datetime,
    parse_phonepe_gift_card,
    create_ad_booking,
    get_ad_booking,
    get_user_ad_bookings,
    get_pending_and_upcoming_bookings,
    set_ad_booking_admin_message,
    approve_ad_booking,
    reject_ad_booking,
    claim_due_approved_bookings,
    mark_ad_booking_live,
    mark_ad_booking_completed,
    mark_ad_booking_failed,
)

# ── Logging setup ─────────────────────────────────────────────────────────────
# Use absolute path so bot.log and .env ALWAYS resolve next to the script, not the CWD.
_BOT_DIR = os.path.dirname(os.path.abspath(__file__))
_ENV_FILE = os.path.join(_BOT_DIR, ".env")
_LOG_FILE = os.path.join(_BOT_DIR, "bot.log")

# Load environment variables explicitly from the workspace .env (override stale shell vars)
load_dotenv(dotenv_path=_ENV_FILE, override=True)

logging.basicConfig(
    level=logging.INFO,           # INFO level — reduces noise in nohup/bot.log
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
    handlers=[
        logging.StreamHandler(sys.stdout),          # → nohup.out
        logging.FileHandler(_LOG_FILE, encoding="utf-8"),  # → bot.log
    ]
)
logger = logging.getLogger("video69_bot")
logger.info("=" * 60)
logger.info("BOT STARTUP — logging initialized. Log file: %s", _LOG_FILE)
logger.info("=" * 60)

# Silence noisy third-party loggers
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
logging.getLogger("aiosqlite").setLevel(logging.WARNING)
logging.getLogger("telegram").setLevel(logging.WARNING)
logging.getLogger("apscheduler").setLevel(logging.WARNING)
logging.getLogger("asyncio").setLevel(logging.WARNING)   # suppresses 'Using selector: EpollSelector'

def _parse_env_int_opt(name: str):
    """Parse an optional integer environment variable, returning None if unset or blank."""
    raw = os.getenv(name, '').strip()
    if not raw:
        return None
    try:
        return int(raw)
    except ValueError:
        return None


BOT_TOKEN = os.getenv('BOT_TOKEN')
CHANNEL_USERNAME = os.getenv('CHANNEL_USERNAME')
CHANNEL_ID = _parse_env_int_opt('CHANNEL_ID')  # Private channel ID from .env

# Use channel ID for private channels, username for public channels
CHANNEL_IDENTIFIER = CHANNEL_ID if CHANNEL_ID else (f"@{CHANNEL_USERNAME}" if CHANNEL_USERNAME else None)

# Admin configuration for support system
ADMIN_USER_ID = int(os.getenv('ADMIN_USER_ID', '7708376300'))  # Admin's Telegram user ID (https://t.me/Deep12048)

# Configure request — pool_size matches MAX_CONCURRENT_REQUESTS (16)
# so no coroutine ever blocks waiting for a free connection.
request = HTTPXRequest(
    connection_pool_size=16,  # must be >= MAX_CONCURRENT_REQUESTS to avoid pool starvation
    connect_timeout=15.0,
    read_timeout=15.0,
    write_timeout=15.0,
    pool_timeout=5.0
)

# 16 concurrent handlers — safe for t4g.medium (2 ARM vCPU, 4 GB RAM);
# async coroutines are lightweight (~50 KB each), so 16 adds ~800 KB overhead max.
# Telegram still bottlenecks at ~30 msg/sec per token; 16 slots ensures
# no handler waits in the semaphore queue during burst traffic.
MAX_CONCURRENT_REQUESTS = 16
request_semaphore = asyncio.Semaphore(MAX_CONCURRENT_REQUESTS)

# ── Admin broadcast state ─────────────────────────────────────────────────────
# Stores per-broadcast deliveries so EACH broadcast/post can be deleted via the
# exact bot token that sent each message.
# Format: {bc_id: {'deliveries': [(bot_token, uid, msg_id), ...], 'ids': {}, 'label': str,
#                  'sent': int, 'bot_token': str, 'mode': 'all'|'single', 'scope_label': str}}
# Capped at _MAX_BROADCAST_HISTORY entries; oldest removed when cap is hit.
_broadcast_history: dict[str, dict] = {}
_MAX_BROADCAST_HISTORY = 20          # keep last 20 broadcasts in memory
# ConversationHandler states for /broadcast (all bots) and /post (single bot)
_BROADCAST_WAITING = 1
_POST_WAITING = 2
# ConversationHandler states for self-serve Ad Slot Booking on @Videos69_Broadcast_bot
_AD_CHOOSE_PACKAGE = 10
_AD_CHOOSE_DATE = 11
_AD_CHOOSE_TIME = 12
_AD_SEND_CONTENT = 13
_AD_PAYMENT_DETAILS = 14
PHONEPE_PAYMENT_VIDEO_URL = "https://youtube.com/shorts/bUX7lTCd4MY?si=WJtpSof6wW_D20wm"
_ad_scheduler_task: asyncio.Task | None = None
# Telegram allows ~30 msg/sec per bot token; cap at 10 users/sec per bot to stay safe.
BROADCAST_RATE_PER_SEC = max(1, int(os.getenv("BROADCAST_RATE_PER_SEC", "10")))
BROADCAST_MIN_INTERVAL = 1.0 / BROADCAST_RATE_PER_SEC  # 0.1s per user per bot
_TELEGRAM_MAX_DOWNLOAD_BYTES = 20 * 1024 * 1024  # Bot API file download limit (20 MB)

# ── /stats cooldown ──
# Prevents the bot from sending duplicate stats messages when /stats is
# pressed many times in rapid succession. First call goes through; any
# subsequent call within _STATS_COOLDOWN seconds is silently dropped.
_stats_lock    = asyncio.Lock()
_stats_last_ts: float = 0.0
_STATS_COOLDOWN = 5.0  # seconds


# Load user states from persistent storage (replaces in-memory dictionary)
# Structure: {user_id: {'seen_videos': [], 'hourly_count': 0, 'last_reset': datetime}}
user_states = load_user_states()

# Per-user cooldown: user_id → timestamp of last video served (1 video per 2s)
import time as _time
_next_video_cooldown: dict[int, float] = {}
_NEXT_VIDEO_COOLDOWN_SECONDS = 2

# Daily free download limit shared across all bots (resets at 12:00 AM IST)
DAILY_DOWNLOAD_LIMIT = max(1, int(os.getenv('DAILY_DOWNLOAD_LIMIT', '20')))
_download_user_locks: dict[int, asyncio.Lock] = {}


def _get_download_lock(user_id: int) -> asyncio.Lock:
    """Return a per-user lock serializing download quota check + send + increment."""
    lock = _download_user_locks.get(user_id)
    if lock is None:
        if len(_download_user_locks) > 10000:
            _download_user_locks.clear()
        lock = asyncio.Lock()
        _download_user_locks[user_id] = lock
    return lock

# Bot username fallback (from .env)
BOT_USERNAME = os.getenv('BOT_USERNAME', 'Test_videos69_bot')

# Message ID range configuration (from .env)
MIN_MESSAGE_ID = 1
MAX_MESSAGE_ID = int(os.getenv('MAX_MESSAGE_ID', '10'))  # Maximum message ID in your channel

# Pre-built frozenset of all video IDs — computed ONCE at startup.
_ALL_VIDEO_IDS: frozenset = frozenset(range(MIN_MESSAGE_ID, MAX_MESSAGE_ID + 1))
_TOTAL_VIDEOS: int = len(_ALL_VIDEO_IDS)          # cached length, avoids len() call per request
_FAST_PATH_THRESHOLD: int = int(_TOTAL_VIDEOS * 0.8)  # integer, avoids float multiply per request
_CATALOG_CACHE: dict[tuple[int, int], tuple[frozenset, int]] = {
    (MIN_MESSAGE_ID, MAX_MESSAGE_ID): (_ALL_VIDEO_IDS, _FAST_PATH_THRESHOLD)
}

# Module-level IST offset — avoids re-creating timedelta on EVERY request
_IST_OFFSET = timedelta(hours=5, minutes=30)

# One-second resolution datetime.now() cache — avoids repeated syscalls per request
_now_cache: list = [None, 0.0]  # [cached_dt, cached_at_monotonic]

def _now_utc() -> datetime:
    """Return datetime.now(timezone.utc) cached at 1-second resolution.
    Eliminates 3-5 syscalls per request replaced by 1 per second globally.
    """
    mono = _time.monotonic()
    if mono - _now_cache[1] >= 1.0:
        _now_cache[0] = datetime.now(timezone.utc)
        _now_cache[1] = mono
    return _now_cache[0]

# Mandatory channels — loaded strictly from .env on disk (leave unset/blank to disable)
MANDATORY_CHANNEL = None
MANDATORY_CHANNEL_LINK = ""
MANDATORY_CHANNEL_2 = None
MANDATORY_CHANNEL_2_LINK = ""
MANDATORY_CHANNEL_3 = None
MANDATORY_CHANNEL_3_LINK = ""
_mandatory_env_sig = None
_MANDATORY_ENV_KEYS = (
    'MANDATORY_CHANNEL_1_ID', 'MANDATORY_CHANNEL_1_LINK',
    'MANDATORY_CHANNEL_2_ID', 'MANDATORY_CHANNEL_2_LINK',
    'MANDATORY_CHANNEL_3_ID', 'MANDATORY_CHANNEL_3_LINK',
)


def _parse_int_str_opt(val):
    """Parse an optional integer string, returning None if unset or blank."""
    raw = str(val or '').strip()
    if not raw:
        return None
    try:
        return int(raw)
    except ValueError:
        return None


def _load_mandatory_channels_from_env_file(force: bool = False) -> None:
    """Synchronize mandatory channel globals from .env on disk, clearing deleted keys."""
    global MANDATORY_CHANNEL, MANDATORY_CHANNEL_LINK
    global MANDATORY_CHANNEL_2, MANDATORY_CHANNEL_2_LINK
    global MANDATORY_CHANNEL_3, MANDATORY_CHANNEL_3_LINK
    global _mandatory_env_sig

    if not os.path.isfile(_ENV_FILE):
        if force:
            MANDATORY_CHANNEL        = _parse_env_int_opt('MANDATORY_CHANNEL_1_ID')
            MANDATORY_CHANNEL_LINK   = os.getenv('MANDATORY_CHANNEL_1_LINK', '').strip()
            MANDATORY_CHANNEL_2      = _parse_env_int_opt('MANDATORY_CHANNEL_2_ID')
            MANDATORY_CHANNEL_2_LINK = os.getenv('MANDATORY_CHANNEL_2_LINK', '').strip()
            MANDATORY_CHANNEL_3      = _parse_env_int_opt('MANDATORY_CHANNEL_3_ID')
            MANDATORY_CHANNEL_3_LINK = os.getenv('MANDATORY_CHANNEL_3_LINK', '').strip()
        return

    try:
        st = os.stat(_ENV_FILE)
        sig = (st.st_mtime_ns, st.st_size)
    except OSError:
        return

    if not force and sig == _mandatory_env_sig:
        return

    raw = dotenv_values(_ENV_FILE)
    old_tuple = (
        MANDATORY_CHANNEL, MANDATORY_CHANNEL_LINK,
        MANDATORY_CHANNEL_2, MANDATORY_CHANNEL_2_LINK,
        MANDATORY_CHANNEL_3, MANDATORY_CHANNEL_3_LINK,
    )

    MANDATORY_CHANNEL        = _parse_int_str_opt(raw.get('MANDATORY_CHANNEL_1_ID'))
    MANDATORY_CHANNEL_LINK   = str(raw.get('MANDATORY_CHANNEL_1_LINK') or '').strip()
    MANDATORY_CHANNEL_2      = _parse_int_str_opt(raw.get('MANDATORY_CHANNEL_2_ID'))
    MANDATORY_CHANNEL_2_LINK = str(raw.get('MANDATORY_CHANNEL_2_LINK') or '').strip()
    MANDATORY_CHANNEL_3      = _parse_int_str_opt(raw.get('MANDATORY_CHANNEL_3_ID'))
    MANDATORY_CHANNEL_3_LINK = str(raw.get('MANDATORY_CHANNEL_3_LINK') or '').strip()

    for key in _MANDATORY_ENV_KEYS:
        val = raw.get(key)
        if val is None or not str(val).strip():
            os.environ.pop(key, None)
        else:
            os.environ[key] = str(val).strip()

    _mandatory_env_sig = sig
    new_tuple = (
        MANDATORY_CHANNEL, MANDATORY_CHANNEL_LINK,
        MANDATORY_CHANNEL_2, MANDATORY_CHANNEL_2_LINK,
        MANDATORY_CHANNEL_3, MANDATORY_CHANNEL_3_LINK,
    )
    if new_tuple != old_tuple:
        if '_membership_cache' in globals():
            _membership_cache.clear()
        if '_resolved_invite_links' in globals():
            _resolved_invite_links.clear()


_load_mandatory_channels_from_env_file(force=True)
_configured_mc = [
    f"Ch{idx}={cid}"
    for idx, cid in ((1, MANDATORY_CHANNEL), (2, MANDATORY_CHANNEL_2), (3, MANDATORY_CHANNEL_3))
    if cid is not None
]
logger.info(
    "📢 Mandatory channels loaded from %s: %s",
    _ENV_FILE,
    ", ".join(_configured_mc) if _configured_mc else "None (disabled)",
)

# ── Bot users registry (persisted in central DB premium_shared.db, 'shared_users' table) ──
# All reads come from _users_cache (instant, no I/O).
# Writes mark the user dirty; _bot_users_flush_loop writes to central DB every 30 seconds.
OLD_USERS_JSON = "users.json"      # migrated automatically if still present

_users_cache: dict[int, dict] = {}  # {user_id: {first_name, username, ...}}
_users_dirty: set[int] = set()      # user_ids needing a DB write


# ── Persistent pending-deletion registry ─────────────────────────────────────
# Stores video messages that must be deleted after 20 min.
# Survives bot restarts: on startup, overdue entries are deleted immediately
# and still-fresh entries are rescheduled for their remaining window.
# Table lives in user_states.db for simplicity (single DB open connection).

# Multi-bot fleet runtime globals (populated by _async_main)
_fleet_manager: BotFleetManager | None = None
_primary_bot_token: str = ""
_last_daily_report_date: str = ""
_legacy_cleanup_scheduled: bool = False

# Promotion rate card configuration for broadcast-only bot (@Videos69_Broadcast_bot)
DEFAULT_PROMO_RATE_CARD_BOTS = (
    "Videos69_B8_bot",
    "Videos69_B7_bot",
    "Videos69_B6_bot",
    "Videos69_A5_bot",
    "Videos69_B4_bot",
    "Videos69_D3_bot",
)
PROMO_ADMIN_BOT_USERNAME = (
    os.getenv("PROMO_ADMIN_BOT_USERNAME", "videos69_Admin_Bot").strip().lstrip("@")
    or "videos69_Admin_Bot"
)


def _get_promo_rate_card_bots() -> list[str]:
    """Return ordered list of bot usernames (without '@') shown on the Promotion Rate Card."""
    raw = str(os.getenv("PROMO_RATE_CARD_BOTS", "") or "").strip()
    if raw:
        parsed = [u.strip().lstrip("@") for u in re.split(r"[,;\s]+", raw) if u.strip()]
        if parsed:
            return parsed
    return list(DEFAULT_PROMO_RATE_CARD_BOTS)


def _is_broadcast_only_bot(context=None, slot=None, username: str | None = None) -> bool:
    """Return True if the active bot / slot is a broadcast-only bot (e.g. @Videos69_Broadcast_bot)."""
    if slot is not None and getattr(slot, "is_broadcast_only", False):
        return True
    if username and is_broadcast_only_bot_username(username):
        return True
    if context is not None:
        tok = _get_bot_token(context)
        if _fleet_manager and tok:
            s = _fleet_manager.get_slot_by_token(tok)
            if s is not None and getattr(s, "is_broadcast_only", False):
                return True
        uname = _get_bot_username(context)
        if is_broadcast_only_bot_username(uname):
            return True
    return False


def _calc_ten_percent_rupees(value: int) -> int:
    """Return 10% of value rounded to nearest whole rupee (min ₹1 for positive values)."""
    if value <= 0:
        return 0
    return max(1, int((value * 0.10) + 0.5))


async def _build_promo_rate_card() -> tuple[str, InlineKeyboardMarkup]:
    """Build the live Telegram Promotion Rate Card using real per-bot user counts from shared DB."""
    promo_bots = _get_promo_rate_card_bots()
    counts = await get_bot_user_counts(promo_bots)

    bot_lines: list[str] = []
    total_users = 0
    for idx, uname in enumerate(promo_bots, start=1):
        bkey = f"@{uname.lower()}"
        user_cnt = int(counts.get(bkey, 0))
        total_users += user_cnt
        price = _calc_ten_percent_rupees(user_cnt)
        bot_lines.append(
            f"{idx}. @{html.escape(uname)} – <b>{user_cnt:,} users</b> | <b>₹{price:,}</b>"
        )

    combo_original = _calc_ten_percent_rupees(total_users)
    combo_discounted = _calc_ten_percent_rupees(combo_original)  # 90% OFF = pay 10%

    text = (
        "🚀 <b>TELEGRAM PROMOTION RATE CARD</b>\n\n"
        "📢 <b>Bot-wise Promotion (24 Hours)</b>\n\n"
        + "\n".join(bot_lines)
        + f"\n\n🔥 <b>ALL {len(promo_bots)} BOTS COMBO OFFER</b>\n\n"
        + f"📬 <b>Total:</b> {total_users:,} users\n\n"
        + f"<s>₹{combo_original:,}</s>  <b>₹{combo_discounted:,} ONLY!</b> (90% OFF) Limited time offer 🎉\n\n"
        + "⏰ <b>Duration:</b> 24 Hours\n\n"
        + f"📩 <b>Admin:</b> @{html.escape(PROMO_ADMIN_BOT_USERNAME)}"
    )
    keyboard = InlineKeyboardMarkup([
        [InlineKeyboardButton("📅 Book Promotion Slot", callback_data="ad_book_start")],
        [InlineKeyboardButton("📋 My Bookings", callback_data="ad_my_bookings")],
        [InlineKeyboardButton("📩 Contact Admin for Promotion", url=f"https://t.me/{PROMO_ADMIN_BOT_USERNAME}")],
    ])
    return text, keyboard


async def _send_promo_rate_card(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Send the live Telegram Promotion Rate Card on @Videos69_Broadcast_bot."""
    msg = update.effective_message
    if msg is None:
        return
    text, keyboard = await _build_promo_rate_card()
    await msg.reply_text(
        text,
        parse_mode='HTML',
        reply_markup=keyboard,
        disable_web_page_preview=True,
    )


def _get_bot_token(context=None) -> str:
    """Resolve active bot token from handler/job context, falling back to BOT_TOKEN."""
    if context is not None and getattr(context, "bot", None) and getattr(context.bot, "token", None):
        return context.bot.token
    return BOT_TOKEN or ""


def _get_bot_username(context=None) -> str:
    """Resolve active bot @username from handler/job context, falling back to BOT_USERNAME."""
    if context is not None and getattr(context, "bot", None) and getattr(context.bot, "username", None):
        return str(context.bot.username).lstrip("@")
    tok = _get_bot_token(context)
    if _fleet_manager and tok:
        slot = _fleet_manager.get_slot_by_token(tok)
        if slot and (slot.username or slot.hint_username):
            return (slot.username or slot.hint_username).lstrip("@")
    return str(BOT_USERNAME or "").lstrip("@")


def _get_slot_video_config(context=None) -> tuple[object, str, int, int, frozenset, int]:
    """Return (channel_identifier, channel_key, min_id, max_id, catalog_frozenset, fast_threshold)
    for the active bot slot, falling back to module globals if single-bot/unregistered.
    """
    ch_ident: object = CHANNEL_IDENTIFIER
    min_id = MIN_MESSAGE_ID
    max_id = MAX_MESSAGE_ID
    tok = _get_bot_token(context)
    if _fleet_manager and tok:
        slot = _fleet_manager.get_slot_by_token(tok)
        if slot is not None:
            if slot.channel_identifier is not None:
                ch_ident = slot.channel_identifier
            min_id = max(1, int(getattr(slot, "min_message_id", MIN_MESSAGE_ID) or MIN_MESSAGE_ID))
            max_id = max(min_id, int(getattr(slot, "max_message_id", MAX_MESSAGE_ID) or MAX_MESSAGE_ID))

    cached = _CATALOG_CACHE.get((min_id, max_id))
    if cached is None:
        cat = frozenset(range(min_id, max_id + 1))
        cached = (cat, int(len(cat) * 0.8))
        _CATALOG_CACHE[(min_id, max_id)] = cached
    return ch_ident, str(ch_ident), min_id, max_id, cached[0], cached[1]


def _build_http_request() -> HTTPXRequest:
    """Build an isolated HTTPXRequest pool for each bot instance."""
    return HTTPXRequest(
        connection_pool_size=12,
        connect_timeout=15.0,
        read_timeout=15.0,
        write_timeout=15.0,
        pool_timeout=10.0,
    )


async def _init_pending_deletions_table(db):
    """Create pending_deletions table if it doesn't exist and migrate bot_token column."""
    await db.execute("""
        CREATE TABLE IF NOT EXISTS pending_deletions (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            chat_id     INTEGER NOT NULL,
            message_id  INTEGER NOT NULL,
            delete_at   REAL    NOT NULL,  -- Unix timestamp (UTC)
            bot_token   TEXT    NOT NULL DEFAULT ''
        )
    """)
    try:
        await db.execute("ALTER TABLE pending_deletions ADD COLUMN bot_token TEXT NOT NULL DEFAULT ''")
    except Exception:
        pass  # Already migrated
    await db.execute("""
        CREATE INDEX IF NOT EXISTS idx_pending_deletions_chat
            ON pending_deletions(chat_id)
    """)
    await db.execute("""
        CREATE INDEX IF NOT EXISTS idx_pending_deletions_bot
            ON pending_deletions(bot_token)
    """)
    await db.commit()


async def _insert_pending_deletion(chat_id: int, message_id: int, delete_at: float, bot_token: str = ""):
    """Persist a scheduled deletion to the DB scoped to bot_token."""
    try:
        async with aiosqlite.connect("user_states.db") as db:
            await db.execute("PRAGMA journal_mode=WAL")
            await db.execute(
                "INSERT INTO pending_deletions (chat_id, message_id, delete_at, bot_token) VALUES (?, ?, ?, ?)",
                (chat_id, message_id, delete_at, bot_token or "")
            )
            await db.commit()
    except Exception as e:
        print(f"⚠️ [pending_deletions] insert error: {e}")


async def _remove_pending_deletion(chat_id: int, message_id: int, bot_token: str = ""):
    """Remove a deletion record once the message has been deleted."""
    try:
        async with aiosqlite.connect("user_states.db") as db:
            await db.execute("PRAGMA journal_mode=WAL")
            if bot_token:
                await db.execute(
                    "DELETE FROM pending_deletions WHERE chat_id = ? AND message_id = ? AND (bot_token = ? OR bot_token = '')",
                    (chat_id, message_id, bot_token)
                )
            else:
                await db.execute(
                    "DELETE FROM pending_deletions WHERE chat_id = ? AND message_id = ?",
                    (chat_id, message_id)
                )
            await db.commit()
    except Exception as e:
        print(f"⚠️ [pending_deletions] remove error: {e}")


async def _get_all_pending_deletions(bot_token: str = "", include_legacy_empty: bool = True) -> list[tuple]:
    """Return (id, chat_id, message_id, delete_at) rows optionally filtered by bot_token."""
    rows = []
    try:
        async with aiosqlite.connect("user_states.db") as db:
            if bot_token:
                sql = (
                    "SELECT id, chat_id, message_id, delete_at FROM pending_deletions "
                    "WHERE bot_token = ? OR bot_token = ''"
                    if include_legacy_empty
                    else "SELECT id, chat_id, message_id, delete_at FROM pending_deletions WHERE bot_token = ?"
                )
                async with db.execute(sql, (bot_token,)) as cur:
                    rows = await cur.fetchall()
            else:
                async with db.execute(
                    "SELECT id, chat_id, message_id, delete_at FROM pending_deletions"
                ) as cur:
                    rows = await cur.fetchall()
    except Exception as e:
        print(f"⚠️ [pending_deletions] fetch error: {e}")
    return rows


async def _delete_all_pending_deletions_db(bot_token: str = ""):
    """Remove pending_deletions rows (optionally scoped to bot_token)."""
    try:
        async with aiosqlite.connect("user_states.db") as db:
            await db.execute("PRAGMA journal_mode=WAL")
            if bot_token:
                await db.execute("DELETE FROM pending_deletions WHERE bot_token = ? OR bot_token = ''", (bot_token,))
            else:
                await db.execute("DELETE FROM pending_deletions")
            await db.commit()
    except Exception as e:
        print(f"⚠️ [pending_deletions] delete-all error: {e}")

# ── Persistent Video Ratings ─────────────────────────────────────────────────
async def _init_ratings_table(db):
    """Create legacy and channel-scoped video_ratings and user_votes tables."""
    await db.execute("""
        CREATE TABLE IF NOT EXISTS video_ratings (
            message_id INTEGER PRIMARY KEY,
            likes INTEGER NOT NULL DEFAULT 0,
            dislikes INTEGER NOT NULL DEFAULT 0
        )
    """)
    await db.execute("""
        CREATE TABLE IF NOT EXISTS user_votes (
            user_id INTEGER NOT NULL,
            message_id INTEGER NOT NULL,
            vote_type TEXT NOT NULL,
            PRIMARY KEY (user_id, message_id)
        )
    """)
    await db.execute("""
        CREATE TABLE IF NOT EXISTS channel_video_ratings (
            channel_key TEXT NOT NULL,
            message_id INTEGER NOT NULL,
            likes INTEGER NOT NULL DEFAULT 0,
            dislikes INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (channel_key, message_id)
        )
    """)
    await db.execute("""
        CREATE TABLE IF NOT EXISTS channel_user_votes (
            user_id INTEGER NOT NULL,
            channel_key TEXT NOT NULL,
            message_id INTEGER NOT NULL,
            vote_type TEXT NOT NULL,
            PRIMARY KEY (user_id, channel_key, message_id)
        )
    """)
    await db.commit()


def _use_legacy_ratings_table(channel_key: str) -> bool:
    return not channel_key or str(channel_key) == str(CHANNEL_IDENTIFIER)


async def _get_video_rating_buttons(message_id: int, channel_key: str = "") -> list[InlineKeyboardButton]:
    """Returns a list with Like, Percentage, and Dislike buttons."""
    likes = 0
    dislikes = 0
    try:
        async with aiosqlite.connect("user_states.db") as db:
            if _use_legacy_ratings_table(channel_key):
                cur = await db.execute(
                    "SELECT likes, dislikes FROM video_ratings WHERE message_id = ?",
                    (message_id,),
                )
            else:
                cur = await db.execute(
                    "SELECT likes, dislikes FROM channel_video_ratings WHERE channel_key = ? AND message_id = ?",
                    (str(channel_key), message_id),
                )
            async with cur:
                row = await cur.fetchone()
                if row:
                    likes, dislikes = row[0], row[1]
    except Exception as e:
        print(f"⚠️ [ratings] fetch error: {e}")

    total = likes + dislikes
    if total > 0:
        pct = int((likes / total) * 100)
        pct_text = f"{pct}%"
    else:
        pct_text = "0%"

    return [
        InlineKeyboardButton("👍 Like", callback_data=f"vote_like_{message_id}"),
        InlineKeyboardButton(pct_text, callback_data=f"vote_none_{message_id}"),
        InlineKeyboardButton("👎 Dislike", callback_data=f"vote_dislike_{message_id}")
    ]


async def _record_video_vote(
    user_id: int,
    message_id: int,
    vote_type: str,
    channel_key: str = "",
) -> tuple[bool, str]:
    """Records a vote (like or dislike) scoped per channel and returns (changed, message)."""
    try:
        async with aiosqlite.connect("user_states.db") as db:
            await db.execute("PRAGMA journal_mode=WAL")
            legacy = _use_legacy_ratings_table(channel_key)
            ckey = str(channel_key)

            if legacy:
                cur = await db.execute(
                    "SELECT vote_type FROM user_votes WHERE user_id = ? AND message_id = ?",
                    (user_id, message_id),
                )
            else:
                cur = await db.execute(
                    "SELECT vote_type FROM channel_user_votes WHERE user_id = ? AND channel_key = ? AND message_id = ?",
                    (user_id, ckey, message_id),
                )
            async with cur:
                existing = await cur.fetchone()

            if existing:
                old_vote = existing[0]
                if old_vote == vote_type:
                    return False, "You already voted this!"

                if legacy:
                    await db.execute(
                        "UPDATE user_votes SET vote_type = ? WHERE user_id = ? AND message_id = ?",
                        (vote_type, user_id, message_id),
                    )
                    col_sql = (
                        "UPDATE video_ratings SET likes = likes + 1, dislikes = MAX(0, dislikes - 1) WHERE message_id = ?"
                        if vote_type == "like"
                        else "UPDATE video_ratings SET dislikes = dislikes + 1, likes = MAX(0, likes - 1) WHERE message_id = ?"
                    )
                    await db.execute(col_sql, (message_id,))
                else:
                    await db.execute(
                        "UPDATE channel_user_votes SET vote_type = ? WHERE user_id = ? AND channel_key = ? AND message_id = ?",
                        (vote_type, user_id, ckey, message_id),
                    )
                    col_sql = (
                        "UPDATE channel_video_ratings SET likes = likes + 1, dislikes = MAX(0, dislikes - 1) WHERE channel_key = ? AND message_id = ?"
                        if vote_type == "like"
                        else "UPDATE channel_video_ratings SET dislikes = dislikes + 1, likes = MAX(0, likes - 1) WHERE channel_key = ? AND message_id = ?"
                    )
                    await db.execute(col_sql, (ckey, message_id))

                await db.commit()
                return True, "Vote changed!"

            if legacy:
                await db.execute(
                    "INSERT INTO user_votes (user_id, message_id, vote_type) VALUES (?, ?, ?)",
                    (user_id, message_id, vote_type),
                )
                await db.execute(
                    "INSERT OR IGNORE INTO video_ratings (message_id, likes, dislikes) VALUES (?, 0, 0)",
                    (message_id,),
                )
                sql = (
                    "UPDATE video_ratings SET likes = likes + 1 WHERE message_id = ?"
                    if vote_type == "like"
                    else "UPDATE video_ratings SET dislikes = dislikes + 1 WHERE message_id = ?"
                )
                await db.execute(sql, (message_id,))
            else:
                await db.execute(
                    "INSERT INTO channel_user_votes (user_id, channel_key, message_id, vote_type) VALUES (?, ?, ?, ?)",
                    (user_id, ckey, message_id, vote_type),
                )
                await db.execute(
                    "INSERT OR IGNORE INTO channel_video_ratings (channel_key, message_id, likes, dislikes) VALUES (?, ?, 0, 0)",
                    (ckey, message_id),
                )
                sql = (
                    "UPDATE channel_video_ratings SET likes = likes + 1 WHERE channel_key = ? AND message_id = ?"
                    if vote_type == "like"
                    else "UPDATE channel_video_ratings SET dislikes = dislikes + 1 WHERE channel_key = ? AND message_id = ?"
                )
                await db.execute(sql, (ckey, message_id))

            await db.commit()
            return True, "Vote registered!"
    except Exception as e:
        print(f"⚠️ [ratings] Record error: {e}")
        return False, "Database error."


# ── User loading & safe dual-sync (central premium_shared.db + user_states.db) ──
async def _sync_local_and_central_users(local_db):
    """Safely sync users: keeps bot_users in user_states.db intact, and copies any users to central DB."""
    try:
        # 1. Ensure bot_users table exists in local user_states.db (no drop, 100% backward-compatible)
        await local_db.execute("""
            CREATE TABLE IF NOT EXISTS bot_users (
                user_id     INTEGER PRIMARY KEY,
                first_name  TEXT    NOT NULL DEFAULT '',
                username    TEXT,
                joined_date TEXT    NOT NULL DEFAULT (datetime('now')),
                last_seen   TEXT    NOT NULL DEFAULT (datetime('now'))
            )
        """)
        await local_db.commit()

        # 2. Read all existing users from local user_states.db so current users are NEVER lost
        legacy_users = []
        local_db.row_factory = aiosqlite.Row
        async with local_db.execute("SELECT * FROM bot_users") as ucur:
            async for row in ucur:
                u_dict = {
                    "user_id":     row["user_id"],
                    "first_name":  row["first_name"],
                    "username":    row["username"],
                    "joined_date": row["joined_date"],
                    "last_seen":   row["last_seen"],
                }
                _users_cache[row["user_id"]] = u_dict
                legacy_users.append(u_dict)

        # 3. Copy any local users to central DB (shared_users in premium_shared.db)
        if legacy_users:
            await flush_shared_users_batch(legacy_users)
            print(f"✅ Synced {len(legacy_users)} existing users from user_states.db → central premium_shared.db")
    except Exception as e:
        print(f"⚠️ User sync warning: {e}")


async def _load_users_from_db():
    """Load all users from central DB (shared_users in premium_shared.db) into _users_cache."""
    loaded = await load_all_shared_users()
    _users_cache.update(loaded)


async def _migrate_users_json():
    """One-time migration from users.json → central DB (shared_users)."""
    try:
        if not os.path.exists(OLD_USERS_JSON):
            return
        with open(OLD_USERS_JSON, "r", encoding="utf-8") as f:
            data = json.load(f)
        if data:
            await flush_shared_users_batch(data)
            for u in data:
                uid = u.get("user_id")
                if uid:
                    _users_cache[uid] = u
            print(f"✅ Migrated {len(data)} users from users.json → central premium_shared.db")
        os.rename(OLD_USERS_JSON, OLD_USERS_JSON + ".migrated")
    except Exception as e:
        print(f"⚠️ users.json migration error: {e}")


_users_persistent_db = None   # reused connection for local backup flushes

async def _flush_users_to_db():
    """Write dirty users to central DB (premium_shared.db) AND keep local DB safe."""
    global _users_persistent_db
    if not _users_dirty:
        return
    to_save_ids = list(_users_dirty)
    _users_dirty.clear()
    users_to_save = [_users_cache[uid] for uid in to_save_ids if uid in _users_cache]
    if not users_to_save:
        return

    # 1. Primary write to central DB (premium_shared.db)
    try:
        await flush_shared_users_batch(users_to_save)
    except Exception as e:
        _users_dirty.update(to_save_ids)
        print(f"⚠️ Failed to flush users to central DB: {e}")

    # 2. Local fallback write to user_states.db (keeps local copy 100% safe)
    try:
        if _users_persistent_db is None:
            _users_persistent_db = await aiosqlite.connect("user_states.db")
            await _users_persistent_db.execute("PRAGMA journal_mode=WAL")
            await _users_persistent_db.execute("PRAGMA synchronous=NORMAL")
        for u in users_to_save:
            await _users_persistent_db.execute("""
                INSERT INTO bot_users
                    (user_id, first_name, username, joined_date, last_seen)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(user_id) DO UPDATE SET
                    first_name  = excluded.first_name,
                    username    = excluded.username,
                    last_seen   = excluded.last_seen
            """, (u["user_id"], u["first_name"], u["username"],
                  u["joined_date"], u["last_seen"]))
        await _users_persistent_db.commit()
    except Exception:
        pass


# ── Bot-users background flush loop (writes every 30 seconds) ─────────────────
_bot_users_flush_task = None

async def _bot_users_flush_loop():
    """Flush dirty users to central DB (premium_shared.db) every 30 seconds."""
    while True:
        try:
            await asyncio.sleep(30)
            await _flush_users_to_db()
        except asyncio.CancelledError:
            await _flush_users_to_db()   # final forced flush on shutdown
            break
        except Exception as e:
            print(f"⚠️ central users flush error: {e}")


# ── Public functions (same signatures as before) ─────────────────────────────


async def track_user_action_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Zero-load tracker: records user action and updates username in central DB without blocking."""
    user = update.effective_user
    if user and not user.is_bot:
        sync_user_action_fast(
            user.id,
            user.username,
            user.first_name,
            bot_username=_get_bot_username(context),
        )


def add_user_to_file(user_id: int, first_name: str, username=None, bot_username: str | None = None) -> bool:
    """Add or update a user in cache + mark dirty for the flush loop.
    Returns instantly — no I/O, no task creation.
    """
    formatted_uname = f"@{str(username).strip().lstrip('@')}" if username and str(username).strip() else None
    sync_user_action_fast(user_id, formatted_uname, first_name, bot_username=bot_username or "")
    if user_id in _users_cache:
        u = _users_cache[user_id]
        # Only dirty-mark when something actually changed (avoids pointless writes)
        if u["first_name"] != first_name or u.get("username") != formatted_uname:
            u["first_name"] = first_name
            u["username"]   = formatted_uname
            u["last_seen"]  = _now_utc().isoformat()  # reuse cached now
            _users_dirty.add(user_id)
        return False  # Existing user — no task needed

    # New user
    now_iso = _now_utc().isoformat()  # reuse cached now — no extra syscall
    _users_cache[user_id] = {
        "user_id":     user_id,
        "first_name":  first_name,
        "username":    formatted_uname,
        "joined_date": now_iso,
        "last_seen":   now_iso,
    }
    _users_dirty.add(user_id)
    # Only print for genuinely new users (not on every returning user)
    print(f"✅ New user registered: {first_name} (ID: {user_id})")
    return True


def get_all_user_ids() -> list[int]:
    """Return all user IDs instantly from cache (O(1))."""
    return list(_users_cache.keys())


def get_user_count() -> int:
    """Return total user count instantly from cache."""
    return len(_users_cache)


def batch_remove_users(user_ids_to_remove):
    """Remove users from cache and schedule central DB delete."""
    if not user_ids_to_remove:
        return
    remove_set = list(set(user_ids_to_remove))
    for uid in remove_set:
        _users_cache.pop(uid, None)
        _users_dirty.discard(uid)

    try:
        loop = asyncio.get_running_loop()
        loop.create_task(delete_shared_users_batch(remove_set))
    except RuntimeError:
        pass


# ── Membership cache: stores per-(bot_token, user_id) channel status ────────
# Format: {(bot_token, user_id): (r1: bool, r2: bool, r3: bool, expires_at: float)}
_membership_cache: dict[tuple[str, int], tuple[bool, bool, bool, float]] = {}
MEMBERSHIP_CACHE_TTL = 300  # 5 minutes — proactively invalidated by ChatMemberHandler on leave


def _evict_membership_cache(user_id: int, bot_token: str | None = None) -> None:
    """Evict cached membership status for user_id (either for one bot or all bots)."""
    if bot_token is not None:
        _membership_cache.pop((bot_token, user_id), None)
        return
    for key in [k for k in _membership_cache if k[1] == user_id]:
        _membership_cache.pop(key, None)


_resolved_invite_links: dict[int, str] = {}


async def _resolve_channel_invite_link(bot, channel_id: int) -> str:
    """Resolve and cache a channel invite link via Telegram API when omitted from .env."""
    cached = _resolved_invite_links.get(channel_id)
    if cached:
        return cached
    if bot is None:
        return ""

    link = ""
    try:
        if hasattr(bot, "get_chat"):
            chat = await bot.get_chat(chat_id=channel_id)
            invite = str(getattr(chat, "invite_link", "") or "").strip()
            uname = str(getattr(chat, "username", "") or "").strip().lstrip("@")
            if invite:
                link = invite
            elif uname:
                link = f"https://t.me/{uname}"
    except Exception as e:
        print(f"⚠️ Could not fetch chat info for channel {channel_id}: {e}")

    if not link and hasattr(bot, "create_chat_invite_link"):
        try:
            created = await bot.create_chat_invite_link(chat_id=channel_id)
            link = str(getattr(created, "invite_link", "") or "").strip()
        except Exception as e:
            print(f"⚠️ Could not create invite link for channel {channel_id}: {e}")

    if link:
        _resolved_invite_links[channel_id] = link
        print(f"🔗 Auto-resolved invite link for channel {channel_id}")
    return link


def _build_join_keyboard(r1: bool, r2: bool, r3: bool = True) -> InlineKeyboardMarkup:
    """Build a join keyboard showing ONLY configured channels the user hasn't joined yet."""
    _load_mandatory_channels_from_env_file()
    link1 = MANDATORY_CHANNEL_LINK or (_resolved_invite_links.get(MANDATORY_CHANNEL, "") if MANDATORY_CHANNEL is not None else "")
    link2 = MANDATORY_CHANNEL_2_LINK or (_resolved_invite_links.get(MANDATORY_CHANNEL_2, "") if MANDATORY_CHANNEL_2 is not None else "")
    link3 = MANDATORY_CHANNEL_3_LINK or (_resolved_invite_links.get(MANDATORY_CHANNEL_3, "") if MANDATORY_CHANNEL_3 is not None else "")
    buttons = []
    if not r1 and MANDATORY_CHANNEL is not None and link1:
        buttons.append([InlineKeyboardButton("📢 Join Channel 1", url=link1)])
    if not r2 and MANDATORY_CHANNEL_2 is not None and link2:
        buttons.append([InlineKeyboardButton("📢 Join Channel 2", url=link2)])
    if not r3 and MANDATORY_CHANNEL_3 is not None and link3:
        buttons.append([InlineKeyboardButton("📢 Join Channel 3", url=link3)])
    buttons.append([InlineKeyboardButton("🔄 I've Joined — Verify", callback_data='check_membership')])
    return InlineKeyboardMarkup(buttons)


async def _ensure_missing_channel_links(bot, r1: bool, r2: bool, r3: bool) -> None:
    """Resolve and cache invite links for unjoined channels whose .env link is empty."""
    for joined, cid, explicit_link in (
        (r1, MANDATORY_CHANNEL, MANDATORY_CHANNEL_LINK),
        (r2, MANDATORY_CHANNEL_2, MANDATORY_CHANNEL_2_LINK),
        (r3, MANDATORY_CHANNEL_3, MANDATORY_CHANNEL_3_LINK),
    ):
        if not joined and cid is not None and not explicit_link and cid not in _resolved_invite_links:
            await _resolve_channel_invite_link(bot, cid)


async def check_channel_membership(context: ContextTypes.DEFAULT_TYPE, user_id: int) -> tuple[bool, bool, bool, bool]:
    """Check if user is a member of ALL mandatory channels.
    Returns (all_joined, joined_ch1, joined_ch2, joined_ch3).
    All checks run in parallel. Result cached for 30 seconds.

    IMPORTANT: The bot MUST be an admin in all mandatory channels.
    Without admin rights, get_chat_member will fail and return False (fail-closed).
    """
    now = _time.monotonic()
    _load_mandatory_channels_from_env_file()
    tok = _get_bot_token(context)
    cache_key = (tok, user_id)

    # Return cached result if still fresh
    cached = _membership_cache.get(cache_key)
    if cached is not None:
        r1, r2, r3, expires_at = cached
        if now < expires_at:
            await _ensure_missing_channel_links(context.bot, r1, r2, r3)
            return r1 and r2 and r3, r1, r2, r3

    # Evict stale entries if cache grows too large
    if len(_membership_cache) > 50000:
        cutoff = now - MEMBERSHIP_CACHE_TTL
        stale = [k for k, (_, __, ___, exp) in _membership_cache.items() if exp < cutoff]
        for k in stale:
            del _membership_cache[k]

    async def _check_one(channel_id) -> bool:
        """Fail-CLOSED for configured channels; returns True if channel_id is None.
        Bot MUST be admin in each configured channel for this to work.
        """
        if channel_id is None:
            return True
        try:
            member = await context.bot.get_chat_member(chat_id=channel_id, user_id=user_id)
            result = member.status not in ('left', 'kicked', 'banned')
            print(f"🔍 Membership check: user={user_id} channel={channel_id} status='{member.status}' → {'✅ member' if result else '❌ not member'}")
            return result
        except Exception as e:
            err = str(e).lower()
            # Log a clear warning if the bot is not admin (most common misconfiguration)
            if any(kw in err for kw in ('forbidden', 'not enough rights', 'not a member',
                                        'have no rights', 'bot was kicked', 'chat not found')):
                print(f"⚠️  ADMIN REQUIRED: Bot is not admin in channel {channel_id}. "
                      f"Add the bot as admin to enforce membership! Error: {e}")
            else:
                print(f"⚠️  Membership check error for channel {channel_id}: {e}")
            return False   # FAIL CLOSED — block user when check fails

    r1, r2, r3 = await asyncio.gather(
        _check_one(MANDATORY_CHANNEL),
        _check_one(MANDATORY_CHANNEL_2),
        _check_one(MANDATORY_CHANNEL_3),
    )
    await _ensure_missing_channel_links(context.bot, r1, r2, r3)
    _membership_cache[cache_key] = (r1, r2, r3, now + MEMBERSHIP_CACHE_TTL)
    return r1 and r2 and r3, r1, r2, r3


# Use ReplyKeyboardRemove to clear the old cached keyboards
_REMOVE_KEYBOARD = ReplyKeyboardRemove()


async def load_videos_from_channel(
    application: Application,
    channel_identifier: object = None,
    slot_num: int | None = None,
    max_message_id: int | None = None,
):
    """Verify bot access to its configured source channel on startup."""
    ch_ident = channel_identifier if channel_identifier is not None else CHANNEL_IDENTIFIER
    max_id = max_message_id if max_message_id is not None else MAX_MESSAGE_ID
    prefix = f"[Bot #{slot_num}] " if slot_num is not None else ""
    try:
        chat = await application.bot.get_chat(ch_ident)
        print(f"✅ {prefix}Connected to channel: {chat.title} (ID: {chat.id}, max_msg_id={max_id})")
    except Exception as e:
        print(f"❌ {prefix}Error connecting to channel {ch_ident}: {e}")
        print(f"⚠️ {prefix}Make sure the bot is an admin in channel {ch_ident}.")


def _get_user_channel_sets(user_id: int, channel_key: str = "") -> tuple[set[int], set[int]]:
    """Return (seen_set, failed_set) for a user, isolated per channel."""
    if user_id not in user_states:
        init_user_state(user_id)
    state = user_states[user_id]
    if not channel_key or str(channel_key) == str(CHANNEL_IDENTIFIER):
        return state.setdefault('seen_videos', set()), state.setdefault('failed_message_ids', set())
    ckey = str(channel_key)
    seen_map = state.setdefault('seen_by_channel', {})
    failed_map = state.setdefault('failed_by_channel', {})
    return seen_map.setdefault(ckey, set()), failed_map.setdefault(ckey, set())


def get_random_video(
    user_id: int,
    channel_key: str = "",
    min_msg_id: int | None = None,
    max_msg_id: int | None = None,
    all_video_ids: frozenset | None = None,
    fast_threshold: int | None = None,
) -> int:
    """Return a random unseen video message ID for the user in the specified channel."""
    seen, failed = _get_user_channel_sets(user_id, channel_key=channel_key)
    min_id = min_msg_id if min_msg_id is not None else MIN_MESSAGE_ID
    max_id = max_msg_id if max_msg_id is not None else MAX_MESSAGE_ID
    if max_id < min_id:
        max_id = min_id
    all_ids = all_video_ids if all_video_ids is not None else _ALL_VIDEO_IDS
    thresh = fast_threshold if fast_threshold is not None else _FAST_PATH_THRESHOLD
    seen_count = len(seen)

    # ── FAST PATH: probabilistic sampling ──────────────────────────────────
    if seen_count < thresh:
        for _ in range(50):
            vid = random.randrange(min_id, max_id + 1)
            if vid not in seen and vid not in failed:
                return vid

    # ── SLOW PATH: exact set difference (only when near end of catalog) ───
    unseen = all_ids - seen - failed
    if not unseen:
        seen.clear()
        unseen = all_ids - failed
        if not unseen:
            failed.clear()
            unseen = all_ids

    return random.choice(list(unseen))


def mark_video_as_seen(user_id: int, video_id: int, channel_key: str = ""):
    """Mark a video as seen. seen set is O(1)."""
    seen, _ = _get_user_channel_sets(user_id, channel_key=channel_key)
    seen.add(video_id)
    save_user_states(user_states, _hint_uid=user_id)


def init_user_state(user_id):
    """Initialize user state with default values if not present."""
    if user_id not in user_states:
        init_user_state_data(user_id, user_states)


def check_and_reset_daily_limit(user_id: int) -> bool:
    """Reset daily watch/download metric counters at midnight IST."""
    if user_id not in user_states:
        init_user_state(user_id)
    user_state = user_states[user_id]
    now = _now_utc()
    now_ist = now + _IST_OFFSET
    current_day_start_ist = now_ist.replace(hour=0, minute=0, second=0, microsecond=0)
    current_day_start = current_day_start_ist - _IST_OFFSET
    if current_day_start > user_state['last_reset']:
        user_state['hourly_count'] = 0
        user_state['downloaded_count'] = 0
        user_state['last_reset'] = current_day_start
        save_user_states(user_states, _hint_uid=user_id)
        return True
    return False


def increment_video_count(user_id: int):
    """Increment user's daily video count."""
    if user_id not in user_states:
        init_user_state(user_id)
    user_states[user_id]['hourly_count'] += 1
    save_user_states(user_states, _hint_uid=user_id)


def utc_to_ist(utc_time: datetime) -> datetime:
    """Convert UTC datetime to IST. Uses module-level _IST_OFFSET constant."""
    return utc_time + _IST_OFFSET


# ── Persistent aiohttp session (created once, reused for all HTTP requests) ──────
# Sized for concurrent multi-bot fleet polling + outbound API requests
_http_session: aiohttp.ClientSession | None = None


async def _get_http_session() -> aiohttp.ClientSession:
    """Return the shared aiohttp session, creating it if needed."""
    global _http_session
    if _http_session is None or _http_session.closed:
        connector = aiohttp.TCPConnector(limit=32, limit_per_host=16, ttl_dns_cache=300)
        _http_session = aiohttp.ClientSession(connector=connector)
    return _http_session


async def delete_messages(context: ContextTypes.DEFAULT_TYPE):
    """Delete messages after 20 minutes and remove from persistent registry."""
    job_data = context.job.data
    chat_id = job_data['chat_id']
    message_ids = job_data['message_ids']
    bot_tok = job_data.get('bot_token') or _get_bot_token(context)
    
    # Delete the video and warning messages
    for message_id in message_ids:
        try:
            await context.bot.delete_message(chat_id=chat_id, message_id=message_id)
        except Exception:
            pass  # Silently ignore — message may already be deleted
        # Remove from the persistent pending-deletions registry
        await _remove_pending_deletion(chat_id, message_id, bot_token=bot_tok)
    
    # No notification message - keep the chat clean!


async def rate_limited_send_video(update: Update, context: ContextTypes.DEFAULT_TYPE, 
                                   chat_id=None, user_id=None):
    """Rate-limited wrapper for send_random_video to prevent overload"""
    async with request_semaphore:
        try:
            await send_random_video(update, context, chat_id, user_id)
        except Exception:
            # Send user-friendly error message
            try:
                await context.bot.send_message(
                    chat_id=chat_id or update.effective_chat.id,
                    text="⚠️ **Server is busy**\n\n"
                         "Please try again in a moment. We're experiencing high traffic."
                )
            except:
                pass  # Silently fail if we can't even send error message


async def send_random_video(update: Update, context: ContextTypes.DEFAULT_TYPE, chat_id=None, user_id=None):
    """Send a random video to the user"""
    if _is_broadcast_only_bot(context):
        return
    if chat_id is None:
        chat_id = update.effective_chat.id
    if user_id is None:
        user_id = update.effective_user.id
    
    try:
        # FIRST: Check if user is still a member of the mandatory channels
        all_joined, r1, r2, r3 = await check_channel_membership(context, user_id)

        if not all_joined:
            missing = ([] if r1 else ['Channel 1']) + ([] if r2 else ['Channel 2']) + ([] if r3 else ['Channel 3'])
            missing_str = ' and '.join(missing)
            await context.bot.send_message(
                chat_id=chat_id,
                text=f"🔒 **You need to join {missing_str}!**\n\n"
                     f"Please join the required channel(s) below, then click Verify.\n\n"
                     f"After joining, you can watch videos! 🎬",
                parse_mode='Markdown',
                reply_markup=_build_join_keyboard(r1, r2, r3)
            )
            return
        
        tok = _get_bot_token(context)
        ch_ident, ch_key, min_id, max_id, all_ids, fast_thresh = _get_slot_video_config(context)
        check_and_reset_daily_limit(user_id)

        # Try to find a valid video (try up to 10 random message IDs)
        max_attempts = 10
        video_sent = False
        message_id = None  # guard: prevents NameError if get_random_video() raises on attempt 0

        for attempt in range(max_attempts):
            try:
                message_id = get_random_video(
                    user_id,
                    channel_key=ch_key,
                    min_msg_id=min_id,
                    max_msg_id=max_id,
                    all_video_ids=all_ids,
                    fast_threshold=fast_thresh,
                )

                downloaded_count = await get_synced_download_count(user_id)
                remaining_dl = max(0, DAILY_DOWNLOAD_LIMIT - downloaded_count)

                if remaining_dl > 0:
                    caption_text = (
                        "👆 Enjoy the video!\n\n"
                        f"📥 Downloads remaining today: {remaining_dl}/{DAILY_DOWNLOAD_LIMIT}\n"
                        "🕛 Resets daily at 12:00 AM (midnight IST)\n"
                        "⚠️ This video will be deleted after 20 minutes."
                    )
                else:
                    caption_text = (
                        "👆 Enjoy the video!\n\n"
                        f"🔒 Daily download limit reached ({DAILY_DOWNLOAD_LIMIT}/{DAILY_DOWNLOAD_LIMIT}).\n"
                        "🕛 Resets at 12:00 AM night (midnight IST) • Watching stays unlimited!\n"
                        "⚠️ This video will be deleted after 20 minutes."
                    )

                # Build inline keyboard (unlimited watching: rating + download if quota left + next)
                keyboard = [await _get_video_rating_buttons(message_id, channel_key=ch_key)]
                if remaining_dl > 0:
                    keyboard.append([
                        InlineKeyboardButton(f"📥 Download ({remaining_dl} left)", callback_data=f"download_{message_id}")
                    ])
                keyboard.append([InlineKeyboardButton("▶️ Next", callback_data='next_video')])
                reply_markup = InlineKeyboardMarkup(keyboard)

                # ── SINGLE API CALL: video + caption + buttons in one request ──
                video_msg = await context.bot.copy_message(
                    chat_id=chat_id,
                    from_chat_id=ch_ident,
                    message_id=message_id,
                    caption=caption_text,
                    reply_markup=reply_markup,
                    protect_content=True,
                )

                # Track watch stats cleanly across fleet without blocking users
                new_watched_count = await increment_synced_video_watch(user_id)
                seen_set, _ = _get_user_channel_sets(user_id, channel_key=ch_key)
                seen_set.add(message_id)
                user_states[user_id]['hourly_count'] = new_watched_count
                save_user_states(user_states, _hint_uid=user_id)  # single flush

                # Schedule deletion — only one message now (video+caption are the same msg)
                _delete_at = _now_utc().timestamp() + 1200  # 20 min from now (Unix UTC)
                context.job_queue.run_once(
                    delete_messages,
                    when=1200,  # 20 minutes
                    data={'chat_id': chat_id, 'message_ids': [video_msg.message_id], 'bot_token': tok},
                    name=f"delete_{chat_id}_{video_msg.message_id}"
                )
                # Persist so the deletion survives a bot restart
                asyncio.create_task(
                    _insert_pending_deletion(chat_id, video_msg.message_id, _delete_at, bot_token=tok)
                )
                
                video_sent = True
                break  # Success
                
            except Exception:
                # Message ID doesn't exist or isn't a video — mark failed and retry.
                # Guard: message_id may be None if get_random_video() itself raised.
                if message_id is not None:
                    _, failed_ids = _get_user_channel_sets(user_id, channel_key=ch_key)
                    if message_id not in failed_ids:
                        failed_ids.add(message_id)
                        save_user_states(user_states, _hint_uid=user_id)
                continue
        
        # If we couldn't find any valid video after all attempts
        if not video_sent:
            keyboard = [[InlineKeyboardButton("🔄 Try Again", callback_data='next_video')]]
            reply_markup = InlineKeyboardMarkup(keyboard)
            
            await context.bot.send_message(
                chat_id=chat_id,
                text="⚠️ No videos available at the moment.\n\nPlease try again!",
                reply_markup=reply_markup
            )
        
    except Exception as e:
        print(f"❌ Error sending video: {e}")
        keyboard = [[InlineKeyboardButton("🔄 Try Again", callback_data='next_video')]]
        reply_markup = InlineKeyboardMarkup(keyboard)
        
        await context.bot.send_message(
            chat_id=chat_id,
            text="❌ Sorry, there was an error sending the video. Please try again.",
            reply_markup=reply_markup
        )


async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle /start command"""
    user = update.effective_user
    user_id = user.id
    first_name = user.first_name or "there"
    username = user.username
    bot_uname = _get_bot_username(context)

    # Save user & starter username in cache + shared DB immediately
    add_user_to_file(user_id, first_name, username, bot_username=bot_uname)
    await record_user_bot_start(user_id, username, first_name, bot_username=bot_uname)

    # Broadcast-only bot (@Videos69_Broadcast_bot): never serve videos; show live Promotion Rate Card
    if _is_broadcast_only_bot(context):
        await _send_promo_rate_card(update, context)
        return

    # Check if user is a member of the mandatory channels
    all_joined, r1, r2, r3 = await check_channel_membership(context, user_id)

    if not all_joined:
        missing = ([] if r1 else ['Channel 1']) + ([] if r2 else ['Channel 2']) + ([] if r3 else ['Channel 3'])
        missing_str = ' and '.join(missing)
        await update.message.reply_text(
            f"👋 Welcome {first_name}!\n\n"
            f"🔒 To use this bot, please join **{missing_str}** first.\n\n"
            f"Click the button(s) below, then tap Verify. 🎬",
            parse_mode='Markdown',
            reply_markup=_build_join_keyboard(r1, r2, r3)
        )
        return
    
    # Welcome message — 100% free watching + 20 downloads/day reset at 12:00 AM IST
    welcome_message = (
        f"🎬 **Welcome to Videos Bot!** 🎬\n\n"
        f"Hello {first_name}! 👋\n\n"
        f"🆓 Video watching is **100% Free & Unlimited** across all our bots — "
        f"no coins and no ads!\n"
        f"📥 **Free Downloads:** Up to **{DAILY_DOWNLOAD_LIMIT} videos per day** "
        f"(resets daily at **12:00 AM night**)\n\n"
        f"Tap below to start watching! 🍿"
    )

    inline_keyboard = [
        [InlineKeyboardButton("🎬 Get First Video", callback_data='next_video')]
    ]
    await update.message.reply_text(
        welcome_message,
        parse_mode='Markdown',
        reply_markup=InlineKeyboardMarkup(inline_keyboard)
    )


async def admin_botstatus_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Admin /botstatus — show live health status of all running bot slots."""
    if not _is_admin(update.effective_user.id):
        await update.message.reply_text("⛔ You are not authorized to use this command.")
        return

    if not _fleet_manager or not _fleet_manager.slots:
        await update.message.reply_text("ℹ️ Fleet manager is not initialized yet.")
        return

    await update.message.reply_text(
        _fleet_manager.format_status_report(),
        parse_mode='HTML',
        disable_web_page_preview=True,
    )


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle /help command - Direct users to admin bot"""
    if _is_broadcast_only_bot(context):
        await _send_promo_rate_card(update, context)
        return

    user = update.effective_user
    first_name = user.first_name or "there"
    
    help_message = f"""
❓ **Need Help?** ❓

Hello {first_name}! 👋

If you're facing any issues or have questions, you can contact our admin!

📞 **Contact Admin Bot:**
Click the button below to message our admin support bot.

👨‍💼 **Admin Support Available**

Your message will be forwarded to the admin, and they will reply to you directly!
    """
    
    # Create button to admin bot
    keyboard = [[InlineKeyboardButton("💬 Contact Admin", url="https://t.me/videos69Admin_Bot")]]
    reply_markup = InlineKeyboardMarkup(keyboard)
    
    await update.message.reply_text(
        help_message,
        parse_mode='Markdown',
        reply_markup=reply_markup
    )



async def restore_button_callback(context: ContextTypes.DEFAULT_TYPE):
    """Restore the '▶️ Next' button text after the processing cooldown."""
    job = context.job
    data = job.data
    chat_id = data['chat_id']
    message_id = data['message_id']
    original_keyboard = data['original_keyboard']
    
    try:
        await context.bot.edit_message_reply_markup(
            chat_id=chat_id,
            message_id=message_id,
            reply_markup=InlineKeyboardMarkup(original_keyboard)
        )
    except Exception as e:
        if "Message is not modified" not in str(e) and "Message can't be edited" not in str(e):
            print(f"⚠️ Error restoring next_video button: {e}")


async def handle_messages(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle regular messages - Forward to/from admin OR handle menu buttons"""
    # Ignore messages without a user (e.g., channel posts)
    if not update.effective_user:
        return
    
    user_id = update.effective_user.id
    message = update.message

    if _is_broadcast_only_bot(context):
        # Never double-reply to admin text or active ad-booking wizard messages
        if (
            _is_admin(user_id)
            or context.user_data.get("_ad_booking_active")
            or context.user_data.get("_ad_booking_handled_mid") == getattr(message, "message_id", None)
        ):
            return
        await _send_promo_rate_card(update, context)
        return
    if message.text == "\U0001f4ac Contact Us":
            # User clicked "Contact Us" button - show admin bot link
            first_name = update.effective_user.first_name or "there"

            help_message = f"""
\u2753 **Need Help?** \u2753

Hello {first_name}! \U0001f44b

If you're facing any issues or have questions, you can contact our admin!

\U0001f4de **Contact Admin Bot:**
Click the button below to message our admin support bot.

\U0001f468\u200d\U0001f4bc **Admin Support Available**

Your message will be forwarded to the admin, and they will reply to you directly!
            """

            keyboard = [[InlineKeyboardButton("\U0001f4ac Contact Admin", url="https://t.me/videos69Admin_Bot")]]
            reply_markup = InlineKeyboardMarkup(keyboard)

            await message.reply_text(
                help_message,
                parse_mode='Markdown',
                reply_markup=reply_markup
            )


async def button_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle button callbacks"""
    query = update.callback_query
    user_id = query.from_user.id

    if (query.data or "").startswith(("ad_", "admin_delete_bc_")):
        return

    if _is_broadcast_only_bot(context):
        try:
            await query.answer(
                "📢 This bot is for promotions & broadcasts only. Videos are not available here.",
                show_alert=True,
            )
        except Exception:
            pass
        return

    # Answer the query immediately (Telegram requires this within 30s)
    # Skip for next_video — it handles its own answer (cooldown alert)
    if query.data != 'next_video':
        try:
            await query.answer()
        except Exception:
            pass
    
    if query.data == 'check_membership':
        user_id = query.from_user.id
        first_name = query.from_user.first_name or "there"

        # Invalidate cache for this bot so verify always does a fresh API check
        _evict_membership_cache(user_id, bot_token=_get_bot_token(context))
        all_joined, r1, r2, r3 = await check_channel_membership(context, user_id)

        if all_joined:
            # User has joined all — show free unlimited welcome
            keyboard = [[InlineKeyboardButton("🎬 Get First Video", callback_data='next_video')]]
            try:
                await query.message.edit_text(
                    f"✅ **Verified!**\n\n"
                    f"Welcome {first_name}! 👋\n\n"
                    f"You've successfully joined all channels!\n\n"
                    f"🆓 Watch **unlimited videos free** across all bots — "
                    f"no coins and no ads!\n"
                    f"📥 **Free Downloads:** Up to **{DAILY_DOWNLOAD_LIMIT} videos/day** "
                    f"(resets daily at **12:00 AM night**)\n\n"
                    f"Click below to start watching! 🍿",
                    parse_mode='Markdown',
                    reply_markup=InlineKeyboardMarkup(keyboard)
                )
            except Exception as e:
                if "Message is not modified" not in str(e):
                    print(f"⚠️ Error editing message: {e}")
        else:
            # Show only the channel(s) the user hasn't joined yet
            missing = ([] if r1 else ['Channel 1']) + ([] if r2 else ['Channel 2']) + ([] if r3 else ['Channel 3'])
            missing_str = ' and '.join(missing)
            try:
                await query.message.edit_text(
                    f"❌ **Still need to join {missing_str}**\n\n"
                    f"Please join the channel(s) shown below, then tap Verify again. 🔒",
                    parse_mode='Markdown',
                    reply_markup=_build_join_keyboard(r1, r2, r3)
                )
            except Exception as e:
                if "Message is not modified" not in str(e):
                    print(f"⚠️ Error editing message: {e}")
    
    elif query.data == 'ignore':
        # Ignore this callback (used for "Processing..." buttons)
        return
        
    elif query.data == 'next_video':
        user_id = query.from_user.id
        
        # Check if the clicked button is specifically "▶️ Next"
        is_actual_next_button = False
        if query.message and query.message.reply_markup and query.message.reply_markup.inline_keyboard:
            for row in query.message.reply_markup.inline_keyboard:
                for btn in row:
                    if btn.callback_data == 'next_video' and btn.text == "▶️ Next":
                        is_actual_next_button = True
                        break

        # Only apply the cooldown and "Processing..." visual to the actual "▶️ Next" button
        if is_actual_next_button:
            now = _time.monotonic()
            last_served = _next_video_cooldown.get(user_id, 0.0)
            elapsed = now - last_served

            if elapsed < _NEXT_VIDEO_COOLDOWN_SECONDS:
                # Silently ignore clicks within the cooldown
                return

            _next_video_cooldown[user_id] = now

        try:
            await query.answer()
        except Exception:
            pass

        try:
            if is_actual_next_button:
                try:
                    if query.message.reply_markup and query.message.reply_markup.inline_keyboard:
                        original_keyboard = []
                        new_keyboard = []
                        changed = False
                        for row in query.message.reply_markup.inline_keyboard:
                            new_row = []
                            orig_row = []
                            for btn in row:
                                orig_row.append(btn)
                                if btn.callback_data == 'next_video' and btn.text == "▶️ Next":
                                    new_row.append(InlineKeyboardButton("⏳ Processing...", callback_data='ignore'))
                                    changed = True
                                else:
                                    new_row.append(btn)
                            new_keyboard.append(new_row)
                            original_keyboard.append(orig_row)
                        
                        if changed:
                            await query.message.edit_reply_markup(reply_markup=InlineKeyboardMarkup(new_keyboard))
                            # Schedule restoration of the button after cooldown
                            context.job_queue.run_once(
                                restore_button_callback,
                                when=_NEXT_VIDEO_COOLDOWN_SECONDS,
                                data={
                                    'chat_id': query.message.chat_id,
                                    'message_id': query.message.message_id,
                                    'original_keyboard': original_keyboard
                                },
                                name=f"restore_btn_{query.message.chat_id}_{query.message.message_id}"
                            )
                except Exception as e:
                    if "Message is not modified" not in str(e) and "Message can't be edited" not in str(e):
                        print(f"⚠️ Error updating next_video button: {e}")

            await rate_limited_send_video(
                update,
                context,
                chat_id=query.message.chat_id,
                user_id=user_id
            )
        except Exception:
            if is_actual_next_button:
                _next_video_cooldown.pop(user_id, None)
            raise
    
    elif query.data in ('unlock_premium', 'watch_ad', 'how_to_open') or query.data.startswith(('stars_plan_', 'stars_cancel_')):
        # Legacy buttons in old chat messages — redirect seamlessly to free unlimited watching
        if query.data.startswith('stars_cancel_'):
            try:
                await query.message.delete()
            except Exception:
                pass
            return
        keyboard = [[InlineKeyboardButton("🎬 Get Video", callback_data='next_video')]]
        await context.bot.send_message(
            chat_id=query.message.chat_id,
            text=(
                "🎉 **All Bots Are Now 100% Free & Unlimited!**\n\n"
                "No ads, no Telegram Stars, and no daily limits — tap below to watch right away! 🍿"
            ),
            parse_mode='Markdown',
            reply_markup=InlineKeyboardMarkup(keyboard)
        )

    elif query.data.startswith('download_'):
        # User clicked Download button — enforce shared 20/day download limit (resets 12:00 AM IST)
        try:
            message_id = int(query.data.split('_')[1])
            user_id = query.from_user.id
            tok = _get_bot_token(context)
            ch_ident, ch_key, _, _, _, _ = _get_slot_video_config(context)

            async with _get_download_lock(user_id):
                downloaded_count = await get_synced_download_count(user_id)
                if downloaded_count >= DAILY_DOWNLOAD_LIMIT:
                    now = _now_utc()
                    now_ist = now + _IST_OFFSET
                    next_reset_ist = (now_ist + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
                    rem_secs = max(0, int(((next_reset_ist - _IST_OFFSET) - now).total_seconds()))
                    hrs = rem_secs // 3600
                    mins = (rem_secs % 3600) // 60
                    reset_str = f"{hrs} hour(s) and {mins} minute(s)" if hrs > 0 else f"{mins} minute(s)"

                    await context.bot.send_message(
                        chat_id=query.message.chat_id,
                        text=(
                            f"🔒 **Daily Download Limit Reached!** ({DAILY_DOWNLOAD_LIMIT}/{DAILY_DOWNLOAD_LIMIT})\n\n"
                            f"You've already downloaded **{DAILY_DOWNLOAD_LIMIT} videos** today across our bots.\n"
                            f"🕛 Your limit will reset at **12:00 AM night** (in **{reset_str}**).\n\n"
                            "🎬 You can continue watching unlimited videos!"
                        ),
                        parse_mode='Markdown'
                    )
                    try:
                        no_dl_kb = InlineKeyboardMarkup([
                            await _get_video_rating_buttons(message_id, channel_key=ch_key),
                            [InlineKeyboardButton("▶️ Next", callback_data='next_video')],
                        ])
                        await query.message.edit_caption(
                            caption=(
                                "👆 Enjoy the video!\n\n"
                                f"🔒 Daily download limit reached ({DAILY_DOWNLOAD_LIMIT}/{DAILY_DOWNLOAD_LIMIT}).\n"
                                "🕛 Resets at 12:00 AM night (midnight IST)\n"
                                "⚠️ This video will be deleted after 20 minutes."
                            ),
                            reply_markup=no_dl_kb,
                        )
                    except Exception:
                        pass
                    return

                try:
                    download_msg = await context.bot.copy_message(
                        chat_id=query.message.chat_id,
                        from_chat_id=ch_ident,
                        message_id=message_id,
                        protect_content=False
                    )

                    new_shared_count = await increment_synced_download(user_id)
                    if user_id in user_states:
                        user_states[user_id]['downloaded_count'] = new_shared_count
                        save_user_states(user_states, _hint_uid=user_id)

                    remaining_dl = max(0, DAILY_DOWNLOAD_LIMIT - new_shared_count)
                    keyboard = [await _get_video_rating_buttons(message_id, channel_key=ch_key)]
                    if remaining_dl > 0:
                        keyboard.append([
                            InlineKeyboardButton(f"📥 Download ({remaining_dl} left)", callback_data=f"download_{message_id}")
                        ])
                    keyboard.append([InlineKeyboardButton("▶️ Next", callback_data='next_video')])

                    if remaining_dl > 0:
                        new_text = (
                            "👆 Enjoy the video!\n\n"
                            "✅ Downloadable copy sent above!\n"
                            f"📥 Downloads remaining today: {remaining_dl}/{DAILY_DOWNLOAD_LIMIT}\n"
                            "⚠️ This video will be deleted after 20 minutes."
                        )
                    else:
                        new_text = (
                            "👆 Enjoy the video!\n\n"
                            "✅ Downloadable copy sent above!\n"
                            f"🔒 Daily download limit reached ({DAILY_DOWNLOAD_LIMIT}/{DAILY_DOWNLOAD_LIMIT}) — resets at 12:00 AM night.\n"
                            "⚠️ This video will be deleted after 20 minutes."
                        )

                    try:
                        await query.message.edit_caption(
                            caption=new_text,
                            reply_markup=InlineKeyboardMarkup(keyboard)
                        )
                    except Exception as e:
                        if "Message is not modified" not in str(e):
                            print(f"⚠️ Error updating caption: {e}")

                    _dl_delete_at = _now_utc().timestamp() + 1200  # 20 min from now
                    context.job_queue.run_once(
                        delete_messages,
                        when=1200,
                        data={'chat_id': query.message.chat_id, 'message_ids': [download_msg.message_id], 'bot_token': tok},
                        name=f"delete_download_{query.message.chat_id}_{download_msg.message_id}"
                    )
                    asyncio.create_task(
                        _insert_pending_deletion(
                            query.message.chat_id, download_msg.message_id, _dl_delete_at, bot_token=tok
                        )
                    )

                except Exception as e:
                    print(f"❌ Error sending downloadable video: {e}")
                    await context.bot.send_message(
                        chat_id=query.message.chat_id,
                        text="❌ **Error!**\n\nCould not send downloadable copy. The video may no longer be available."
                    )

        except Exception as e:
            print(f"❌ Error processing download request: {e}")
            await context.bot.send_message(
                chat_id=query.message.chat_id,
                text="❌ **Error!**\n\nCould not process download request. Please try again."
            )


    elif query.data.startswith('vote_'):
        # Format: vote_like_{message_id} or vote_dislike_{message_id} or vote_none_{message_id}
        parts = query.data.split('_')
        if len(parts) >= 3:
            vote_type = parts[1]  # 'like', 'dislike', or 'none'

            if vote_type == 'none':
                try:
                    await context.bot.answer_callback_query(callback_query_id=query.id, text="Likes Percentage")
                except Exception:
                    pass
                return

            try:
                message_id = int(parts[2])
                user_id = query.from_user.id
                _, ch_key, _, _, _, _ = _get_slot_video_config(context)

                changed, msg = await _record_video_vote(user_id, message_id, vote_type, channel_key=ch_key)

                if changed:
                    # Optional: Popup toast instead of message box (show_alert=False)
                    await context.bot.answer_callback_query(callback_query_id=query.id, text=msg)

                    # Update the keyboard with new percentages
                    try:
                        old_markup = query.message.reply_markup.inline_keyboard
                        # old_markup is a list of rows, we just overwrite the first row.
                        new_markup = list(old_markup)
                        new_markup[0] = await _get_video_rating_buttons(message_id, channel_key=ch_key)

                        await query.message.edit_reply_markup(
                            reply_markup=InlineKeyboardMarkup(new_markup)
                        )
                    except Exception as e:
                        if "Message is not modified" not in str(e):
                            print(f"⚠️ Error updating vote keyboard: {e}")
                else:
                    await context.bot.answer_callback_query(callback_query_id=query.id, text=msg)

            except Exception as e:
                print(f"⚠️ Error processing vote: {e}")
                await context.bot.answer_callback_query(callback_query_id=query.id, text="Error. Please try again.")


async def _startup_pending_deletion_cleanup(application: Application, is_primary: bool = True):
    """On restart: delete overdue messages in background; reschedule still-pending ones for this bot."""
    try:
        app_tok = application.bot.token
        now_ts = _now_utc().timestamp()

        # 1. Purge ancient records older than 48 hours directly in DB (primary bot only)
        if is_primary:
            cutoff_48h = now_ts - (48 * 3600)
            try:
                async with aiosqlite.connect("user_states.db") as db:
                    await db.execute("PRAGMA journal_mode=WAL")
                    await db.execute("DELETE FROM pending_deletions WHERE delete_at < ?", (cutoff_48h,))
                    await db.commit()
            except Exception as e:
                logger.warning("[pending_deletions] Purge >48h error: %s", e)

        rows = await _get_all_pending_deletions(bot_token=app_tok, include_legacy_empty=is_primary)
        if not rows:
            return

        rescheduled = 0
        deleted_now = 0
        errors = 0
        deleted_ids = []

        # Process at most 100 overdue messages to avoid Telegram rate limits
        for (row_id, chat_id, message_id, delete_at) in rows:
            remaining = delete_at - now_ts
            if remaining <= 0:
                if deleted_now < 100:
                    try:
                        await application.bot.delete_message(chat_id=chat_id, message_id=message_id)
                        deleted_now += 1
                        await asyncio.sleep(0.05)  # Telegram rate limit compliance
                    except Exception:
                        errors += 1
                deleted_ids.append(row_id)
            else:
                # Still within window — reschedule
                application.job_queue.run_once(
                    delete_messages,
                    when=remaining,
                    data={'chat_id': chat_id, 'message_ids': [message_id], 'bot_token': app_tok},
                    name=f"delete_{chat_id}_{message_id}"
                )
                rescheduled += 1

        # Batch delete processed records from DB
        if deleted_ids:
            try:
                async with aiosqlite.connect("user_states.db") as db:
                    await db.execute("PRAGMA journal_mode=WAL")
                    placeholders = ",".join("?" for _ in deleted_ids)
                    await db.execute(f"DELETE FROM pending_deletions WHERE id IN ({placeholders})", deleted_ids)
                    await db.commit()
            except Exception as e:
                logger.warning("[pending_deletions] Batch remove error: %s", e)

        logger.info("🧹 [@%s] Startup cleanup: %d deleted, %d rescheduled, %d purged",
                    application.bot.username or "bot",
                    deleted_now, rescheduled, errors + (len(deleted_ids) - deleted_now))
    except Exception as e:
        logger.error("⚠️ Startup deletion cleanup error: %s", e)


async def _init_shared_runtime():
    """Initialize shared SQLite DBs, caches, and background flush loops once."""
    await init_db()
    start_flush_loop()
    await init_premium_sync()
    await init_ad_booking_db()

    async with aiosqlite.connect("user_states.db") as db:
        await db.execute("PRAGMA journal_mode=WAL")
        await _init_pending_deletions_table(db)
        await _init_ratings_table(db)
        await _sync_local_and_central_users(db)

    await _load_users_from_db()

    if not _users_cache and os.path.exists(OLD_USERS_JSON):
        await _migrate_users_json()

    print(f"👥 {len(_users_cache)} registered users loaded (central DB + local DB verified)")

    global _bot_users_flush_task
    _bot_users_flush_task = asyncio.create_task(
        _bot_users_flush_loop(), name="bot_users_flush"
    )


async def post_init(application: Application):
    """Single-bot initialization hook (preserved for single-app compatibility)."""
    await _init_shared_runtime()
    if application and getattr(application, "bot", None):
        uname = (application.bot.username or BOT_USERNAME or "").lstrip("@")
        if application.bot.token:
            await register_bot_token(application.bot.token, uname)
        await load_videos_from_channel(application)
        asyncio.create_task(
            _startup_pending_deletion_cleanup(application, is_primary=True),
            name="startup_pending_deletion_cleanup",
        )


async def post_shutdown(application: Application | None = None):
    """Clean shutdown: flush all dirty writes and close all DB/HTTP connections."""
    # Cancel both flush loops (each catches CancelledError and does final flush)
    stop_flush_loop()              # user_states flush loop
    if _bot_users_flush_task and not _bot_users_flush_task.done():
        _bot_users_flush_task.cancel()
    if _ad_scheduler_task and not _ad_scheduler_task.done():
        _ad_scheduler_task.cancel()
    await asyncio.sleep(0.5)       # give both loops time to complete final flush
    await close_persistent_db()   # close user_states SQLite connection
    global _http_session, _users_persistent_db
    if _users_persistent_db:
        try:
            await _users_persistent_db.close()
        except Exception:
            pass
        _users_persistent_db = None
    if _http_session and not _http_session.closed:
        await _http_session.close()
        _http_session = None
    print("✅ Shutdown complete — all data flushed, connections closed")


async def handle_chat_member_update(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Real-time membership enforcement via Telegram chat_member updates.

    When a user leaves or is kicked from a mandatory channel, Telegram pushes
    this event immediately. We evict their _membership_cache entry so the next
    video request triggers a fresh API check and blocks them instantly.
    """
    if _is_broadcast_only_bot(context):
        return
    chat_member = update.chat_member
    if not chat_member:
        return

    _load_mandatory_channels_from_env_file()
    # Only care about configured mandatory channels
    chat_id = chat_member.chat.id
    active_mandatory = tuple(
        cid for cid in (MANDATORY_CHANNEL, MANDATORY_CHANNEL_2, MANDATORY_CHANNEL_3) if cid is not None
    )
    if not active_mandatory or chat_id not in active_mandatory:
        return

    user_id    = chat_member.new_chat_member.user.id
    new_status = chat_member.new_chat_member.status

    # User left or was kicked — drop cache entries across all running bots immediately
    if new_status in ('left', 'kicked', 'banned'):
        _evict_membership_cache(user_id)
        if MANDATORY_CHANNEL is not None and chat_id == MANDATORY_CHANNEL:
            ch_name = "Channel 1"
        elif MANDATORY_CHANNEL_2 is not None and chat_id == MANDATORY_CHANNEL_2:
            ch_name = "Channel 2"
        else:
            ch_name = "Channel 3"
        print(f"🔔 User {user_id} left {ch_name} — cache evicted, will be blocked on next request")


# ──────────────────────────────────────────────────────────────
# ADMIN PANEL  (@Deep12048 only)
# ──────────────────────────────────────────────────────────────

def _is_admin(user_id: int) -> bool:
    """Return True if user_id belongs to the bot admin."""
    return user_id == ADMIN_USER_ID


def _get_today_stats() -> dict:
    """Compute live stats from in-memory user_states. Zero I/O."""
    now = _now_utc()
    now_ist = now + _IST_OFFSET
    today_midnight_ist = now_ist.replace(hour=0, minute=0, second=0, microsecond=0)
    today_midnight_utc = today_midnight_ist - _IST_OFFSET

    total_users        = len(_users_cache)
    active_today       = 0
    total_videos_today = 0

    for uid, state in user_states.items():
        last_reset = state.get('last_reset')
        count      = state.get('hourly_count', 0)
        if last_reset and last_reset >= today_midnight_utc and count > 0:
            active_today += 1
            total_videos_today += count

    return {
        'total_users':        total_users,
        'active_today':       active_today,
        'total_videos_today': total_videos_today,
    }


async def admin_stats_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Admin-only: /stats — show today’s live stats.
    Cooldown-protected: only 1 response per 5-second window, so pressing
    /stats many times rapidly results in exactly 1 message, not many.
    """
    if not _is_admin(update.effective_user.id):
        await update.message.reply_text("⛔ You are not authorized to use this command.")
        return

    # ── Cooldown: drop all duplicate calls within 5 seconds ──
    global _stats_last_ts
    async with _stats_lock:
        now_ts = _time.monotonic()
        if now_ts - _stats_last_ts < _STATS_COOLDOWN:
            return  # silently drop — a response was already sent moments ago
        _stats_last_ts = now_ts  # claim this 5-second window

    s = _get_today_stats()
    now_ist = (_now_utc() + _IST_OFFSET).strftime('%d %b %Y  %I:%M %p')
    sep = "━" * 28

    text = (
        f"📊 *Admin Stats — Live*\n"
        f"⏰ As of: `{now_ist} IST`\n"
        f"{sep}\n\n"
        f"👥 *Total registered users:* `{s['total_users']}`\n\n"
        f"📅 *Today\u2019s Activity*\n"
        f"  ▶️  Active users (watched video): `{s['active_today']}`\n"
        f"  🎬 Videos watched today: `{s['total_videos_today']}`\n"
        f"  🆓 Access Mode: `Free ({DAILY_DOWNLOAD_LIMIT} downloads/day, resets 12:00 AM IST)`\n"
    )
    await update.message.reply_text(text, parse_mode='Markdown')


async def admin_clean_videos_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Admin-only: /cleanvideos — delete OVERDUE pending video messages for all users.

    Only deletes messages whose 20-minute window has already expired (i.e. the
    bot was restarted and those timers were lost).  Videos that are still within
    their active 20-minute window are left alone — their scheduled jobs handle them.

    Use this after a bot restart to clean up pre-restart stuck videos.
    """
    if not _is_admin(update.effective_user.id):
        await update.message.reply_text("⛔ You are not authorized to use this command.")
        return

    status_msg = await update.message.reply_text(
        "🧹 *Cleaning overdue video messages…*\n\n"
        "Deleting only pre-restart videos (overdue ones)…",
        parse_mode='Markdown'
    )

    tok = _get_bot_token(context)
    rows = await _get_all_pending_deletions(bot_token=tok, include_legacy_empty=(tok == _primary_bot_token or not _primary_bot_token))
    if not rows:
        await status_msg.edit_text(
            "✅ *Nothing to clean!*\n\n"
            "No pending video deletions found in the database.",
            parse_mode='Markdown'
        )
        return

    now_ts = _now_utc().timestamp()
    deleted = 0
    already_gone = 0
    skipped_fresh = 0

    for (row_id, chat_id, message_id, delete_at) in rows:
        remaining = delete_at - now_ts
        if remaining > 0:
            # Still within the 20-min window — user is actively watching this
            # Don't touch it; the scheduled job will delete it normally
            skipped_fresh += 1
            continue

        # Overdue — 20-min window has passed, delete it now
        try:
            await context.bot.delete_message(chat_id=chat_id, message_id=message_id)
            deleted += 1
        except Exception:
            already_gone += 1  # message already gone — still clean the DB row
        await _remove_pending_deletion(chat_id, message_id, bot_token=tok)
        await asyncio.sleep(0.05)  # 50 ms rate-limit guard

    skip_note = (
        f"\n⏳ Skipped (still active): `{skipped_fresh}` — will auto-delete normally"
        if skipped_fresh > 0 else ""
    )

    await status_msg.edit_text(
        f"✅ *Video Cleanup Complete!*\n\n"
        f"🗑️ Overdue videos deleted: `{deleted}`\n"
        f"👻 Already deleted/gone: `{already_gone}`"
        f"{skip_note}\n\n"
        f"Only expired (pre-restart) videos were removed.",
        parse_mode='Markdown'
    )
    print(f"🧹 [admin_clean_videos] {deleted} deleted, {already_gone} already gone, "
          f"{skipped_fresh} skipped (still fresh)")


async def send_daily_admin_report(context: ContextTypes.DEFAULT_TYPE):
    """Scheduled job: sends the day's stats once per day to admin at 11:58 PM IST."""
    global _last_daily_report_date
    now_dt_ist = _now_utc() + _IST_OFFSET
    today_key = now_dt_ist.strftime("%Y-%m-%d")
    if _last_daily_report_date == today_key:
        return  # Already sent today from another active bot in the fleet
    _last_daily_report_date = today_key

    s       = _get_today_stats()
    now_ist = now_dt_ist.strftime('%d %b %Y')
    sep = "━" * 28
    fleet_line = ""
    if _fleet_manager and _fleet_manager.slots:
        fleet_line = f"🤖 *Active Bots:* `{_fleet_manager.active_count()}/{len(_fleet_manager.slots)}`\n\n"

    text = (
        f"📊 *Daily Report — {now_ist}*\n"
        f"{sep}\n\n"
        f"{fleet_line}"
        f"👥 *Total registered users:* `{s['total_users']}`\n\n"
        f"📅 *Today\u2019s Activity*\n"
        f"  ▶️  Active users (watched video): `{s['active_today']}`\n"
        f"  🎬 Videos watched today: `{s['total_videos_today']}`\n"
        f"  🆓 Mode: `Free ({DAILY_DOWNLOAD_LIMIT} downloads/day, resets 12:00 AM IST)`\n\n"
        f"🔔 _Auto-report sent at 11:58 PM IST_"
    )
    try:
        await context.bot.send_message(
            chat_id=ADMIN_USER_ID,
            text=text,
            parse_mode='Markdown'
        )
    except Exception as e:
        print(f"⚠️ Daily admin report failed: {e}")


async def admin_video_likes_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Admin-only: /videolikes — show like/dislike stats for all rated videos.

    Reports:
      • Overall totals (total votes, total likes, total dislikes, overall %)
      • Top 5 most-liked videos (highest like %)
      • Bottom 5 least-liked videos (lowest like %)
    Only videos that have received at least one vote are included.
    """
    if not _is_admin(update.effective_user.id):
        await update.message.reply_text("⛔ You are not authorized to use this command.")
        return

    try:
        async with aiosqlite.connect("user_states.db") as db:
            async with db.execute(
                "SELECT message_id, likes, dislikes FROM video_ratings ORDER BY message_id"
            ) as cur:
                rows = await cur.fetchall()
    except Exception as e:
        await update.message.reply_text(f"❌ Database error: {e}")
        return

    if not rows:
        await update.message.reply_text(
            "📊 *Video Likes Stats*\n\n"
            "No votes have been recorded yet.\n"
            "Users need to like or dislike videos first!",
            parse_mode='Markdown'
        )
        return

    # Filter to only videos with at least 1 vote and compute percentage
    rated = []
    for (message_id, likes, dislikes) in rows:
        total = likes + dislikes
        if total == 0:
            continue
        pct = (likes / total) * 100
        rated.append({'id': message_id, 'likes': likes, 'dislikes': dislikes, 'total': total, 'pct': pct})

    if not rated:
        await update.message.reply_text(
            "📊 *Video Likes Stats*\n\nNo videos have received any votes yet.",
            parse_mode='Markdown'
        )
        return

    # Overall totals
    total_likes    = sum(v['likes']    for v in rated)
    total_dislikes = sum(v['dislikes'] for v in rated)
    total_votes    = total_likes + total_dislikes
    overall_pct    = (total_likes / total_votes * 100) if total_votes > 0 else 0
    rated_count    = len(rated)

    # Sort with tie-breaking:
    #   Top 5    — highest like% first; on tie, more likes wins
    #   Bottom 5 — lowest like% first; on tie, more dislikes wins
    sorted_desc = sorted(rated, key=lambda v: (v['pct'], v['likes']),    reverse=True)
    sorted_asc  = sorted(rated, key=lambda v: (v['pct'], -v['dislikes']))

    top5    = sorted_desc[:5]
    bottom5 = sorted_asc[:5]

    def fmt_row(rank: int, v: dict) -> str:
        bar_filled = int(v['pct'] / 10)   # 0-10 blocks
        bar = '🟩' * bar_filled + '⬛' * (10 - bar_filled)
        return (
            f"  {rank}\\. Video ID `{v['id']}`\n"
            f"     👍 {v['likes']}  👎 {v['dislikes']}  │  {v['pct']:.1f}% liked\n"
            f"     {bar}\n"
        )

    now_ist = (_now_utc() + _IST_OFFSET).strftime('%d %b %Y  %I:%M %p')

    text  = (
        f"📊 *Video Likes & Dislikes Report*\n"
        f"⏰ `{now_ist} IST`\n"
        f"{'━' * 28}\n\n"
        f"🎬 *Videos rated:* `{rated_count}`\n"
        f"👍 *Total likes:* `{total_likes}`\n"
        f"👎 *Total dislikes:* `{total_dislikes}`\n"
        f"🗳️ *Total votes:* `{total_votes}`\n"
        f"📈 *Overall like rate:* `{overall_pct:.1f}%`\n\n"
    )

    text += f"🏆 *Top 5 — Most Liked Videos*\n"
    for i, v in enumerate(top5, 1):
        text += fmt_row(i, v)
    text += "\n"

    text += f"💔 *Bottom 5 — Least Liked Videos*\n"
    for i, v in enumerate(bottom5, 1):
        text += fmt_row(i, v)

    await update.message.reply_text(text, parse_mode='Markdown')


async def admin_help_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Admin-only: /adminhelp — list every available admin command with a description."""
    if not _is_admin(update.effective_user.id):
        await update.message.reply_text("⛔ You are not authorized to use this command.")
        return

    text = (
        "🛠️ *Admin Command Reference*\n"
        f"{'━' * 28}\n\n"
        "📊 *Statistics & Reports*\n"
        "  /stats — Live user & activity stats\n"
        "  /botstatus — Health status of all running bots\n"
        "  /videolikes — Like/dislike stats for all videos\n"
        "             (overall totals + top 5 & bottom 5)\n\n"
        "📢 *Broadcasts, Ads & Per-Bot Posting*\n"
        f"  /broadcast — Send to ALL video bots each user started ({BROADCAST_RATE_PER_SEC}/sec, auto-deletes in {BROADCAST_TTL_HOURS}h)\n"
        "  /post — Post ONLY in the current bot (only users who started this bot)\n"
        "  /post `<slot|@bot>` — Post ONLY in a specific bot (e.g. `/post 5`)\n"
        "  /bookings — View & approve/reject user ad slot bookings\n"
        "  /deletebroadcast — Delete an active broadcast/post early\n\n"
        "🧹 *Maintenance*\n"
        "  /cleanvideos — Delete overdue video messages\n"
        "               (stuck after bot restart)\n\n"
        "ℹ️ *Help*\n"
        "  /adminhelp — Show this help message\n\n"
        "_All bots are running in 100% Free & Unlimited mode._"
    )
    await update.message.reply_text(text, parse_mode='Markdown')


class _BotRateLimiter:
    """Per-bot-token monotonic rate limiter enforcing <= BROADCAST_RATE_PER_SEC (10/sec)."""

    def __init__(self, min_interval: float = BROADCAST_MIN_INTERVAL):
        self.min_interval = max(0.0, float(min_interval))
        self._last_sent: dict[str, float] = {}
        self._locks: dict[str, asyncio.Lock] = {}

    def _get_lock(self, bot_token: str) -> asyncio.Lock:
        lock = self._locks.get(bot_token)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[bot_token] = lock
        return lock

    async def wait(self, bot_token: str) -> None:
        lock = self._get_lock(bot_token)
        async with lock:
            now = _time.monotonic()
            last = self._last_sent.get(bot_token)
            if last is not None:
                wait_for = self.min_interval - (now - last)
                if wait_for > 0:
                    await asyncio.sleep(wait_for)
            self._last_sent[bot_token] = _time.monotonic()

    async def backoff(self, bot_token: str, seconds: float) -> None:
        delay = max(0.5, float(seconds))
        lock = self._get_lock(bot_token)
        async with lock:
            await asyncio.sleep(delay)
            self._last_sent[bot_token] = _time.monotonic()


_broadcast_rate_limiter = _BotRateLimiter()


class _CrossBotUnsupportedError(Exception):
    """Raised when a broadcast message cannot be re-sent by a different bot."""


def _get_active_broadcast_bots(
    context: ContextTypes.DEFAULT_TYPE,
    exclude_broadcast_only: bool = False,
) -> list[dict]:
    """Return active fleet bots as dicts, optionally excluding broadcast-only bots."""
    bots: list[dict] = []
    seen_tokens: set[str] = set()
    cur_tok = _get_bot_token(context)
    cur_uname = _get_bot_username(context)
    cur_bot = getattr(context, "bot", None)

    if _fleet_manager and _fleet_manager.slots:
        for slot in _fleet_manager.slots:
            if slot.status in ("dead", "banned", "stopped"):
                continue
            bot_obj = getattr(getattr(slot, "application", None), "bot", None)
            if bot_obj is None:
                continue
            uname = str(slot.username or slot.hint_username or getattr(bot_obj, "username", "") or "").strip().lstrip("@")
            is_bc_only = bool(getattr(slot, "is_broadcast_only", False) or is_broadcast_only_bot_username(uname))
            seen_tokens.add(slot.token)
            if exclude_broadcast_only and is_bc_only:
                continue
            bots.append({
                "slot": int(slot.slot),
                "token": slot.token,
                "username": uname,
                "key": f"@{uname.lower()}" if uname else "",
                "bot": bot_obj,
                "broadcast_only": is_bc_only,
            })

    if cur_bot is not None and cur_tok not in seen_tokens:
        cur_slot = _fleet_manager.get_slot_by_token(cur_tok) if (_fleet_manager and cur_tok) else None
        is_bc_only = bool(
            (cur_slot is not None and getattr(cur_slot, "is_broadcast_only", False))
            or is_broadcast_only_bot_username(cur_uname)
        )
        if not (exclude_broadcast_only and is_bc_only):
            bots.insert(0, {
                "slot": int(cur_slot.slot) if cur_slot else 1,
                "token": cur_tok,
                "username": cur_uname,
                "key": f"@{cur_uname.lower()}" if cur_uname else "",
                "bot": cur_bot,
                "broadcast_only": is_bc_only,
            })
    return bots


def _resolve_target_bot_entry(target_arg: str, active_bots: list[dict]) -> dict | None:
    """Resolve a /post <slot|@bot> argument to one active bot entry."""
    raw = str(target_arg or "").strip()
    if not raw:
        return None
    if raw.lstrip("#").isdigit():
        slot_num = int(raw.lstrip("#"))
        return next((b for b in active_bots if b["slot"] == slot_num), None)
    key = f"@{raw.lstrip('@').lower()}"
    return next((b for b in active_bots if b["key"] == key), None)


def _classify_delivery_error(err: Exception) -> str:
    """Classify a Telegram send/copy error for cross-bot fallback and cleanup."""
    err_low = str(err).lower()
    if "user is deactivated" in err_low:
        return "deactivated"
    if any(
        kw in err_low
        for kw in (
            "chat not found",
            "bot can't initiate conversation",
            "bot was blocked",
            "have no rights",
            "user not found",
        )
    ):
        return "unreachable"
    return "other"


class _BroadcastPayload:
    """Sends a single admin message via the source bot (copy_message) or other fleet bots.

    For cross-bot media, downloads bytes once from the source bot (up to 20 MB),
    uploads once per target bot, and caches that target bot's returned file_id.
    """

    def __init__(self, message, source_bot, source_token: str):
        self.message = message
        self.source_bot = source_bot
        self.source_token = source_token
        self.from_chat_id = message.chat_id
        self.message_id = message.message_id
        self.text = getattr(message, "text", None)
        self.entities = getattr(message, "entities", None)
        self.caption = getattr(message, "caption", None)
        self.caption_entities = getattr(message, "caption_entities", None)
        self.reply_markup = getattr(message, "reply_markup", None)
        self.has_spoiler = bool(getattr(message, "has_spoiler", False))

        self.media_kind: str | None = None
        self.file_obj = None
        self.filename: str = ""
        self._raw_bytes: bytes | None = None
        self._prepared = False
        self.cross_bot_error: str | None = None
        self._prep_lock = asyncio.Lock()
        self._file_ids: dict[str, str] = {}
        self._upload_locks: dict[str, asyncio.Lock] = {}

        self._detect_media()

    def to_dict(self) -> dict:
        """Serialize payload so scheduled ads survive bot restarts."""
        return {
            "from_chat_id": self.from_chat_id,
            "message_id": self.message_id,
            "text": self.text,
            "entities": [e.to_dict() for e in self.entities] if self.entities else None,
            "caption": self.caption,
            "caption_entities": [e.to_dict() for e in self.caption_entities] if self.caption_entities else None,
            "reply_markup": self.reply_markup.to_dict() if self.reply_markup is not None else None,
            "has_spoiler": self.has_spoiler,
            "media_kind": self.media_kind,
            "file_id": getattr(self.file_obj, "file_id", None) if self.file_obj is not None else None,
            "file_size": int(getattr(self.file_obj, "file_size", None) or 0) if self.file_obj is not None else 0,
            "filename": self.filename,
        }

    @classmethod
    def from_dict(cls, data: dict, source_bot, source_token: str) -> "_BroadcastPayload":
        """Reconstruct a _BroadcastPayload from persisted JSON after restart."""
        obj = cls.__new__(cls)
        obj.message = None
        obj.source_bot = source_bot
        obj.source_token = source_token or ""
        obj.from_chat_id = int(data.get("from_chat_id") or 0)
        obj.message_id = int(data.get("message_id") or 0)
        obj.text = data.get("text")

        raw_ent = data.get("entities")
        obj.entities = (
            [MessageEntity.de_json(e, source_bot) for e in raw_ent if isinstance(e, dict)]
            if raw_ent else None
        )
        obj.caption = data.get("caption")
        raw_cap_ent = data.get("caption_entities")
        obj.caption_entities = (
            [MessageEntity.de_json(e, source_bot) for e in raw_cap_ent if isinstance(e, dict)]
            if raw_cap_ent else None
        )
        raw_markup = data.get("reply_markup")
        obj.reply_markup = (
            InlineKeyboardMarkup.de_json(raw_markup, source_bot)
            if isinstance(raw_markup, dict) else None
        )
        obj.has_spoiler = bool(data.get("has_spoiler", False))
        obj.media_kind = data.get("media_kind")
        fid = data.get("file_id")
        obj.file_obj = (
            SimpleNamespace(file_id=fid, file_size=int(data.get("file_size") or 0))
            if (obj.media_kind and fid) else None
        )
        obj.filename = str(data.get("filename") or "")
        obj._raw_bytes = None
        obj._prepared = False
        obj.cross_bot_error = None
        obj._prep_lock = asyncio.Lock()
        obj._file_ids = {}
        obj._upload_locks = {}
        return obj

    def _detect_media(self) -> None:
        msg = self.message
        if getattr(msg, "photo", None):
            self.media_kind = "photo"
            self.file_obj = msg.photo[-1]
            self.filename = "photo.jpg"
            return
        defaults = (
            ("video", "video.mp4"),
            ("document", "document.bin"),
            ("audio", "audio.mp3"),
            ("animation", "animation.mp4"),
            ("voice", "voice.ogg"),
            ("video_note", "video_note.mp4"),
            ("sticker", "sticker.webp"),
        )
        for kind, fallback_name in defaults:
            obj = getattr(msg, kind, None)
            if obj is not None:
                self.media_kind = kind
                self.file_obj = obj
                self.filename = getattr(obj, "file_name", None) or fallback_name
                return

    async def _ensure_prepared_for_cross_bot(self) -> None:
        if self._prepared:
            return
        async with self._prep_lock:
            if self._prepared:
                return
            if self.media_kind and self.file_obj is not None:
                fsize = int(getattr(self.file_obj, "file_size", None) or 0)
                if fsize > _TELEGRAM_MAX_DOWNLOAD_BYTES:
                    self.cross_bot_error = (
                        "Media is larger than Telegram's 20 MB Bot API download limit for cross-bot sending. "
                        "Run /post directly inside each bot to send large videos."
                    )
                else:
                    try:
                        tg_file = await self.source_bot.get_file(self.file_obj.file_id)
                        self._raw_bytes = bytes(await tg_file.download_as_bytearray())
                    except Exception as exc:
                        self.cross_bot_error = f"Could not download media for cross-bot sending: {exc}"
            elif self.text is None:
                self.cross_bot_error = (
                    "This message type cannot be re-sent across different bots automatically. "
                    "Use /post directly inside each bot."
                )
            self._prepared = True

    def _extract_file_id(self, sent_msg) -> str | None:
        if not sent_msg or not self.media_kind:
            return None
        if self.media_kind == "photo":
            photos = getattr(sent_msg, "photo", None)
            return photos[-1].file_id if photos else None
        obj = getattr(sent_msg, self.media_kind, None)
        return getattr(obj, "file_id", None) if obj else None

    async def _send_media_via_bot(self, target_bot, target_token: str, chat_id: int):
        cached_fid = self._file_ids.get(target_token)
        if cached_fid:
            media_arg = cached_fid
        else:
            media_arg = io.BytesIO(self._raw_bytes or b"")
            media_arg.name = self.filename

        kwargs = {"chat_id": chat_id}
        if self.reply_markup is not None:
            kwargs["reply_markup"] = self.reply_markup

        kind = self.media_kind
        if kind in ("photo", "video", "document", "audio", "animation", "voice"):
            if self.caption is not None:
                kwargs["caption"] = self.caption
            if self.caption_entities is not None:
                kwargs["caption_entities"] = self.caption_entities
        if kind in ("photo", "video", "animation") and self.has_spoiler:
            kwargs["has_spoiler"] = True

        if kind == "photo":
            sent_msg = await target_bot.send_photo(photo=media_arg, **kwargs)
        elif kind == "video":
            sent_msg = await target_bot.send_video(video=media_arg, **kwargs)
        elif kind == "document":
            sent_msg = await target_bot.send_document(document=media_arg, **kwargs)
        elif kind == "audio":
            sent_msg = await target_bot.send_audio(audio=media_arg, **kwargs)
        elif kind == "animation":
            sent_msg = await target_bot.send_animation(animation=media_arg, **kwargs)
        elif kind == "voice":
            sent_msg = await target_bot.send_voice(voice=media_arg, **kwargs)
        elif kind == "video_note":
            sent_msg = await target_bot.send_video_note(video_note=media_arg, **kwargs)
        elif kind == "sticker":
            sent_msg = await target_bot.send_sticker(sticker=media_arg, **kwargs)
        else:
            raise _CrossBotUnsupportedError(f"Unsupported media type: {kind}")

        if not cached_fid:
            fid = self._extract_file_id(sent_msg)
            if fid:
                self._file_ids[target_token] = fid
        return sent_msg

    async def send_via(self, target_entry: dict, chat_id: int):
        target_bot = target_entry["bot"]
        target_token = target_entry["token"]

        if target_token == self.source_token:
            return await target_bot.copy_message(
                chat_id=chat_id,
                from_chat_id=self.from_chat_id,
                message_id=self.message_id,
            )

        await self._ensure_prepared_for_cross_bot()
        if self.cross_bot_error:
            raise _CrossBotUnsupportedError(self.cross_bot_error)

        if self.media_kind:
            if target_token not in self._file_ids:
                u_lock = self._upload_locks.setdefault(target_token, asyncio.Lock())
                async with u_lock:
                    return await self._send_media_via_bot(target_bot, target_token, chat_id)
            return await self._send_media_via_bot(target_bot, target_token, chat_id)

        return await target_bot.send_message(
            chat_id=chat_id,
            text=self.text,
            entities=self.entities,
            reply_markup=self.reply_markup,
        )


async def _call_bot_with_rate_limit(bot_token: str, action_fn, max_retries: int = 2, log_label: str = ""):
    """Execute one Telegram bot call paced at <= BROADCAST_RATE_PER_SEC with RetryAfter handling."""
    for attempt in range(max_retries + 1):
        await _broadcast_rate_limiter.wait(bot_token)
        try:
            return await action_fn()
        except RetryAfter as exc:
            if attempt >= max_retries:
                raise
            wait_sec = float(exc.retry_after) + 0.5
            logger.warning(
                "⏳ [BroadcastRateLimit] %s RetryAfter %.1fs (attempt %d/%d)",
                log_label or f"tok={bot_token[:10]}...",
                wait_sec,
                attempt + 1,
                max_retries,
            )
            await _broadcast_rate_limiter.backoff(bot_token, wait_sec)


def _store_broadcast_history(bc_id: str, entry: dict) -> None:
    if len(_broadcast_history) >= _MAX_BROADCAST_HISTORY:
        oldest_key = next(iter(_broadcast_history))
        del _broadcast_history[oldest_key]
    _broadcast_history[bc_id] = entry


async def admin_broadcast_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Admin-only: /broadcast — broadcast to ALL users across all active bots (10 users/sec/bot)."""
    if not _is_admin(update.effective_user.id):
        await update.message.reply_text("⛔ You are not authorized to use this command.")
        return ConversationHandler.END

    context.user_data.pop("post_target", None)
    active_bots = _get_active_broadcast_bots(context, exclude_broadcast_only=True)
    if not active_bots:
        await update.message.reply_text(
            "⚠️ No active video bots available to broadcast to. Make sure at least one video bot is online."
        )
        return ConversationHandler.END
    bot_list = ", ".join(
        f"@{html.escape(b['username'])}" if b["username"] else f"Slot #{b['slot']}"
        for b in active_bots
    )
    await update.message.reply_text(
        "📣 <b>All-Bots Broadcast Mode</b>\n\n"
        f"🤖 Active video bots ({len(active_bots)}): <code>{bot_list}</code>\n"
        f"⚡ Rate limit: <b>{BROADCAST_RATE_PER_SEC} users/sec per bot</b>\n"
        "🔄 Sends via <b>every active video bot each user has started</b> "
        "(e.g. if a user started Bot 1 &amp; Bot 5, they receive it in both).\n\n"
        "Send the message to broadcast (<b>text, photo, video, or media</b>).\n"
        "<i>Tip: Use /post &lt;slot|@bot&gt; to post only in one specific bot.</i>\n"
        "Send /cancel to abort.",
        parse_mode='HTML',
    )
    return _BROADCAST_WAITING


async def admin_post_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Admin-only: /post [slot|@bot] — post ONLY in one specific bot to users who started it."""
    if not _is_admin(update.effective_user.id):
        await update.message.reply_text("⛔ You are not authorized to use this command.")
        return ConversationHandler.END

    active_bots = _get_active_broadcast_bots(context)
    cur_tok = _get_bot_token(context)
    args = list(context.args or [])

    if args:
        target = _resolve_target_bot_entry(args[0], active_bots)
        if target is None:
            avail = "\n".join(
                f"• <code>#{b['slot']}</code> "
                f"{'@' + html.escape(b['username']) if b['username'] else '(unknown)'}"
                for b in active_bots
            )
            await update.message.reply_text(
                f"❌ Bot <code>{html.escape(args[0])}</code> not found or not active.\n\n"
                f"<b>Active bots:</b>\n{avail}\n\n"
                "Usage: <code>/post</code> (this bot) or <code>/post &lt;slot|@bot&gt;</code>",
                parse_mode='HTML',
            )
            return ConversationHandler.END
    else:
        if _is_broadcast_only_bot(context):
            video_bots = [b for b in active_bots if not b.get("broadcast_only")]
            avail = "\n".join(
                f"• <code>#{b['slot']}</code> "
                f"{'@' + html.escape(b['username']) if b['username'] else '(unknown)'}"
                for b in video_bots
            ) or "• <i>No active video bots online</i>"
            cur_uname = _get_bot_username(context)
            cur_disp = f"@{cur_uname}" if cur_uname else "This bot"
            await update.message.reply_text(
                f"📢 <b>{html.escape(cur_disp)}</b> is a broadcast-only bot.\n\n"
                f"To post in one specific video bot, run <code>/post &lt;slot|@bot&gt;</code>:\n{avail}\n\n"
                "Or use <code>/broadcast</code> to send across all active video bots.",
                parse_mode='HTML',
            )
            return ConversationHandler.END
        target = next((b for b in active_bots if b["token"] == cur_tok), active_bots[0] if active_bots else None)

    if target is None:
        await update.message.reply_text("⚠️ No active bot available to post from.")
        return ConversationHandler.END

    audience = await get_users_for_bot(target["username"]) if target["username"] else []
    bot_disp = f"@{target['username']}" if target["username"] else f"Slot #{target['slot']}"

    if not audience:
        await update.message.reply_text(
            f"⚠️ No recorded users have started <b>{html.escape(bot_disp)}</b> yet.\n"
            "Users are recorded automatically as soon as they press /start or tap a button in that bot.",
            parse_mode='HTML',
        )
        return ConversationHandler.END

    context.user_data["post_target"] = {
        "slot": target["slot"],
        "token": target["token"],
        "username": target["username"],
    }
    await update.message.reply_text(
        f"📌 <b>Single-Bot Post Mode — {html.escape(bot_disp)} (Slot #{target['slot']})</b>\n\n"
        f"👥 Audience: <b>{len(audience)}</b> user(s) who started {html.escape(bot_disp)}\n"
        f"⚡ Rate limit: <b>{BROADCAST_RATE_PER_SEC} users/sec</b>\n\n"
        f"Send the <b>text, photo, video, or media</b> to post <b>ONLY</b> in {html.escape(bot_disp)}.\n"
        "Send /cancel to abort.",
        parse_mode='HTML',
    )
    return _POST_WAITING


async def admin_broadcast_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Cancel the /broadcast or /post conversation."""
    context.user_data.pop("post_target", None)
    await update.message.reply_text("❌ Broadcast / post cancelled.")
    return ConversationHandler.END


async def handle_post_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Admin-only: send a single-bot post strictly to users who started the target bot."""
    if not _is_admin(update.effective_user.id):
        return ConversationHandler.END

    message = update.message
    target_meta = context.user_data.pop("post_target", None)
    active_bots = _get_active_broadcast_bots(context)
    cur_tok = _get_bot_token(context)

    if target_meta:
        target = next((b for b in active_bots if b["token"] == target_meta["token"]), None)
    else:
        target = next((b for b in active_bots if b["token"] == cur_tok), None)

    if target is None:
        await message.reply_text("⚠️ Target bot is no longer active. Please try /post again.")
        return ConversationHandler.END

    bot_disp = f"@{target['username']}" if target["username"] else f"Slot #{target['slot']}"
    user_ids = await get_users_for_bot(target["username"]) if target["username"] else []
    total = len(user_ids)
    if not total:
        await message.reply_text(
            f"⚠️ No recorded users have started <b>{html.escape(bot_disp)}</b>.",
            parse_mode='HTML',
        )
        return ConversationHandler.END

    ts = int(_now_utc().timestamp())
    rnd = random.randint(1000, 9999)
    bc_id = f"post_{ts}_{rnd}"
    bc_label = (_now_utc() + _IST_OFFSET).strftime('%d %b %I:%M %p')
    t_start = _time.monotonic()
    src_uname = _get_bot_username(context)
    src_disp = f"@{src_uname}" if src_uname else f"tok={cur_tok[:8]}"

    status_msg = await message.reply_text(
        f"⏳ Posting <b>{html.escape(bc_label)}</b> in <b>{html.escape(bot_disp)}</b> "
        f"to <b>{total}</b> user(s) ({BROADCAST_RATE_PER_SEC}/sec)…",
        parse_mode='HTML',
    )

    payload = _BroadcastPayload(message, context.bot, cur_tok)
    msg_kind = payload.media_kind or ("text" if payload.text is not None else "other")
    logger.info(
        "📌 [Post %s] START label='%s' from=%s target=%s (slot=%d) kind=%s users=%d rate=%d/s",
        bc_id, bc_label, src_disp, bot_disp, target["slot"], msg_kind, total, BROADCAST_RATE_PER_SEC,
    )
    deliveries: list[tuple[str, int, int]] = []
    sent = 0
    failed = 0
    deactivated: list[int] = []
    cross_bot_warning: str | None = None

    for uid in user_ids:
        try:
            sent_msg = await _call_bot_with_rate_limit(
                target["token"],
                lambda uid=uid: payload.send_via(target, uid),
                log_label=f"Post {bc_id} {bot_disp}",
            )
            deliveries.append((target["token"], uid, sent_msg.message_id))
            sent += 1
            if sent % 25 == 0:
                logger.info(
                    "📌 [Post %s] PROGRESS %s sent=%d/%d failed=%d",
                    bc_id, bot_disp, sent, total, failed,
                )
        except _CrossBotUnsupportedError as exc:
            cross_bot_warning = str(exc)
            failed += total - sent - len(deactivated)
            logger.warning("⚠️ [Post %s] UNSUPPORTED cross-bot media for %s: %s", bc_id, bot_disp, exc)
            break
        except Exception as exc:
            failed += 1
            kind = _classify_delivery_error(exc)
            if kind == "deactivated":
                deactivated.append(uid)
            logger.info("⚠️ [Post %s] %s uid=%d failed (%s): %s", bc_id, bot_disp, uid, kind, exc)

    if deactivated:
        batch_remove_users(deactivated)

    elapsed = _time.monotonic() - t_start
    delete_at = await save_broadcast_record(
        bc_id=bc_id,
        label=bc_label,
        mode="single",
        scope_label=bot_disp,
        source_bot_token=cur_tok,
        deliveries=deliveries,
        ttl_hours=BROADCAST_TTL_HOURS,
    )
    logger.info(
        "✅ [Post %s] DONE label='%s' target=%s sent=%d failed=%d deactivated_removed=%d elapsed=%.2fs auto_delete='%s'%s",
        bc_id, bc_label, bot_disp, sent, failed, len(deactivated), elapsed, format_ist(delete_at),
        f" warning='{cross_bot_warning}'" if cross_bot_warning else "",
    )

    _store_broadcast_history(bc_id, {
        "deliveries": deliveries,
        "ids": {},
        "label": bc_label,
        "sent": sent,
        "bot_token": cur_tok,
        "target_token": target["token"],
        "mode": "single",
        "scope_label": bot_disp,
        "delete_at": delete_at.isoformat(),
    })

    warn_line = f"\n⚠️ {html.escape(cross_bot_warning)}\n" if cross_bot_warning else ""
    delete_btn = InlineKeyboardMarkup([
        [InlineKeyboardButton("🗑️ Delete This Post", callback_data=f'admin_delete_bc_{bc_id}')]
    ])
    await status_msg.edit_text(
        f"✅ <b>Post ‘{html.escape(bc_label)}’ Complete ({html.escape(bot_disp)})!</b>\n\n"
        f"  📬 Sent: <code>{sent}</code>\n"
        f"  ❌ Failed: <code>{failed}</code>\n"
        f"  🔕 Removed deactivated: <code>{len(deactivated)}</code>\n"
        f"  ⚡ Rate limit: <code>{BROADCAST_RATE_PER_SEC} users/sec</code>\n"
        f"  ⏰ Auto-delete: <b>{html.escape(format_ist(delete_at))}</b> ({BROADCAST_TTL_HOURS}h)\n"
        f"{warn_line}\n"
        f"<i>Post ID: <code>{bc_id}</code></i>\n"
        "Tap below to delete this post early from all chats.",
        parse_mode='HTML',
        reply_markup=delete_btn,
    )
    return ConversationHandler.END


async def handle_broadcast_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Admin-only: broadcast via EVERY active bot each user has started (10 users/sec/bot).

    - Users who started Bot 1 and Bot 5 receive the broadcast in BOTH Bot 1 and Bot 5.
    - Users who started Bot 5 only (not Bot 1) receive it in Bot 5.
    - Legacy users with no recorded bot_user_starts rows are probed on all active bots,
      and each reachable bot is saved for future broadcasts.
    """
    if not _is_admin(update.effective_user.id):
        return ConversationHandler.END

    message = update.message
    cur_tok = _get_bot_token(context)
    active_bots = _get_active_broadcast_bots(context, exclude_broadcast_only=True)
    if not active_bots:
        await message.reply_text("⚠️ No active video bots available to broadcast to.")
        return ConversationHandler.END

    bots_by_key = {b["key"]: b for b in active_bots if b["key"]}
    bot_by_token: dict[str, dict] = {b["token"]: b for b in active_bots}

    routes = await get_user_bot_routes()
    all_uids = list(dict.fromkeys(list(routes.keys()) + get_all_user_ids()))

    # Build per-bot target buckets: every user is added to ALL active video bots they started.
    # Users who ONLY ever started a broadcast-only bot (e.g. @Videos69_Broadcast_bot) are skipped.
    # Legacy users with no recorded bot yet are probed on all active video bots.
    buckets: dict[str, list[tuple[int, bool]]] = {b["token"]: [] for b in active_bots}
    legacy_uids: set[int] = set()
    target_uids: list[int] = []
    skipped_broadcast_only = 0

    for uid in all_uids:
        known_keys = routes.get(uid, [])
        if known_keys and all(is_broadcast_only_bot_username(k) for k in known_keys):
            skipped_broadcast_only += 1
            continue
        target_uids.append(uid)
        matched: list[dict] = []
        for k in known_keys:
            if is_broadcast_only_bot_username(k):
                continue
            entry = bots_by_key.get(k)
            if entry is not None and entry not in matched:
                matched.append(entry)
        if matched:
            for entry in matched:
                buckets[entry["token"]].append((uid, False))
        else:
            legacy_uids.add(uid)
            for entry in active_bots:
                buckets[entry["token"]].append((uid, True))

    total_users = len(target_uids)
    if not total_users:
        await message.reply_text("⚠️ No video-bot users in database to broadcast to.")
        return ConversationHandler.END

    total_targets = sum(len(v) for v in buckets.values())
    ts = int(_now_utc().timestamp())
    rnd = random.randint(1000, 9999)
    bc_id = f"bc_{ts}_{rnd}"
    bc_label = (_now_utc() + _IST_OFFSET).strftime('%d %b %I:%M %p')
    t_start = _time.monotonic()
    src_uname = _get_bot_username(context)
    src_disp = f"@{src_uname}" if src_uname else f"tok={cur_tok[:8]}"

    status_msg = await message.reply_text(
        f"⏳ Broadcasting <b>{html.escape(bc_label)}</b> to <b>{total_users}</b> user(s) "
        f"across <b>{len(active_bots)}</b> bot(s) ({BROADCAST_RATE_PER_SEC} users/sec per bot)…",
        parse_mode='HTML',
    )

    payload = _BroadcastPayload(message, context.bot, cur_tok)
    msg_kind = payload.media_kind or ("text" if payload.text is not None else "other")
    deliveries: list[tuple[str, int, int]] = []
    sent_by_bot: dict[str, int] = {}
    failed_by_bot: dict[str, int] = {}
    reached_uids: set[int] = set()
    legacy_deactivated: set[int] = set()
    sent = 0
    failed = 0
    deactivated: list[int] = []
    blocked_single: list[int] = []
    cross_bot_warning: str | None = None
    is_single_bot = len(active_bots) <= 1

    def _bot_label(entry: dict) -> str:
        return f"@{entry['username']}" if entry["username"] else f"Slot #{entry['slot']}"

    queue_summary = ", ".join(
        f"{_bot_label(bot_by_token[btok])}={len(items)}"
        for btok, items in buckets.items()
        if items
    ) or "none"
    logger.info(
        "📣 [Broadcast %s] START label='%s' from=%s kind=%s bots=%d unique_users=%d legacy=%d skipped_bc_only=%d queued_deliveries=%d rate=%d/s/bot [%s]",
        bc_id, bc_label, src_disp, msg_kind, len(active_bots), total_users, len(legacy_uids),
        skipped_broadcast_only, total_targets, BROADCAST_RATE_PER_SEC, queue_summary,
    )

    async def _run_bucket(bot_tok: str, items: list[tuple[int, bool]]) -> None:
        nonlocal sent, failed, cross_bot_warning
        entry = bot_by_token[bot_tok]
        lbl = _bot_label(entry)
        b_sent = 0
        b_failed = 0
        b_t0 = _time.monotonic()
        for uid, is_legacy in items:
            try:
                sent_msg = await _call_bot_with_rate_limit(
                    bot_tok,
                    lambda entry=entry, uid=uid: payload.send_via(entry, uid),
                    log_label=f"Broadcast {bc_id} {lbl}",
                )
                deliveries.append((bot_tok, uid, sent_msg.message_id))
                sent += 1
                b_sent += 1
                reached_uids.add(uid)
                sent_by_bot[lbl] = sent_by_bot.get(lbl, 0) + 1
                if b_sent % 25 == 0:
                    logger.info(
                        "📣 [Broadcast %s] PROGRESS %s sent=%d/%d failed=%d",
                        bc_id, lbl, b_sent, len(items), b_failed,
                    )
                if is_legacy and entry["username"]:
                    await record_user_bot_reachable(uid, entry["username"])
                    logger.info(
                        "🔗 [Broadcast %s] Mapped legacy uid=%d -> %s",
                        bc_id, uid, lbl,
                    )
            except _CrossBotUnsupportedError as exc:
                cross_bot_warning = str(exc)
                if not is_legacy:
                    failed += 1
                    b_failed += 1
                logger.warning("⚠️ [Broadcast %s] %s UNSUPPORTED cross-bot media uid=%d: %s", bc_id, lbl, uid, exc)
            except Exception as exc:
                kind = _classify_delivery_error(exc)
                if kind == "deactivated":
                    if is_legacy:
                        legacy_deactivated.add(uid)
                    else:
                        failed += 1
                        b_failed += 1
                    deactivated.append(uid)
                    logger.info("🔕 [Broadcast %s] %s uid=%d deactivated", bc_id, lbl, uid)
                elif is_legacy and kind == "unreachable":
                    # Legacy probe on a bot this user never started — don't count as failure
                    continue
                else:
                    failed += 1
                    b_failed += 1
                    if is_single_bot and "blocked by the user" in str(exc).lower():
                        blocked_single.append(uid)
                    logger.info("⚠️ [Broadcast %s] %s uid=%d failed (%s): %s", bc_id, lbl, uid, kind, exc)

        failed_by_bot[lbl] = b_failed
        logger.info(
            "🤖 [Broadcast %s] BOT DONE %s sent=%d failed=%d queued=%d elapsed=%.2fs",
            bc_id, lbl, b_sent, b_failed, len(items), _time.monotonic() - b_t0,
        )

    # Run all bots in parallel; each bot is strictly paced at <= 10 users/sec
    await asyncio.gather(
        *[
            _run_bucket(btok, items)
            for btok, items in buckets.items()
            if items
        ]
    )

    # Count legacy users who weren't reachable via ANY active bot once
    for uid in legacy_uids:
        if uid not in reached_uids:
            failed += 1

    to_remove = list(dict.fromkeys(deactivated + blocked_single))
    if to_remove:
        batch_remove_users(to_remove)

    total_elapsed = _time.monotonic() - t_start
    delete_at = await save_broadcast_record(
        bc_id=bc_id,
        label=bc_label,
        mode="all",
        scope_label="All Bots",
        source_bot_token=cur_tok,
        deliveries=deliveries,
        ttl_hours=BROADCAST_TTL_HOURS,
    )
    per_bot_log = ", ".join(
        f"{blbl}=sent:{sent_by_bot.get(blbl, 0)}/fail:{failed_by_bot.get(blbl, 0)}"
        for blbl in dict.fromkeys(list(sent_by_bot.keys()) + list(failed_by_bot.keys()))
    ) or "none"
    logger.info(
        "✅ [Broadcast %s] DONE label='%s' messages_sent=%d unique_users=%d failed=%d removed=%d elapsed=%.2fs auto_delete='%s' [%s]%s",
        bc_id, bc_label, sent, len(reached_uids), failed, len(to_remove), total_elapsed, format_ist(delete_at), per_bot_log,
        f" warning='{cross_bot_warning}'" if cross_bot_warning else "",
    )

    _store_broadcast_history(bc_id, {
        "deliveries": deliveries,
        "ids": {},
        "label": bc_label,
        "sent": sent,
        "bot_token": cur_tok,
        "mode": "all",
        "scope_label": "All Bots",
        "delete_at": delete_at.isoformat(),
    })

    breakdown_lines = "\n".join(
        f"    • {html.escape(blbl)}: <code>{cnt}</code>"
        for blbl, cnt in sent_by_bot.items()
    )
    breakdown_block = f"\n{breakdown_lines}" if breakdown_lines else ""
    warn_line = f"\n⚠️ {html.escape(cross_bot_warning)}\n" if cross_bot_warning else ""

    delete_btn = InlineKeyboardMarkup([
        [InlineKeyboardButton("🗑️ Delete This Broadcast", callback_data=f'admin_delete_bc_{bc_id}')]
    ])
    await status_msg.edit_text(
        f"✅ <b>Broadcast ‘{html.escape(bc_label)}’ Complete!</b>\n\n"
        f"  📬 Messages Sent: <code>{sent}</code> (unique users: <code>{len(reached_uids)}</code>){breakdown_block}\n"
        f"  ❌ Failed: <code>{failed}</code>\n"
        f"  🔕 Removed deactivated/blocked: <code>{len(to_remove)}</code>\n"
        f"  ⚡ Rate limit: <code>{BROADCAST_RATE_PER_SEC} users/sec per bot</code>\n"
        f"  ⏰ Auto-delete: <b>{html.escape(format_ist(delete_at))}</b> ({BROADCAST_TTL_HOURS}h)\n"
        f"{warn_line}\n"
        f"<i>Broadcast ID: <code>{bc_id}</code></i>\n"
        "Tap below to delete <b>this</b> broadcast early from all bots &amp; chats.",
        parse_mode='HTML',
        reply_markup=delete_btn,
    )
    return ConversationHandler.END


def _get_fleet_bots_by_token(context=None) -> dict[str, object]:
    """Return {bot_token: Bot} for every active bot in the fleet (and context.bot if provided)."""
    bots_by_token: dict[str, object] = {}
    if _fleet_manager and _fleet_manager.slots:
        for slot in _fleet_manager.slots:
            if slot.status in ("dead", "banned", "stopped"):
                continue
            bot_obj = getattr(getattr(slot, "application", None), "bot", None)
            if bot_obj is not None:
                bots_by_token[slot.token] = bot_obj
    if context is not None and getattr(context, "bot", None) is not None:
        tok = _get_bot_token(context)
        if tok:
            bots_by_token.setdefault(tok, context.bot)
    return bots_by_token


def _get_broadcast_only_bot_obj(preferred_token: str = ""):
    """Resolve the active @Videos69_Broadcast_bot Bot instance (for user/admin ad notifications)."""
    if _fleet_manager and _fleet_manager.slots:
        if preferred_token:
            slot = _fleet_manager.get_slot_by_token(preferred_token)
            if slot and slot.status not in ("dead", "banned", "stopped"):
                b = getattr(getattr(slot, "application", None), "bot", None)
                if b is not None:
                    return b, slot.token
        for slot in _fleet_manager.slots:
            if slot.status in ("dead", "banned", "stopped"):
                continue
            b = getattr(getattr(slot, "application", None), "bot", None)
            if b is not None and getattr(slot, "is_broadcast_only", False):
                return b, slot.token
        for slot in _fleet_manager.slots:
            if slot.status in ("dead", "banned", "stopped"):
                continue
            b = getattr(getattr(slot, "application", None), "bot", None)
            if b is not None:
                return b, slot.token
    return None, ""


async def _delete_broadcast_deliveries(
    bc_id: str,
    bc_label: str,
    deliveries: list[tuple[str, int, int]],
    bots_by_token: dict[str, object],
    log_tag: str = "DeleteBroadcast",
) -> tuple[int, int, float]:
    """Delete all delivered messages for a broadcast across their originating bots at <=10/sec/bot."""
    by_bot: dict[str, list[tuple[int, int]]] = {}
    for tok, uid, mid in deliveries:
        by_bot.setdefault(tok, []).append((uid, mid))

    t_del_start = _time.monotonic()
    logger.info(
        "🗑️ [%s %s] START label='%s' messages=%d bots=%d rate=%d/s/bot",
        log_tag, bc_id, bc_label, len(deliveries), len(by_bot), BROADCAST_RATE_PER_SEC,
    )

    deleted = 0
    failed = 0

    async def _delete_bucket(tok: str, items: list[tuple[int, int]]) -> None:
        nonlocal deleted, failed
        bot_obj = bots_by_token.get(tok)
        bot_lbl = getattr(bot_obj, "username", None) or f"tok={tok[:8]}"
        if bot_obj is None:
            failed += len(items)
            logger.warning("⚠️ [%s %s] Bot %s offline — skipped %d message(s)", log_tag, bc_id, bot_lbl, len(items))
            return
        b_del = 0
        b_fail = 0
        for uid, mid in items:
            try:
                await _call_bot_with_rate_limit(
                    tok,
                    lambda bot_obj=bot_obj, uid=uid, mid=mid: bot_obj.delete_message(chat_id=uid, message_id=mid),
                    log_label=f"{log_tag} {bc_id} @{bot_lbl}",
                )
                deleted += 1
                b_del += 1
            except Exception:
                failed += 1
                b_fail += 1
        logger.info(
            "🗑️ [%s %s] BOT DONE %s deleted=%d failed=%d",
            log_tag, bc_id, bot_lbl, b_del, b_fail,
        )

    if by_bot:
        await asyncio.gather(*[_delete_bucket(tok, items) for tok, items in by_bot.items()])

    elapsed = _time.monotonic() - t_del_start
    logger.info(
        "✅ [%s %s] DONE label='%s' deleted=%d failed=%d elapsed=%.2fs",
        log_tag, bc_id, bc_label, deleted, failed, elapsed,
    )
    return deleted, failed, elapsed


async def _execute_approved_ad_booking(booking: dict) -> dict:
    """Broadcast an admin-approved scheduled ad across its booked video bot(s) and arm 24h auto-delete."""
    booking_id = booking["booking_id"]
    pkg_type = booking.get("package_type", "combo")
    wanted_keys = {
        f"@{str(b).strip().lstrip('@').lower()}"
        for b in (booking.get("target_bots") or [])
        if str(b or "").strip().lstrip("@")
    }

    all_video_bots = _get_active_broadcast_bots(context=None, exclude_broadcast_only=True)
    if pkg_type == "combo":
        target_bots = all_video_bots
    else:
        target_bots = [b for b in all_video_bots if b["key"] in wanted_keys]

    if not target_bots:
        err = "No matching active video bots online to deliver scheduled ad."
        logger.warning("⚠️ [AdBroadcast %s] %s", booking_id, err)
        await mark_ad_booking_failed(booking_id, err)
        return {"ok": False, "error": err}

    source_bot, source_token = _get_broadcast_only_bot_obj(booking.get("source_bot_token") or "")
    if source_bot is None:
        source_bot = target_bots[0]["bot"]
        source_token = target_bots[0]["token"]

    payload = _BroadcastPayload.from_dict(booking.get("ad_payload") or {}, source_bot, source_token)
    bots_by_key = {b["key"]: b for b in target_bots if b["key"]}
    bot_by_token = {b["token"]: b for b in target_bots}

    buckets: dict[str, list[tuple[int, bool]]] = {b["token"]: [] for b in target_bots}
    legacy_uids: set[int] = set()

    if pkg_type == "combo":
        routes = await get_user_bot_routes()
        all_uids = list(dict.fromkeys(list(routes.keys()) + get_all_user_ids()))
        for uid in all_uids:
            known_keys = routes.get(uid, [])
            if known_keys and all(is_broadcast_only_bot_username(k) for k in known_keys):
                continue
            matched: list[dict] = []
            for k in known_keys:
                if is_broadcast_only_bot_username(k):
                    continue
                entry = bots_by_key.get(k)
                if entry is not None and entry not in matched:
                    matched.append(entry)
            if matched:
                for entry in matched:
                    buckets[entry["token"]].append((uid, False))
            else:
                legacy_uids.add(uid)
                for entry in target_bots:
                    buckets[entry["token"]].append((uid, True))
    else:
        for entry in target_bots:
            uids = await get_users_for_bot(entry["username"]) if entry["username"] else []
            for uid in uids:
                buckets[entry["token"]].append((uid, False))

    ts = int(_now_utc().timestamp())
    bc_id = f"ad_{booking_id}_{ts}"
    bc_label = f"Ad {booking_id} ({(_now_utc() + _IST_OFFSET).strftime('%d %b %I:%M %p')})"
    t_start = _time.monotonic()
    deliveries: list[tuple[str, int, int]] = []
    sent_by_bot: dict[str, int] = {}
    failed_by_bot: dict[str, int] = {}
    reached_uids: set[int] = set()
    deactivated: list[int] = []
    sent = 0
    failed = 0
    cross_bot_warning: str | None = None

    def _bot_label(entry: dict) -> str:
        return f"@{entry['username']}" if entry["username"] else f"Slot #{entry['slot']}"

    queue_summary = ", ".join(
        f"{_bot_label(bot_by_token[btok])}={len(items)}"
        for btok, items in buckets.items()
        if items
    ) or "none"
    logger.info(
        "📣 [AdBroadcast %s / %s] START pkg=%s user=%d bots=%d legacy=%d rate=%d/s/bot [%s]",
        booking_id, bc_id, pkg_type, booking["user_id"], len(target_bots), len(legacy_uids),
        BROADCAST_RATE_PER_SEC, queue_summary,
    )

    async def _run_ad_bucket(bot_tok: str, items: list[tuple[int, bool]]) -> None:
        nonlocal sent, failed, cross_bot_warning
        entry = bot_by_token[bot_tok]
        lbl = _bot_label(entry)
        b_sent = 0
        b_failed = 0
        b_t0 = _time.monotonic()
        for uid, is_legacy in items:
            try:
                sent_msg = await _call_bot_with_rate_limit(
                    bot_tok,
                    lambda entry=entry, uid=uid: payload.send_via(entry, uid),
                    log_label=f"AdBroadcast {booking_id} {lbl}",
                )
                deliveries.append((bot_tok, uid, sent_msg.message_id))
                sent += 1
                b_sent += 1
                reached_uids.add(uid)
                sent_by_bot[lbl] = sent_by_bot.get(lbl, 0) + 1
                if b_sent % 25 == 0:
                    logger.info(
                        "📣 [AdBroadcast %s] PROGRESS %s sent=%d/%d failed=%d",
                        booking_id, lbl, b_sent, len(items), b_failed,
                    )
                if is_legacy and entry["username"]:
                    await record_user_bot_reachable(uid, entry["username"])
            except _CrossBotUnsupportedError as exc:
                cross_bot_warning = str(exc)
                if not is_legacy:
                    failed += 1
                    b_failed += 1
                logger.warning("⚠️ [AdBroadcast %s] %s UNSUPPORTED media: %s", booking_id, lbl, exc)
                break
            except Exception as exc:
                kind = _classify_delivery_error(exc)
                if kind == "deactivated":
                    deactivated.append(uid)
                    if not is_legacy:
                        failed += 1
                        b_failed += 1
                elif is_legacy and kind == "unreachable":
                    continue
                else:
                    failed += 1
                    b_failed += 1
        failed_by_bot[lbl] = b_failed
        logger.info(
            "🤖 [AdBroadcast %s] BOT DONE %s sent=%d failed=%d queued=%d elapsed=%.2fs",
            booking_id, lbl, b_sent, b_failed, len(items), _time.monotonic() - b_t0,
        )

    await asyncio.gather(*[_run_ad_bucket(btok, items) for btok, items in buckets.items() if items])

    if deactivated:
        batch_remove_users(deactivated)

    scope_label = "All Bots Combo" if pkg_type == "combo" else ", ".join(f"@{b['username']}" for b in target_bots)
    delete_at = await save_broadcast_record(
        bc_id=bc_id,
        label=bc_label,
        mode="ad_combo" if pkg_type == "combo" else "ad_single",
        scope_label=scope_label,
        source_bot_token=source_token,
        deliveries=deliveries,
        ttl_hours=AD_SLOT_DURATION_HOURS,
        booking_id=booking_id,
    )
    await mark_ad_booking_live(booking_id, bc_id, delete_at_utc=delete_at)
    _store_broadcast_history(bc_id, {
        "deliveries": deliveries,
        "ids": {},
        "label": bc_label,
        "sent": sent,
        "bot_token": source_token,
        "mode": "all" if pkg_type == "combo" else "single",
        "scope_label": scope_label,
        "booking_id": booking_id,
        "delete_at": delete_at.isoformat(),
    })

    elapsed = _time.monotonic() - t_start
    per_bot_log = ", ".join(
        f"{blbl}=sent:{sent_by_bot.get(blbl, 0)}/fail:{failed_by_bot.get(blbl, 0)}"
        for blbl in dict.fromkeys(list(sent_by_bot.keys()) + list(failed_by_bot.keys()))
    ) or "none"
    logger.info(
        "✅ [AdBroadcast %s / %s] DONE messages_sent=%d unique_users=%d failed=%d elapsed=%.2fs auto_delete='%s' [%s]",
        booking_id, bc_id, sent, len(reached_uids), failed, elapsed, format_ist(delete_at), per_bot_log,
    )

    breakdown_lines = "\n".join(
        f"  • {html.escape(blbl)}: <code>{cnt}</code>"
        for blbl, cnt in sent_by_bot.items()
    )
    breakdown_block = f"\n{breakdown_lines}" if breakdown_lines else ""
    warn_line = f"\n⚠️ {html.escape(cross_bot_warning)}\n" if cross_bot_warning else ""

    # Notify Advertiser & Admin via @Videos69_Broadcast_bot
    if source_bot is not None:
        try:
            await source_bot.send_message(
                chat_id=booking["user_id"],
                text=(
                    f"🚀 <b>Your Promotion is Now LIVE!</b>\n\n"
                    f"🆔 <b>Booking ID:</b> <code>{html.escape(booking_id)}</code>\n"
                    f"📢 <b>Scope:</b> {html.escape(scope_label)}\n"
                    f"📬 <b>Messages Sent:</b> <code>{sent}</code>{breakdown_block}\n"
                    f"⏰ <b>Auto-Delete After {AD_SLOT_DURATION_HOURS}h:</b> {html.escape(format_ist(delete_at))}\n\n"
                    "Thank you for promoting with us! 🎉"
                ),
                parse_mode='HTML',
                disable_web_page_preview=True,
            )
        except Exception as exc:
            logger.warning("⚠️ [AdBroadcast %s] Could not notify advertiser %d: %s", booking_id, booking["user_id"], exc)

        try:
            del_btn = InlineKeyboardMarkup([
                [InlineKeyboardButton("🗑️ Delete Early", callback_data=f"admin_delete_bc_{bc_id}")]
            ])
            await source_bot.send_message(
                chat_id=ADMIN_USER_ID,
                text=(
                    f"✅ <b>Scheduled Ad Broadcast Complete!</b>\n\n"
                    f"🆔 <b>Booking ID:</b> <code>{html.escape(booking_id)}</code>\n"
                    f"👤 <b>Advertiser:</b> {html.escape(booking.get('first_name') or 'User')} "
                    f"({html.escape(booking.get('username') or str(booking['user_id']))})\n"
                    f"📢 <b>Scope:</b> {html.escape(scope_label)}\n"
                    f"📬 <b>Sent:</b> <code>{sent}</code> (unique: <code>{len(reached_uids)}</code>){breakdown_block}\n"
                    f"❌ <b>Failed:</b> <code>{failed}</code>\n"
                    f"⏰ <b>Auto-Delete ({AD_SLOT_DURATION_HOURS}h):</b> {html.escape(format_ist(delete_at))}\n"
                    f"{warn_line}"
                ),
                parse_mode='HTML',
                reply_markup=del_btn,
                disable_web_page_preview=True,
            )
        except Exception as exc:
            logger.warning("⚠️ [AdBroadcast %s] Could not notify admin: %s", booking_id, exc)

    return {"ok": True, "bc_id": bc_id, "sent": sent, "unique": len(reached_uids), "failed": failed}


async def _process_scheduled_broadcast_tick(now_utc: datetime | None = None) -> dict:
    """Single scheduler tick: execute due approved ads and 24-hour broadcast auto-deletions."""
    ref_now = now_utc or _now_utc()
    ads_sent = 0
    auto_deleted = 0

    # 1. Execute any approved ad bookings whose scheduled_start_utc has arrived
    due_ads = await claim_due_approved_bookings(now_utc=ref_now)
    for booking in due_ads:
        try:
            res = await _execute_approved_ad_booking(booking)
            if res.get("ok"):
                ads_sent += 1
        except Exception as exc:
            logger.error("❌ [AdBroadcast %s] Unexpected execution error: %s", booking.get("booking_id"), exc)
            await mark_ad_booking_failed(booking["booking_id"], str(exc))

    # 2. Auto-delete any broadcasts (/broadcast, /post, or live ads) older than 24 hours
    due_dels = await claim_due_broadcast_deletions(now_utc=ref_now)
    if due_dels:
        bots_by_token = _get_fleet_bots_by_token()
        notify_bot, _ = _get_broadcast_only_bot_obj()
        for rec in due_dels:
            bc_id = rec["bc_id"]
            bc_label = rec.get("label") or bc_id
            deliveries = rec.get("deliveries") or []
            deleted, failed, elapsed = await _delete_broadcast_deliveries(
                bc_id=bc_id,
                bc_label=bc_label,
                deliveries=deliveries,
                bots_by_token=bots_by_token,
                log_tag="AutoDelete24h",
            )
            await mark_broadcast_deleted(bc_id)
            _broadcast_history.pop(bc_id, None)
            auto_deleted += 1

            booking_id = rec.get("booking_id")
            if booking_id:
                await mark_ad_booking_completed(booking_id)
                booking = await get_ad_booking(booking_id)
                if booking and notify_bot is not None:
                    try:
                        await notify_bot.send_message(
                            chat_id=booking["user_id"],
                            text=(
                                f"⏰ <b>24-Hour Promotion Completed</b>\n\n"
                                f"🆔 <b>Booking ID:</b> <code>{html.escape(booking_id)}</code>\n"
                                f"🗑️ Your promotion has completed its 24-hour run and was automatically removed from all bots.\n\n"
                                "Tap /start anytime to book your next slot! 🚀"
                            ),
                            parse_mode='HTML',
                        )
                    except Exception:
                        pass

            if notify_bot is not None:
                try:
                    await notify_bot.send_message(
                        chat_id=ADMIN_USER_ID,
                        text=(
                            f"🧹 <b>24-Hour Auto-Delete Completed</b>\n\n"
                            f"📣 <b>Broadcast:</b> {html.escape(bc_label)} [<code>{html.escape(rec.get('scope_label') or '')}</code>]\n"
                            f"🗑️ <b>Deleted:</b> <code>{deleted}</code> chats | ⚠️ <b>Failed:</b> <code>{failed}</code>\n"
                            f"⏱️ <b>Elapsed:</b> <code>{elapsed:.1f}s</code>"
                        ),
                        parse_mode='HTML',
                    )
                except Exception:
                    pass

    return {"ads_sent": ads_sent, "auto_deleted": auto_deleted}


async def _broadcast_and_ad_scheduler_loop() -> None:
    """Fleet background task polling every 15s for due scheduled ads & 24h broadcast auto-deletes."""
    logger.info(
        "⏰ Broadcast scheduler started (24h auto-delete TTL=%dh, ad slot duration=%dh)",
        BROADCAST_TTL_HOURS, AD_SLOT_DURATION_HOURS,
    )
    while True:
        try:
            await _process_scheduled_broadcast_tick()
        except asyncio.CancelledError:
            logger.info("🛑 Broadcast scheduler stopped.")
            break
        except Exception as exc:
            logger.warning("⚠️ Broadcast scheduler tick error: %s", exc)
        await asyncio.sleep(15)


async def admin_delete_broadcast_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Admin-only: delete a specific broadcast/post using the exact bot that sent each message."""

    # ── INLINE BUTTON PATH ──
    if update.callback_query:
        query = update.callback_query
        await query.answer()
        if not _is_admin(query.from_user.id):
            await query.answer("⛔ Not authorized.", show_alert=True)
            return

        bc_id = query.data.replace('admin_delete_bc_', '', 1)
        bc = _broadcast_history.get(bc_id)
        booking_id = bc.get("booking_id") if bc else None
        if not bc:
            db_rec = await get_broadcast_record_with_deliveries(bc_id)
            if db_rec and db_rec.get("status") != "deleted":
                bc = {
                    "label": db_rec["label"],
                    "deliveries": db_rec["deliveries"],
                    "bot_token": db_rec.get("source_bot_token", ""),
                    "booking_id": db_rec.get("booking_id"),
                }
                booking_id = db_rec.get("booking_id")
        if not bc:
            await query.message.edit_text(
                "⚠️ This broadcast/post has already been deleted."
            )
            return

        bc_label = bc['label']
        cur_tok = _get_bot_token(context)
        deliveries: list[tuple[str, int, int]] = list(bc.get('deliveries') or [])
        if not deliveries and bc.get('ids'):
            legacy_tok = bc.get('bot_token') or cur_tok
            deliveries = [(legacy_tok, uid, mid) for uid, mid in bc['ids'].items()]

        bots_by_token = _get_fleet_bots_by_token(context)

        try:
            await query.message.edit_text(
                f"⏳ Deleting ‘<b>{html.escape(bc_label)}</b>’ from <code>{len(deliveries)}</code> chats "
                f"({BROADCAST_RATE_PER_SEC}/sec per bot)…",
                parse_mode='HTML',
            )
        except Exception:
            pass

        deleted, failed, _ = await _delete_broadcast_deliveries(
            bc_id=bc_id,
            bc_label=bc_label,
            deliveries=deliveries,
            bots_by_token=bots_by_token,
            log_tag="DeleteBroadcast",
        )
        _broadcast_history.pop(bc_id, None)
        await mark_broadcast_deleted(bc_id)
        if booking_id:
            await mark_ad_booking_completed(booking_id)

        try:
            await query.message.edit_text(
                f"✅ <b>Broadcast ‘{html.escape(bc_label)}’ Deleted!</b>\n\n"
                f"  🗑️ Deleted from: <code>{deleted}</code> chats\n"
                f"  ⚠️ Could not delete: <code>{failed}</code> (already gone, expired, or bot offline)",
                parse_mode='HTML',
            )
        except Exception:
            pass
        return

    # ── COMMAND PATH: /deletebroadcast ──
    if not _is_admin(update.effective_user.id):
        await update.message.reply_text("⛔ You are not authorized to use this command.")
        return

    cur_tok = _get_bot_token(context)
    merged: dict[str, dict] = {}
    for rec in await get_active_broadcast_records(limit=20):
        merged[rec["bc_id"]] = {
            "label": rec["label"],
            "scope_label": rec["scope_label"],
            "mode": rec["mode"],
            "sent": rec["sent_count"],
            "bot_token": rec["source_bot_token"],
            "delete_at": rec["delete_at"],
        }
    for bc_id, bc in list(_broadcast_history.items()):
        if bc_id not in merged:
            merged[bc_id] = bc

    matching_bcs = [
        (bc_id, bc)
        for bc_id, bc in merged.items()
        if (
            bc.get('mode') in ('all', 'ad_combo', 'ad_single')
            or not bc.get('bot_token')
            or bc.get('bot_token') == cur_tok
            or bc.get('target_token') == cur_tok
        )
    ]

    if not matching_bcs:
        await update.message.reply_text(
            "⚠️ No active broadcasts or posts to delete.\n"
            "Send one first using /broadcast or /post."
        )
        return

    text = "🗑️ <b>Select an active broadcast or post to delete:</b>\n\n"
    keyboard = []
    for bc_id, bc in matching_bcs:
        label = bc.get('label', bc_id)
        scope = bc.get('scope_label', 'All Bots' if bc.get('mode') == 'all' else 'This Bot')
        sent = bc.get('sent', len(bc.get('deliveries') or bc.get('ids') or []))
        del_note = ""
        if bc.get("delete_at"):
            try:
                del_dt = datetime.fromisoformat(str(bc["delete_at"]))
                del_note = f" · auto-del {format_ist(del_dt)}"
            except Exception:
                pass
        text += f"  • <b>{html.escape(label)}</b> [{html.escape(scope)}] — <code>{sent}</code> msgs{html.escape(del_note)}\n"
        keyboard.append([
            InlineKeyboardButton(
                f"🗑️ Delete ‘{label}’ ({scope})",
                callback_data=f'admin_delete_bc_{bc_id}'
            )
        ])

    await update.message.reply_text(
        text,
        parse_mode='HTML',
        reply_markup=InlineKeyboardMarkup(keyboard),
    )


# ══════════════════════════════════════════════════════════════════════════════
#  SELF-SERVE AD SLOT BOOKING, PHONEPE GIFT CARD PAYMENT & ADMIN APPROVAL
#  (Active on @Videos69_Broadcast_bot)
# ══════════════════════════════════════════════════════════════════════════════

def _mask_gift_card(card_number: str) -> str:
    digits = re.sub(r"\D", "", str(card_number or ""))
    if len(digits) <= 4:
        return "****"
    return f"XXXX-XXXX-XXXX-{digits[-4:]}"


async def _reply_or_edit(update: Update, text: str, reply_markup=None, parse_mode: str = "HTML"):
    """Edit callback message when triggered via button, otherwise reply to command/message."""
    if update.callback_query and update.callback_query.message:
        try:
            return await update.callback_query.message.edit_text(
                text,
                parse_mode=parse_mode,
                reply_markup=reply_markup,
                disable_web_page_preview=True,
            )
        except Exception:
            pass
    msg = update.effective_message
    if msg is not None:
        return await msg.reply_text(
            text,
            parse_mode=parse_mode,
            reply_markup=reply_markup,
            disable_web_page_preview=True,
        )
    return None


async def _render_ad_date_picker(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Render currently booked slot windows + earliest & next available dates (IST)."""
    draft = context.user_data.get("ad_draft") or {}
    target_bots = list(draft.get("target_bots") or [])
    pkg_label = draft.get("package_label", "Promotion")
    amount = int(draft.get("amount_inr") or 0)

    now_utc = _now_utc()
    earliest_ist, active_bookings = await get_earliest_available_start_ist(
        target_bots, now_utc=now_utc, duration_hours=AD_SLOT_DURATION_HOURS
    )

    booked_lines: list[str] = []
    for b in active_bookings[:5]:
        if b.get("start_dt") and b.get("end_dt"):
            booked_lines.append(
                f"  🔒 {html.escape(format_ist(b['start_dt']))} → {html.escape(format_ist(b['end_dt']))}"
            )
    booked_block = (
        "⛔ <b>Already Booked Slot(s):</b>\n" + "\n".join(booked_lines) + "\n\n"
        if booked_lines
        else "🟢 <b>No conflicting slots right now!</b>\n\n"
    )

    # Collect up to 6 upcoming dates (starting at earliest_ist.date()) that have free slots
    today_ist = now_utc.astimezone(timezone(_IST_OFFSET)).date()
    date_buttons: list[InlineKeyboardButton] = []
    scan_date = earliest_ist.date()
    for offset in range(14):
        d = scan_date + timedelta(days=offset)
        avail_times = await get_available_times_for_date_ist(
            target_bots, d, now_utc=now_utc, duration_hours=AD_SLOT_DURATION_HOURS
        )
        if not avail_times:
            continue
        tag = " (Today)" if d == today_ist else (" (Tomorrow)" if d == today_ist + timedelta(days=1) else "")
        date_buttons.append(
            InlineKeyboardButton(
                f"📅 {d.strftime('%d %b')}{tag}",
                callback_data=f"ad_date_{d.isoformat()}",
            )
        )
        if len(date_buttons) >= 6:
            break

    earliest_utc = earliest_ist.astimezone(timezone.utc)
    rows: list[list[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton(
                f"⚡ Earliest: {format_ist(earliest_utc)}",
                callback_data=f"ad_ts_{int(earliest_utc.timestamp())}",
            )
        ]
    ]
    for i in range(0, len(date_buttons), 2):
        rows.append(date_buttons[i:i + 2])
    rows.append([
        InlineKeyboardButton("⬅️ Change Package", callback_data="ad_book_start"),
        InlineKeyboardButton("❌ Cancel", callback_data="ad_book_cancel"),
    ])

    text = (
        "📅 <b>Step 2/4: Choose Advertisement Schedule Slot</b>\n\n"
        f"📦 <b>Package:</b> {html.escape(pkg_label)}\n"
        f"💰 <b>Price:</b> <b>₹{amount:,}</b> | ⏰ <b>Duration:</b> {AD_SLOT_DURATION_HOURS} Hours\n\n"
        f"{booked_block}"
        f"✅ <b>Available from:</b> <b>{html.escape(format_ist(earliest_utc))}</b> onwards\n\n"
        "Tap <b>⚡ Earliest</b>, choose a date below, or type a custom IST date &amp; time\n"
        "<i>(Example: <code>21 Dec 12:30 PM</code>)</i>:"
    )
    await _reply_or_edit(update, text, reply_markup=InlineKeyboardMarkup(rows))
    return _AD_CHOOSE_DATE


async def _send_phonepe_payment_prompt(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Display step-by-step PhonePe Gift Card payment instructions with video guide."""
    draft = context.user_data.get("ad_draft") or {}
    pkg_label = draft.get("package_label", "Promotion")
    amount = int(draft.get("amount_inr") or 0)
    start_dt = datetime.fromisoformat(draft["scheduled_start_utc"])
    end_dt = datetime.fromisoformat(draft["scheduled_end_utc"])

    text = (
        "💳 <b>Step 4/4: Complete Payment via PhonePe Gift Card</b>\n\n"
        f"📦 <b>Package:</b> {html.escape(pkg_label)}\n"
        f"📅 <b>Scheduled Slot:</b> {html.escape(format_ist(start_dt))} → {html.escape(format_ist(end_dt))} ({AD_SLOT_DURATION_HOURS} Hours)\n"
        f"💰 <b>Payable Amount:</b> <b>₹{amount:,}</b>\n\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "🎁 <b>How to Pay (PhonePe Gift Card Steps):</b>\n\n"
        "1️⃣ Open the <b>PhonePe</b> app on your phone 📱\n"
        "2️⃣ Search for <b>\"PhonePe Gift Card\"</b> 🎁\n"
        f"3️⃣ Buy a Gift Card of exact amount <b>₹{amount:,}</b> 💰\n"
        "4️⃣ Copy your <b>16-digit Gift Card Number</b> 🔢 and <b>6-digit PIN</b> 🔑\n"
        "5️⃣ Send your <b>PhonePe Gift Card Number and PIN</b> right here 👇\n\n"
        "🎥 <b>Watch this video</b>\n"
        "👇\n"
        f"{PHONEPE_PAYMENT_VIDEO_URL}\n\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "📩 <b>Give me your PhonePe Gift Card Number and PIN now:</b>\n"
        "<i>Example:</i>\n"
        "<code>1234567890123456</code>\n"
        "<code>123456</code>\n\n"
        "<i>💡 You can send both in one message, or send Card Number first and PIN next.\n"
        "⏳ Broadcast will be sent automatically at your scheduled time once Admin approves your payment!</i>"
    )
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("▶️ Watch Payment Video Guide", url=PHONEPE_PAYMENT_VIDEO_URL)],
        [InlineKeyboardButton("❌ Cancel Booking", callback_data="ad_book_cancel")],
    ])
    msg = update.effective_message
    if msg is not None:
        await msg.reply_text(text, parse_mode="HTML", reply_markup=kb, disable_web_page_preview=False)
    return _AD_PAYMENT_DETAILS


async def _finalize_ad_booking_submission(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Create DB booking, notify advertiser, and forward preview + PhonePe details to Admin."""
    user = update.effective_user
    draft = context.user_data.get("ad_draft") or {}
    cur_tok = _get_bot_token(context)
    start_dt = datetime.fromisoformat(draft["scheduled_start_utc"])

    ok, err_msg, booking = await create_ad_booking(
        user_id=user.id,
        username=user.username,
        first_name=user.first_name or "",
        package_type=draft["package_type"],
        target_bots=list(draft["target_bots"]),
        total_users_snapshot=int(draft.get("total_users_snapshot") or 0),
        amount_inr=int(draft.get("amount_inr") or 0),
        scheduled_start_utc=start_dt,
        source_bot_token=cur_tok,
        ad_chat_id=int(draft["ad_chat_id"]),
        ad_message_id=int(draft["ad_message_id"]),
        ad_payload=draft["ad_payload"],
        gift_card_number=draft["gift_card_number"],
        gift_card_pin=draft["gift_card_pin"],
        duration_hours=AD_SLOT_DURATION_HOURS,
    )

    if not ok or booking is None:
        # Keep draft (incl. ad & gift card) so user only picks a new free slot!
        if update.effective_message:
            await update.effective_message.reply_text(
                f"⚠️ <b>That slot was just booked by someone else!</b>\n\n"
                f"{html.escape(err_msg)}\n\n"
                "Your ad message &amp; PhonePe details are saved — please pick the next available slot below 👇",
                parse_mode="HTML",
            )
        return await _render_ad_date_picker(update, context)

    context.user_data.pop("ad_draft", None)
    context.user_data.pop("_ad_booking_active", None)

    booking_id = booking["booking_id"]
    pkg_label = draft.get("package_label", "Promotion")
    amount = int(booking["amount_inr"])
    s_str = format_ist(booking["start_dt"])
    e_str = format_ist(booking["end_dt"])

    logger.info(
        "📝 [AdBooking %s] SUBMITTED user=%d pkg=%s bots=%d amount=₹%d start='%s'",
        booking_id, user.id, booking["package_type"], len(booking["target_bots"]), amount, s_str,
    )

    user_kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("📋 View My Bookings", callback_data="ad_my_bookings")],
        [InlineKeyboardButton("📩 Contact Admin", url=f"https://t.me/{PROMO_ADMIN_BOT_USERNAME}")],
    ])
    if update.effective_message:
        await update.effective_message.reply_text(
            "✅ <b>Booking Submitted for Admin Verification!</b>\n\n"
            f"🆔 <b>Booking ID:</b> <code>{html.escape(booking_id)}</code>\n"
            f"📦 <b>Package:</b> {html.escape(pkg_label)}\n"
            f"📅 <b>Scheduled Slot:</b> {html.escape(s_str)} → {html.escape(e_str)} ({AD_SLOT_DURATION_HOURS} Hours)\n"
            f"💰 <b>Amount:</b> <b>₹{amount:,}</b>\n"
            f"💳 <b>Gift Card:</b> <code>{html.escape(_mask_gift_card(booking['gift_card_number']))}</code>\n"
            f"📌 <b>Status:</b> ⏳ Pending Admin Approval\n\n"
            "🚀 Once Admin verifies your PhonePe Gift Card &amp; approves, your ad will be "
            "<b>broadcasted automatically at your scheduled time</b> and stay live for 24 hours!",
            parse_mode="HTML",
            reply_markup=user_kb,
            disable_web_page_preview=True,
        )

    # Forward exact ad preview + full PhonePe Gift Card details to Admin inside @Videos69_Broadcast_bot
    bots_display = ", ".join(f"@{b.lstrip('@')}" for b in booking["target_bots"])
    user_disp = f"@{user.username}" if user.username else f"UID {user.id}"
    admin_kb = InlineKeyboardMarkup([
        [
            InlineKeyboardButton("✅ Approve & Schedule", callback_data=f"ad_admin_approve_{booking_id}"),
            InlineKeyboardButton("❌ Reject", callback_data=f"ad_admin_reject_{booking_id}"),
        ]
    ])
    admin_card = (
        "🆕 <b>NEW AD BOOKING — PAYMENT APPROVAL REQUIRED</b>\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        f"🆔 <b>Booking ID:</b> <code>{html.escape(booking_id)}</code>\n"
        f"👤 <b>User:</b> {html.escape(user.first_name or 'User')} ({html.escape(user_disp)}) | <code>{user.id}</code>\n"
        f"📦 <b>Package:</b> {html.escape(pkg_label)}\n"
        f"🤖 <b>Target Bot(s):</b> <code>{html.escape(bots_display)}</code>\n"
        f"📅 <b>Schedule:</b> <b>{html.escape(s_str)}</b> → <b>{html.escape(e_str)}</b> ({AD_SLOT_DURATION_HOURS}h)\n"
        f"💰 <b>Amount:</b> <b>₹{amount:,}</b>\n\n"
        "💳 <b>PhonePe Gift Card Details:</b>\n"
        f"  🔢 <b>Card Number:</b> <code>{html.escape(booking['gift_card_number'])}</code>\n"
        f"  🔑 <b>PIN:</b> <code>{html.escape(booking['gift_card_pin'])}</code>\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "👆 <i>Ad message preview is shown directly above.</i>\n"
        "Tap <b>✅ Approve &amp; Schedule</b> only after redeeming the PhonePe Gift Card."
    )
    try:
        try:
            await context.bot.copy_message(
                chat_id=ADMIN_USER_ID,
                from_chat_id=booking["ad_chat_id"],
                message_id=booking["ad_message_id"],
            )
        except Exception as copy_exc:
            logger.warning("⚠️ [AdBooking %s] Could not copy ad preview to admin: %s", booking_id, copy_exc)
        sent_admin = await context.bot.send_message(
            chat_id=ADMIN_USER_ID,
            text=admin_card,
            parse_mode="HTML",
            reply_markup=admin_kb,
            disable_web_page_preview=True,
        )
        await set_ad_booking_admin_message(booking_id, ADMIN_USER_ID, sent_admin.message_id)
    except Exception as admin_exc:
        logger.warning("⚠️ [AdBooking %s] Failed sending approval card to admin: %s", booking_id, admin_exc)

    # Also ping @videos69_Admin_Bot so admin gets alerted immediately
    try:
        ping_html = (
            "🆕 <b>New Promotion Booking Waiting Approval</b>\n"
            f"🆔 <code>{html.escape(booking_id)}</code> | 💰 <b>₹{amount:,}</b>\n"
            f"📅 {html.escape(s_str)}\n"
            f"👤 {html.escape(user.first_name or 'User')} ({html.escape(user_disp)})\n"
            "👉 Open <b>@Videos69_Broadcast_bot</b> (or run <code>/bookings</code>) to preview &amp; Approve/Reject."
        )
        sess = await _get_http_session()
        asyncio.create_task(send_admin_bot_alert(ping_html, session=sess))
    except Exception:
        pass

    return ConversationHandler.END


async def ad_book_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Entry point (button 'ad_book_start' or /book): choose promotion package on @Videos69_Broadcast_bot."""
    if not _is_broadcast_only_bot(context):
        return ConversationHandler.END

    if update.callback_query:
        await update.callback_query.answer()

    promo_bots = _get_promo_rate_card_bots()
    counts = await get_bot_user_counts(promo_bots)

    total_users = 0
    bot_entries: list[tuple[str, int, int]] = []
    for uname in promo_bots:
        cnt = int(counts.get(f"@{uname.lower()}", 0))
        total_users += cnt
        bot_entries.append((uname, cnt, _calc_ten_percent_rupees(cnt)))

    combo_orig = _calc_ten_percent_rupees(total_users)
    combo_disc = _calc_ten_percent_rupees(combo_orig)

    context.user_data["_ad_booking_active"] = True
    context.user_data["ad_draft"] = {
        "promo_snapshot": {
            "bots": bot_entries,
            "total_users": total_users,
            "combo_orig": combo_orig,
            "combo_disc": combo_disc,
        }
    }

    rows: list[list[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton(
                f"🔥 ALL {len(promo_bots)} BOTS COMBO — ₹{combo_disc:,} (90% OFF!)",
                callback_data="ad_pkg_combo",
            )
        ]
    ]
    for idx, (uname, cnt, price) in enumerate(bot_entries):
        rows.append([
            InlineKeyboardButton(
                f"{idx + 1}. @{uname} — {cnt:,} users | ₹{price:,}",
                callback_data=f"ad_pkg_bot_{idx}",
            )
        ])
    rows.append([InlineKeyboardButton("❌ Cancel", callback_data="ad_book_cancel")])

    text = (
        "📅 <b>Step 1/4: Choose Your Promotion Package</b>\n\n"
        f"🔥 <b>ALL {len(promo_bots)} BOTS COMBO:</b> {total_users:,} total users — "
        f"<s>₹{combo_orig:,}</s> <b>₹{combo_disc:,} ONLY!</b> (90% OFF 🎉)\n"
        f"⏰ <b>Duration:</b> {AD_SLOT_DURATION_HOURS} Hours (auto-deletes after {AD_SLOT_DURATION_HOURS}h)\n\n"
        "Tap a package below to check available time slots 👇"
    )
    await _reply_or_edit(update, text, reply_markup=InlineKeyboardMarkup(rows))
    return _AD_CHOOSE_PACKAGE


async def ad_book_choose_package(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Handle package selection button and display available date slots."""
    query = update.callback_query
    await query.answer()

    draft = context.user_data.setdefault("ad_draft", {})
    snap = draft.get("promo_snapshot")
    if not snap:
        return await ad_book_start(update, context)

    data = query.data or ""
    if data == "ad_pkg_combo":
        bots_list = [b[0] for b in snap["bots"]]
        draft["package_type"] = "combo"
        draft["package_label"] = f"🔥 ALL {len(bots_list)} BOTS COMBO ({snap['total_users']:,} users)"
        draft["target_bots"] = bots_list
        draft["total_users_snapshot"] = int(snap["total_users"])
        draft["amount_inr"] = int(snap["combo_disc"])
    elif data.startswith("ad_pkg_bot_"):
        try:
            idx = int(data.replace("ad_pkg_bot_", "", 1))
            uname, cnt, price = snap["bots"][idx]
        except Exception:
            return await ad_book_start(update, context)
        draft["package_type"] = "single"
        draft["package_label"] = f"@{uname} ({cnt:,} users)"
        draft["target_bots"] = [uname]
        draft["total_users_snapshot"] = int(cnt)
        draft["amount_inr"] = int(price)
    else:
        return _AD_CHOOSE_PACKAGE

    return await _render_ad_date_picker(update, context)


async def ad_book_choose_date(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Handle tapping a date button: list ONLY non-overlapping time slots on that date."""
    query = update.callback_query
    await query.answer()
    data = query.data or ""

    if data == "ad_back_dates":
        return await _render_ad_date_picker(update, context)

    draft = context.user_data.get("ad_draft") or {}
    target_bots = list(draft.get("target_bots") or [])
    if not target_bots:
        return await ad_book_start(update, context)

    try:
        date_str = data.replace("ad_date_", "", 1)
        chosen_date = datetime.strptime(date_str, "%Y-%m-%d").date()
    except Exception:
        return await _render_ad_date_picker(update, context)

    now_utc = _now_utc()
    avail_times = await get_available_times_for_date_ist(
        target_bots, chosen_date, now_utc=now_utc, duration_hours=AD_SLOT_DURATION_HOURS
    )
    if not avail_times:
        await query.answer("⚠️ All slots on this date are booked. Choose another date!", show_alert=True)
        return await _render_ad_date_picker(update, context)

    # Check if an earlier booking ended on this date so we explicitly note 'from X onwards'
    active_bookings = await get_active_slot_bookings(target_bots, now_utc=now_utc)
    booked_note = ""
    ist_tz = timezone(_IST_OFFSET)
    for b in active_bookings:
        if b.get("end_dt"):
            end_ist = b["end_dt"].astimezone(ist_tz)
            if end_ist.date() == chosen_date:
                booked_note = (
                    f"🔒 Earlier slots on <b>{chosen_date.strftime('%d %b')}</b> are booked till "
                    f"<b>{end_ist.strftime('%I:%M %p IST')}</b> — showing available slots from "
                    f"<b>{end_ist.strftime('%I:%M %p IST')}</b> onwards:\n\n"
                )
                break

    time_buttons: list[InlineKeyboardButton] = []
    for dt_ist in avail_times:
        dt_utc = dt_ist.astimezone(timezone.utc)
        time_buttons.append(
            InlineKeyboardButton(
                dt_ist.strftime("%I:%M %p"),
                callback_data=f"ad_ts_{int(dt_utc.timestamp())}",
            )
        )

    rows: list[list[InlineKeyboardButton]] = []
    for i in range(0, len(time_buttons), 3):
        rows.append(time_buttons[i:i + 3])
    rows.append([
        InlineKeyboardButton("⬅️ Back to Dates", callback_data="ad_back_dates"),
        InlineKeyboardButton("❌ Cancel", callback_data="ad_book_cancel"),
    ])

    text = (
        f"🕒 <b>Choose Start Time — {chosen_date.strftime('%d %b %Y')} (IST)</b>\n\n"
        f"{booked_note}"
        f"📦 <b>Package:</b> {html.escape(draft.get('package_label', 'Promotion'))}\n"
        f"⏰ Each slot stays live for <b>{AD_SLOT_DURATION_HOURS} Hours</b>.\n\n"
        "Tap an available time below (or type a custom IST time like "
        f"<code>{chosen_date.strftime('%d %b')} 12:30 PM</code>):"
    )
    await _reply_or_edit(update, text, reply_markup=InlineKeyboardMarkup(rows))
    return _AD_CHOOSE_TIME


async def _confirm_slot_selection(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    start_utc: datetime,
) -> int:
    """Validate selected start_utc, save to draft, and advance to content step (or finalize if re-picking)."""
    draft = context.user_data.get("ad_draft") or {}
    target_bots = list(draft.get("target_bots") or [])
    if not target_bots:
        return await ad_book_start(update, context)

    now_utc = _now_utc()
    if start_utc < now_utc + timedelta(minutes=2):
        earliest_ist, _ = await get_earliest_available_start_ist(
            target_bots, now_utc=now_utc, duration_hours=AD_SLOT_DURATION_HOURS
        )
        warn = (
            f"⚠️ That time is in the past. Earliest available slot is "
            f"<b>{html.escape(format_ist(earliest_ist.astimezone(timezone.utc)))}</b> onwards."
        )
        if update.effective_message:
            await update.effective_message.reply_text(warn, parse_mode="HTML")
        return _AD_CHOOSE_DATE

    avail, conflict = await is_slot_available(
        target_bots, start_utc, duration_hours=AD_SLOT_DURATION_HOURS, now_utc=now_utc
    )
    if not avail:
        c_end = format_ist(conflict["end_dt"]) if conflict and conflict.get("end_dt") else "later"
        c_start = format_ist(conflict["start_dt"]) if conflict and conflict.get("start_dt") else ""
        warn = (
            f"❌ <b>Slot Unavailable!</b>\n\n"
            f"🔒 Booked window: <b>{html.escape(c_start)}</b> → <b>{html.escape(c_end)}</b>\n"
            f"✅ Please select a slot from <b>{html.escape(c_end)}</b> onwards."
        )
        if update.callback_query:
            await update.callback_query.answer("⚠️ That slot was just taken! Choose another.", show_alert=True)
            return await _render_ad_date_picker(update, context)
        if update.effective_message:
            await update.effective_message.reply_text(warn, parse_mode="HTML")
        return _AD_CHOOSE_DATE

    end_utc = start_utc + timedelta(hours=AD_SLOT_DURATION_HOURS)
    draft["scheduled_start_utc"] = start_utc.isoformat()
    draft["scheduled_end_utc"] = end_utc.isoformat()

    # If user already provided ad + gift card (re-selecting after conflict), submit immediately!
    if draft.get("ad_payload") and draft.get("gift_card_number") and draft.get("gift_card_pin"):
        return await _finalize_ad_booking_submission(update, context)

    text = (
        "📝 <b>Step 3/4: Send Your Advertisement Message</b>\n\n"
        f"📦 <b>Package:</b> {html.escape(draft.get('package_label', 'Promotion'))}\n"
        f"📅 <b>Selected Slot:</b> <b>{html.escape(format_ist(start_utc))}</b> → "
        f"<b>{html.escape(format_ist(end_utc))}</b> ({AD_SLOT_DURATION_HOURS} Hours)\n"
        f"💰 <b>Amount:</b> <b>₹{int(draft.get('amount_inr') or 0):,}</b>\n\n"
        "Send the exact promotion message you want broadcasted now 👇\n"
        "✅ Supported: <b>Text, Photo, Video (≤ 20 MB), GIF, or Document</b> "
        "(with caption, emojis &amp; links).\n\n"
        "<i>Send /cancel anytime to abort.</i>"
    )
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("⬅️ Change Slot", callback_data="ad_back_dates")],
        [InlineKeyboardButton("❌ Cancel", callback_data="ad_book_cancel")],
    ])
    await _reply_or_edit(update, text, reply_markup=kb)
    return _AD_SEND_CONTENT


async def ad_book_choose_time(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Handle tapping an available timestamp button (ad_ts_<epoch>)."""
    query = update.callback_query
    await query.answer()
    data = query.data or ""
    try:
        ts = int(data.replace("ad_ts_", "", 1))
        start_utc = datetime.fromtimestamp(ts, tz=timezone.utc)
    except Exception:
        return await _render_ad_date_picker(update, context)
    return await _confirm_slot_selection(update, context, start_utc)


async def ad_book_custom_datetime(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Handle typed custom IST date/time during _AD_CHOOSE_DATE or _AD_CHOOSE_TIME."""
    msg = update.message
    if msg is None:
        return _AD_CHOOSE_DATE
    context.user_data["_ad_booking_handled_mid"] = msg.message_id
    parsed_ist = parse_custom_ist_datetime(msg.text or "", now_utc=_now_utc())
    if parsed_ist is None:
        await msg.reply_text(
            "⚠️ Could not understand that date/time.\n"
            "Please tap a button above or type in IST like:\n"
            "• <code>21 Dec 12:00 PM</code>\n"
            "• <code>22 Dec 06:30 PM</code>\n"
            "• <code>tomorrow 12 PM</code>",
            parse_mode="HTML",
        )
        return _AD_CHOOSE_DATE
    return await _confirm_slot_selection(update, context, parsed_ist.astimezone(timezone.utc))


async def ad_book_receive_content(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Capture user's advertisement payload (text/photo/video/media) and show PhonePe payment steps."""
    msg = update.message
    if msg is None:
        return _AD_SEND_CONTENT
    context.user_data["_ad_booking_handled_mid"] = msg.message_id

    draft = context.user_data.get("ad_draft")
    if not draft or not draft.get("scheduled_start_utc"):
        return await ad_book_start(update, context)

    payload = _BroadcastPayload(msg, context.bot, _get_bot_token(context))
    if payload.file_obj is not None:
        fsize = int(getattr(payload.file_obj, "file_size", None) or 0)
        if fsize > _TELEGRAM_MAX_DOWNLOAD_BYTES:
            await msg.reply_text(
                "⚠️ Your media file is larger than Telegram's <b>20 MB</b> cross-bot limit.\n"
                "Please compress it under 20 MB (or send a photo/text ad) and send it again.",
                parse_mode="HTML",
            )
            return _AD_SEND_CONTENT

    if payload.text is None and payload.media_kind is None:
        await msg.reply_text(
            "⚠️ Please send a <b>text, photo, video (≤ 20 MB), GIF, or document</b> for your advertisement.",
            parse_mode="HTML",
        )
        return _AD_SEND_CONTENT

    draft["ad_chat_id"] = msg.chat_id
    draft["ad_message_id"] = msg.message_id
    draft["ad_payload"] = payload.to_dict()
    return await _send_phonepe_payment_prompt(update, context)


async def ad_book_receive_payment(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Capture user's PhonePe Gift Card Number and PIN (together or in two steps)."""
    msg = update.message
    if msg is None:
        return _AD_PAYMENT_DETAILS
    context.user_data["_ad_booking_handled_mid"] = msg.message_id

    draft = context.user_data.get("ad_draft")
    if not draft or not draft.get("ad_payload"):
        return await ad_book_start(update, context)

    card_no, pin = parse_phonepe_gift_card(msg.text or "")
    if card_no:
        draft["gift_card_number"] = card_no
    if pin:
        draft["gift_card_pin"] = pin

    if draft.get("gift_card_number") and not draft.get("gift_card_pin"):
        await msg.reply_text(
            f"✅ <b>Gift Card Number received:</b> <code>{html.escape(_mask_gift_card(draft['gift_card_number']))}</code>\n\n"
            "🔑 Now please send your <b>6-digit Gift Card PIN</b>:",
            parse_mode="HTML",
        )
        return _AD_PAYMENT_DETAILS

    if not draft.get("gift_card_number"):
        await msg.reply_text(
            "⚠️ Please send a valid <b>PhonePe Gift Card Number (16 digits)</b> and <b>6-digit PIN</b>.\n\n"
            "<i>Example:</i>\n"
            "<code>1234567890123456</code>\n"
            "<code>123456</code>\n\n"
            f"🎥 Need help? Watch: {PHONEPE_PAYMENT_VIDEO_URL}",
            parse_mode="HTML",
        )
        return _AD_PAYMENT_DETAILS

    return await _finalize_ad_booking_submission(update, context)


async def ad_book_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Cancel the ad slot booking wizard cleanly."""
    if update.callback_query:
        await update.callback_query.answer("Booking cancelled.")
    context.user_data.pop("ad_draft", None)
    context.user_data.pop("_ad_booking_active", None)
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("🚀 View Promotion Rate Card", callback_data="ad_show_rate_card")]
    ])
    await _reply_or_edit(
        update,
        "❌ Advertisement booking cancelled.\nTap below or send /start anytime to view the rate card.",
        reply_markup=kb,
    )
    return ConversationHandler.END


async def ad_back_to_rate_card_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not query:
        return
    await query.answer()
    text, kb = await _build_promo_rate_card()
    await _reply_or_edit(update, text, reply_markup=kb)


async def ad_my_bookings_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Show the user's recent promotion bookings & live statuses."""
    query = update.callback_query
    if not query:
        return
    await query.answer()

    bookings = await get_user_ad_bookings(query.from_user.id, limit=8)
    status_badges = {
        "pending_approval": "⏳ Pending Admin Approval",
        "approved": "✅ Approved & Scheduled",
        "broadcasting": "📡 Broadcasting Now...",
        "live": "🚀 LIVE (24h Running)",
        "completed": "🏁 Completed (24h Done)",
        "rejected": "❌ Rejected",
        "failed": "⚠️ Failed — Contact Admin",
    }

    if not bookings:
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("📅 Book Promotion Slot", callback_data="ad_book_start")],
            [InlineKeyboardButton("⬅️ Back to Rate Card", callback_data="ad_show_rate_card")],
        ])
        await _reply_or_edit(
            update,
            "📋 <b>My Promotion Bookings</b>\n\nYou haven't booked any promotion slot yet. Tap below to book now! 🚀",
            reply_markup=kb,
        )
        return

    lines = ["📋 <b>My Promotion Bookings</b>\n"]
    for b in bookings:
        badge = status_badges.get(b["status"], b["status"])
        scope = "All Bots Combo" if b["package_type"] == "combo" else ", ".join(f"@{x}" for x in b["target_bots"])
        lines.append(
            f"🆔 <code>{html.escape(b['booking_id'])}</code> — <b>{html.escape(badge)}</b>\n"
            f"   📦 {html.escape(scope)} | 💰 ₹{int(b['amount_inr']):,}\n"
            f"   📅 {html.escape(format_ist(b['start_dt']))} → {html.escape(format_ist(b['end_dt']))}"
        )
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("📅 Book Another Slot", callback_data="ad_book_start")],
        [InlineKeyboardButton("⬅️ Back to Rate Card", callback_data="ad_show_rate_card")],
    ])
    await _reply_or_edit(update, "\n\n".join(lines), reply_markup=kb)


async def admin_ad_booking_action(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Admin-only callback: approve or reject a pending user ad booking."""
    query = update.callback_query
    if not query:
        return
    if not _is_admin(query.from_user.id):
        await query.answer("⛔ Not authorized.", show_alert=True)
        return

    data = query.data or ""
    if data.startswith("ad_admin_approve_"):
        booking_id = data.replace("ad_admin_approve_", "", 1)
        ok, msg, booking = await approve_ad_booking(booking_id)
        if not ok or booking is None:
            await query.answer(f"⚠️ {msg}", show_alert=True)
            return

        await query.answer("✅ Approved & scheduled!")
        s_str = format_ist(booking["start_dt"])
        e_str = format_ist(booking["end_dt"])
        due_now = bool(booking.get("start_dt") and booking["start_dt"] <= _now_utc())
        logger.info(
            "✅ [AdBooking %s] APPROVED by admin (user=%d amount=₹%d start='%s' due_now=%s)",
            booking_id, booking["user_id"], booking["amount_inr"], s_str, due_now,
        )

        orig_html = query.message.text_html if query.message else ""
        status_footer = (
            "\n\n✅ <b>APPROVED — Broadcasting now (scheduled time already reached)!</b>"
            if due_now
            else f"\n\n✅ <b>APPROVED — Auto-broadcast scheduled for {html.escape(s_str)}</b>"
        )
        try:
            await query.message.edit_text(
                (orig_html or f"Booking <code>{html.escape(booking_id)}</code>") + status_footer,
                parse_mode="HTML",
                disable_web_page_preview=True,
            )
        except Exception:
            pass

        # Notify advertiser
        try:
            user_note = (
                "🚀 Your scheduled time has arrived — your advertisement is being broadcasted across all booked bots right now!"
                if due_now
                else f"⏰ Your advertisement will be <b>broadcasted automatically at {html.escape(s_str)}</b> "
                     f"and stay live until <b>{html.escape(e_str)}</b> ({AD_SLOT_DURATION_HOURS} Hours)."
            )
            await context.bot.send_message(
                chat_id=booking["user_id"],
                text=(
                    f"✅ <b>Payment Approved &amp; Promotion Confirmed!</b>\n\n"
                    f"🆔 <b>Booking ID:</b> <code>{html.escape(booking_id)}</code>\n"
                    f"💰 <b>Amount Verified:</b> <b>₹{int(booking['amount_inr']):,}</b>\n"
                    f"📅 <b>Schedule:</b> {html.escape(s_str)} → {html.escape(e_str)}\n\n"
                    f"{user_note}"
                ),
                parse_mode="HTML",
            )
        except Exception as exc:
            logger.warning("⚠️ [AdBooking %s] Could not notify user on approval: %s", booking_id, exc)

        if due_now:
            asyncio.create_task(_process_scheduled_broadcast_tick())
        return

    if data.startswith("ad_admin_reject_"):
        booking_id = data.replace("ad_admin_reject_", "", 1)
        ok, msg, booking = await reject_ad_booking(booking_id)
        if not ok or booking is None:
            await query.answer(f"⚠️ {msg}", show_alert=True)
            return

        await query.answer("❌ Rejected & slot released.")
        logger.info("❌ [AdBooking %s] REJECTED by admin (slot released)", booking_id)

        orig_html = query.message.text_html if query.message else ""
        try:
            await query.message.edit_text(
                (orig_html or f"Booking <code>{html.escape(booking_id)}</code>")
                + "\n\n❌ <b>REJECTED — Time slot released for other users.</b>",
                parse_mode="HTML",
                disable_web_page_preview=True,
            )
        except Exception:
            pass

        try:
            await context.bot.send_message(
                chat_id=booking["user_id"],
                text=(
                    f"❌ <b>Promotion Booking Not Approved</b>\n\n"
                    f"🆔 <b>Booking ID:</b> <code>{html.escape(booking_id)}</code>\n"
                    "We could not verify your PhonePe Gift Card details.\n\n"
                    f"📩 Please contact @{html.escape(PROMO_ADMIN_BOT_USERNAME)} if you think this is a mistake, "
                    "or tap /start to submit a new booking."
                ),
                parse_mode="HTML",
            )
        except Exception:
            pass


async def admin_bookings_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Admin-only: /bookings — list pending, scheduled, and live ad slot bookings."""
    if not _is_admin(update.effective_user.id):
        await update.message.reply_text("⛔ You are not authorized to use this command.")
        return

    bookings = await get_pending_and_upcoming_bookings(limit=15)
    if not bookings:
        await update.message.reply_text("📭 No pending, scheduled, or live ad bookings right now.")
        return

    lines = ["📅 <b>AD SLOT BOOKINGS (Pending / Scheduled / Live)</b>\n"]
    kb_rows: list[list[InlineKeyboardButton]] = []
    for b in bookings:
        scope = "All Bots" if b["package_type"] == "combo" else ", ".join(f"@{x}" for x in b["target_bots"])
        u_disp = b.get("username") or f"UID {b['user_id']}"
        card_block = (
            f"\n   💳 Card: <code>{html.escape(b['gift_card_number'])}</code> | "
            f"🔑 PIN: <code>{html.escape(b['gift_card_pin'])}</code>"
            if b["status"] == "pending_approval"
            else ""
        )
        lines.append(
            f"🆔 <code>{html.escape(b['booking_id'])}</code> [<b>{html.escape(b['status'].upper())}</b>]\n"
            f"   👤 {html.escape(b.get('first_name') or 'User')} ({html.escape(u_disp)}) | 💰 ₹{int(b['amount_inr']):,}\n"
            f"   📦 {html.escape(scope)} | 📅 {html.escape(format_ist(b['start_dt']))} → {html.escape(format_ist(b['end_dt']))}"
            f"{card_block}"
        )
        if b["status"] == "pending_approval":
            kb_rows.append([
                InlineKeyboardButton(f"✅ Approve {b['booking_id']}", callback_data=f"ad_admin_approve_{b['booking_id']}"),
                InlineKeyboardButton(f"❌ Reject {b['booking_id']}", callback_data=f"ad_admin_reject_{b['booking_id']}"),
            ])

    await update.message.reply_text(
        "\n\n".join(lines),
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(kb_rows) if kb_rows else None,
        disable_web_page_preview=True,
    )


# ──────────────────────────────────────────────────────────────


def _register_bot_handlers(application: Application, fleet_manager: BotFleetManager | None = None, slot=None):
    """Attach all user, admin, and error handlers to a bot Application."""
    application.add_handler(TypeHandler(Update, track_user_action_handler), group=-10)

    application.add_handler(CommandHandler("start", start_command))
    application.add_handler(CommandHandler("help", help_command))

    # ── Admin commands (@Deep12048 only) ──
    application.add_handler(CommandHandler("stats", admin_stats_command))
    application.add_handler(CommandHandler("botstatus", admin_botstatus_command))
    application.add_handler(CommandHandler("bookings", admin_bookings_command))
    application.add_handler(CommandHandler("deletebroadcast", admin_delete_broadcast_command))
    application.add_handler(CommandHandler("cleanvideos", admin_clean_videos_command))
    application.add_handler(CommandHandler("videolikes", admin_video_likes_command))
    application.add_handler(CommandHandler("adminhelp", admin_help_command))

    ad_booking_conv = ConversationHandler(
        entry_points=[
            CallbackQueryHandler(ad_book_start, pattern=r'^ad_book_start$'),
            CommandHandler("book", ad_book_start),
        ],
        states={
            _AD_CHOOSE_PACKAGE: [
                CallbackQueryHandler(ad_book_choose_package, pattern=r'^ad_pkg_(combo|bot_\d+)$'),
                CallbackQueryHandler(ad_book_start, pattern=r'^ad_book_start$'),
            ],
            _AD_CHOOSE_DATE: [
                CallbackQueryHandler(ad_book_choose_date, pattern=r'^ad_date_\d{4}-\d{2}-\d{2}$'),
                CallbackQueryHandler(ad_book_choose_time, pattern=r'^ad_ts_\d+$'),
                CallbackQueryHandler(ad_book_start, pattern=r'^ad_book_start$'),
                MessageHandler(filters.TEXT & ~filters.COMMAND, ad_book_custom_datetime),
            ],
            _AD_CHOOSE_TIME: [
                CallbackQueryHandler(ad_book_choose_time, pattern=r'^ad_ts_\d+$'),
                CallbackQueryHandler(ad_book_choose_date, pattern=r'^ad_back_dates$'),
                MessageHandler(filters.TEXT & ~filters.COMMAND, ad_book_custom_datetime),
            ],
            _AD_SEND_CONTENT: [
                CallbackQueryHandler(ad_book_choose_date, pattern=r'^ad_back_dates$'),
                MessageHandler(filters.ALL & ~filters.COMMAND, ad_book_receive_content),
            ],
            _AD_PAYMENT_DETAILS: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, ad_book_receive_payment),
            ],
        },
        fallbacks=[
            CommandHandler("cancel", ad_book_cancel),
            CallbackQueryHandler(ad_book_cancel, pattern=r'^ad_book_cancel$'),
        ],
        per_user=True,
        allow_reentry=True,
    )
    application.add_handler(ad_booking_conv, group=-1)

    broadcast_conv = ConversationHandler(
        entry_points=[
            CommandHandler("broadcast", admin_broadcast_command),
            CommandHandler("post", admin_post_command),
            CommandHandler("botpost", admin_post_command),
        ],
        states={
            _BROADCAST_WAITING: [
                MessageHandler(
                    filters.ALL & ~filters.COMMAND & filters.User(user_id=ADMIN_USER_ID),
                    handle_broadcast_message
                )
            ],
            _POST_WAITING: [
                MessageHandler(
                    filters.ALL & ~filters.COMMAND & filters.User(user_id=ADMIN_USER_ID),
                    handle_post_message
                )
            ],
        },
        fallbacks=[CommandHandler("cancel", admin_broadcast_cancel)],
        per_user=True,
        allow_reentry=True,
    )
    application.add_handler(broadcast_conv, group=-1)

    application.add_handler(CallbackQueryHandler(
        admin_delete_broadcast_command, pattern=r'^admin_delete_bc_'
    ))
    application.add_handler(CallbackQueryHandler(
        admin_ad_booking_action, pattern=r'^ad_admin_(approve|reject)_'
    ))
    application.add_handler(CallbackQueryHandler(
        ad_my_bookings_callback, pattern=r'^ad_my_bookings$'
    ))
    application.add_handler(CallbackQueryHandler(
        ad_back_to_rate_card_callback, pattern=r'^ad_show_rate_card$'
    ))
    application.add_handler(CallbackQueryHandler(button_callback))

    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_messages))
    application.add_handler(ChatMemberHandler(
        handle_chat_member_update,
        ChatMemberHandler.CHAT_MEMBER
    ))

    if fleet_manager is not None and slot is not None:
        application.add_error_handler(fleet_manager.make_app_error_handler(slot))


def _schedule_bot_jobs(application: Application):
    """Schedule daily admin report job on one bot's job queue."""
    now_utc = _now_utc()
    now_ist = now_utc + _IST_OFFSET

    job_queue = application.job_queue
    next_report_ist = now_ist.replace(hour=23, minute=58, second=0, microsecond=0)
    if now_ist >= next_report_ist:
        next_report_ist += timedelta(days=1)
    seconds_until_report = ((next_report_ist - _IST_OFFSET) - now_utc).total_seconds()

    job_queue.run_repeating(
        send_daily_admin_report,
        interval=86400,
        first=seconds_until_report,
        name='daily_admin_report'
    )
    return now_ist, seconds_until_report


async def _start_single_bot_slot(slot, fleet_manager: BotFleetManager):
    """Initialize, register, schedule, and begin polling one bot Application."""
    global _primary_bot_token, _legacy_cleanup_scheduled
    if slot.slot == 1:
        _primary_bot_token = slot.token

    req = _build_http_request()
    application = (
        Application.builder()
        .token(slot.token)
        .request(req)
        .build()
    )
    slot.application = application
    _register_bot_handlers(application, fleet_manager=fleet_manager, slot=slot)

    # initialize() calls get_me() and validates token immediately
    await application.initialize()
    uname = (getattr(application.bot, "username", None) or slot.hint_username or "").lstrip("@")
    slot.username = uname
    slot.bot_id = getattr(application.bot, "id", None)
    is_bc_only = bool(getattr(slot, "is_broadcast_only", False) or is_broadcast_only_bot_username(uname))
    slot.broadcast_only = is_bc_only

    await register_bot_token(slot.token, uname)

    if not is_bc_only:
        await load_videos_from_channel(
            application,
            channel_identifier=slot.channel_identifier,
            slot_num=slot.slot,
            max_message_id=slot.max_message_id,
        )

        run_legacy_cleanup = not _legacy_cleanup_scheduled
        _legacy_cleanup_scheduled = True
        asyncio.create_task(
            _startup_pending_deletion_cleanup(application, is_primary=run_legacy_cleanup),
            name=f"startup_pending_deletion_cleanup_{slot.slot}"
        )
    else:
        logger.info("📣 [Bot #%d] Broadcast-only bot detected (@%s) — video delivery disabled", slot.slot, uname)

    _schedule_bot_jobs(application)

    await application.start()
    await application.updater.start_polling(
        allowed_updates=Update.ALL_TYPES,
        poll_interval=1.0,
        timeout=30,
        drop_pending_updates=False,
        bootstrap_retries=2,
        error_callback=fleet_manager.make_polling_error_callback(slot),
    )

    if is_bc_only:
        logger.info("📣 [Bot #%d] ONLINE & POLLING (BROADCAST-ONLY): @%s (ID: %s)", slot.slot, uname, slot.bot_id)
        print(f"📣 [Bot #{slot.slot}] ONLINE & POLLING (BROADCAST-ONLY): @{uname} (ID: {slot.bot_id})", flush=True)
    else:
        logger.info("🚀 [Bot #%d] ONLINE & POLLING: @%s (ID: %s)", slot.slot, uname, slot.bot_id)
        print(f"🚀 [Bot #{slot.slot}] ONLINE & POLLING: @{uname} (ID: {slot.bot_id})", flush=True)


async def _async_main():
    """Run all configured bots (1..N) concurrently in one asyncio event loop."""
    global _fleet_manager, _primary_bot_token

    boot_iso = _now_utc().isoformat()
    configs = load_bot_configs()
    if not configs:
        logger.error("❌ No bot tokens configured! Set BOT_TOKENS or BOT_TOKEN_1..BOT_TOKEN_10 (or BOT_TOKEN) in .env")
        print("❌ No bot tokens configured in .env!", flush=True)
        return

    _primary_bot_token = configs[0]["token"]
    await _init_shared_runtime()

    fleet = BotFleetManager(
        configs=configs,
        shared_db_path=SHARED_DB_PATH,
        session_getter=_get_http_session,
    )
    fleet._boot_iso = boot_iso
    _fleet_manager = fleet

    logger.info("🌐 Starting %d bot(s) in single-process fleet...", len(configs))
    print(f"🌐 Starting {len(configs)} bot(s) in single script...", flush=True)

    started = await fleet.start_all(_start_single_bot_slot)

    global _ad_scheduler_task
    _ad_scheduler_task = asyncio.create_task(
        _broadcast_and_ad_scheduler_loop(), name="broadcast_and_ad_scheduler"
    )

    print("=" * 60)
    print(f"✅ FLEET ONLINE: {started}/{len(configs)} bots active & monitored")
    print(f"   Mode: Free Unlimited Watching + {DAILY_DOWNLOAD_LIMIT} Downloads/Day (resets 12:00 AM IST)")
    for s in fleet.slots:
        print(
            f"   Slot #{s.slot}: {s.display_username} | ch={s.channel_identifier} | max_msg_id={s.max_message_id}"
        )
    print(f"   Admin Bot Alerts: @videos69Admin_Bot → UID {ADMIN_USER_ID}")
    print("=" * 60, flush=True)

    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig_name in ("SIGINT", "SIGTERM"):
        sig = getattr(__import__("signal"), sig_name, None)
        if sig is not None:
            try:
                loop.add_signal_handler(sig, stop_event.set)
            except (NotImplementedError, RuntimeError):
                pass

    try:
        await stop_event.wait()
    except (KeyboardInterrupt, asyncio.CancelledError):
        pass
    finally:
        logger.info("🛑 Shutting down bot fleet...")
        await fleet.stop_all()
        await post_shutdown(None)


def main():
    """Start the single-script multi-bot Videos69 system."""
    logger.info("🤖 Starting Videos Bot System...")
    logger.info("=" * 50)

    # Clean up expired data on startup
    logger.info("🧹 Cleaning up expired data...")
    cleanup_expired_data(user_states)

    # Display statistics
    stats = get_stats(user_states)
    logger.info("📊 User Statistics:")
    logger.info("   Total users: %s", stats['total_users'])
    logger.info("   🎬 Total videos watched: %s", stats['total_videos_watched'])
    logger.info("   📈 Avg videos per user: %.1f", stats['avg_videos_per_user'])

    # Start the admin bot in a separate process (Windows only)
    if sys.platform == "win32":
        try:
            logger.info("📱 [1/2] Starting Admin Support Bot...")
            admin_bot_path = os.path.join(os.path.dirname(__file__), "admin_bot.py")
            subprocess.Popen(
                [sys.executable, admin_bot_path],
                creationflags=subprocess.CREATE_NEW_CONSOLE
            )
            logger.info("✅ Admin Bot started successfully!")
        except Exception as e:
            logger.warning("⚠️ Could not start admin bot: %s", e)
            logger.warning("   You can start it manually: python admin_bot.py")
    else:
        logger.info("ℹ️ On Linux, use './start_bots.sh' to start the system")

    logger.info("🎬 [2/2] Starting Multi-Bot Videos69 Fleet...")
    print()

    try:
        asyncio.run(_async_main())
    except KeyboardInterrupt:
        logger.info("🛑 Stopped by KeyboardInterrupt")
    except Exception as e:
        logger.error("=" * 60)
        logger.error("BOT CRASHED with unhandled exception:")
        logger.error("%s", traceback.format_exc())
        logger.error("=" * 60)
        print(f"\n❌ Error starting bot fleet: {e}", flush=True)
        print("\n🔧 Troubleshooting tips:", flush=True)
        print("1. Check your internet connection", flush=True)
        print("2. Verify BOT_TOKENS / BOT_TOKEN_1..10 / BOT_TOKEN in .env", flush=True)
        print("3. Ensure python-telegram-bot and dependencies are installed", flush=True)


if __name__ == '__main__':
    try:
        main()
    except Exception:
        logger.error("FATAL: Bot crashed at top level:")
        logger.error("%s", traceback.format_exc())
        sys.exit(1)
