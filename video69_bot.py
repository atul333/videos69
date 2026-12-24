import os
import html
import io
import random
import json
import subprocess
import sys
import logging
import time as _time
import traceback
from datetime import datetime, timedelta, timezone
from dotenv import load_dotenv, dotenv_values

# ── Force unbuffered output (essential for nohup to capture print() in real-time)
sys.stdout.reconfigure(line_buffering=True)
sys.stderr.reconfigure(line_buffering=True)
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup, ReplyKeyboardRemove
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
    is_shared_db_ready,
    record_user_bot_start,
    record_user_bot_reachable,
    mark_user_bot_status,
    mark_user_bot_status_batch,
    mark_legacy_users_probed_batch,
    get_recently_hinted_pairs,
    record_start_hint_sent_batch,
    get_users_for_bot,
    get_user_bot_routes,
    get_user_bot_routes_with_stats,
    sync_user_action_fast,
    sync_existing_users_batch,
    load_all_shared_users,
    flush_shared_users_batch,
    delete_shared_users_batch,
)
from bot_fleet import load_bot_configs, BotFleetManager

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
# Telegram allows ~30 msg/sec per bot token; cap at 10 users/sec per bot to stay safe.
BROADCAST_RATE_PER_SEC = max(1, int(os.getenv("BROADCAST_RATE_PER_SEC", "10")))
BROADCAST_MIN_INTERVAL = 1.0 / BROADCAST_RATE_PER_SEC  # 0.1s per user per bot
RESTART_HINT_COOLDOWN_MINUTES = max(0, int(os.getenv("RESTART_HINT_COOLDOWN_MINUTES", "60")))
_restart_hint_task: asyncio.Task | None = None
_start_hint_running: bool = False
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
DAILY_DOWNLOAD_LIMIT = max(1, int(os.getenv('DAILY_DOWNLOAD_LIMIT', '100')))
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


def _format_missing_channels(r1: bool, r2: bool, r3: bool) -> str:
    missing = ([] if r1 else ['Channel 1']) + ([] if r2 else ['Channel 2']) + ([] if r3 else ['Channel 3'])
    if len(missing) <= 1:
        return missing[0] if missing else ''
    return ', '.join(missing[:-1]) + ' and ' + missing[-1]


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
    if chat_id is None:
        chat_id = update.effective_chat.id
    if user_id is None:
        user_id = update.effective_user.id
    
    try:
        # FIRST: Check if user is still a member of the mandatory channels
        all_joined, r1, r2, r3 = await check_channel_membership(context, user_id)

        if not all_joined:
            missing_str = _format_missing_channels(r1, r2, r3)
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

    # Check if user is a member of the mandatory channels
    all_joined, r1, r2, r3 = await check_channel_membership(context, user_id)

    if not all_joined:
        missing_str = _format_missing_channels(r1, r2, r3)
        await update.message.reply_text(
            f"👋 Welcome {first_name}!\n\n"
            f"🔒 To use this bot, please join **{missing_str}** first.\n\n"
            f"Click the button(s) below, then tap Verify. 🎬",
            parse_mode='Markdown',
            reply_markup=_build_join_keyboard(r1, r2, r3)
        )
        return
    
    # Welcome message — 100% free watching + 100 downloads/day reset at 12:00 AM IST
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
            missing_str = _format_missing_channels(r1, r2, r3)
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
        # User clicked Download button — enforce shared 100/day download limit (resets 12:00 AM IST)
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
    if _restart_hint_task and not _restart_hint_task.done():
        _restart_hint_task.cancel()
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


async def handle_my_chat_member_update(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Real-time block/unblock tracker: Telegram pushes MY_CHAT_MEMBER whenever a user blocks or restarts a bot."""
    my_cm = update.my_chat_member
    if not my_cm or not my_cm.chat or my_cm.chat.type != "private":
        return
    user = my_cm.from_user
    if not user or user.is_bot:
        return
    bot_uname = _get_bot_username(context)
    if not bot_uname:
        return
    new_status = getattr(my_cm.new_chat_member, "status", "")
    if new_status in ("kicked", "left"):
        await mark_user_bot_status(user.id, bot_uname, "blocked")
        logger.info("🚫 [@%s] User %d blocked/stopped bot — marked blocked in shared DB", bot_uname, user.id)
    elif new_status == "member":
        await mark_user_bot_status(user.id, bot_uname, "active")
        logger.info("✅ [@%s] User %d unblocked/restarted bot — marked active in shared DB", bot_uname, user.id)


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
        "📢 *Broadcasts & Per-Bot Posting*\n"
        f"  /broadcast — Send to ALL bots each user started ({BROADCAST_RATE_PER_SEC}/sec per bot)\n"
        "  /post — Post ONLY in the current bot (only users who started this bot)\n"
        "  /post `<slot|@bot>` — Post ONLY in a specific bot (e.g. `/post 5`)\n"
        f"  /sendstart — Send the compact '/start' Watch Videos hint to all active users ({BROADCAST_RATE_PER_SEC}/sec/bot)\n"
        "  /deletebroadcast — Delete a previously sent broadcast or post\n\n"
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


def _get_active_broadcast_bots(context: ContextTypes.DEFAULT_TYPE) -> list[dict]:
    """Return active fleet bots as dicts, always including context.bot."""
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
            bots.append({
                "slot": int(slot.slot),
                "token": slot.token,
                "username": uname,
                "key": f"@{uname.lower()}" if uname else "",
                "bot": bot_obj,
            })
            seen_tokens.add(slot.token)

    if cur_bot is not None and cur_tok not in seen_tokens:
        cur_slot = _fleet_manager.get_slot_by_token(cur_tok) if (_fleet_manager and cur_tok) else None
        bots.insert(0, {
            "slot": int(cur_slot.slot) if cur_slot else 1,
            "token": cur_tok,
            "username": cur_uname,
            "key": f"@{cur_uname.lower()}" if cur_uname else "",
            "bot": cur_bot,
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
    active_bots = _get_active_broadcast_bots(context)
    bot_list = ", ".join(
        f"@{html.escape(b['username'])}" if b["username"] else f"Slot #{b['slot']}"
        for b in active_bots
    )
    await update.message.reply_text(
        "📣 <b>All-Bots Broadcast Mode</b>\n\n"
        f"🤖 Active bots ({len(active_bots)}): <code>{bot_list}</code>\n"
        f"⚡ Rate limit: <b>{BROADCAST_RATE_PER_SEC} users/sec per bot</b>\n"
        "🔄 Sends via <b>every active bot each user has started</b> "
        "(e.g. if a user started Bot 1 &amp; Bot 5, they receive it in both).\n\n"
        "Send the message to broadcast (<b>text, photo, video, or media</b>).\n"
        "<i>Tip: Use /post to post only in this bot.</i>\n"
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
    blocked_updates: list[tuple[int, str, str]] = []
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
            elif kind == "unreachable" and target["username"]:
                blocked_updates.append((uid, target["username"], "blocked"))
            logger.info("⚠️ [Post %s] %s uid=%d failed (%s): %s", bc_id, bot_disp, uid, kind, exc)

    if blocked_updates:
        await mark_user_bot_status_batch(blocked_updates)
    if deactivated:
        batch_remove_users(deactivated)

    elapsed = _time.monotonic() - t_start
    logger.info(
        "✅ [Post %s] DONE label='%s' target=%s sent=%d failed=%d deactivated_removed=%d elapsed=%.2fs%s",
        bc_id, bc_label, bot_disp, sent, failed, len(deactivated), elapsed,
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
        f"{warn_line}\n"
        f"<i>Post ID: <code>{bc_id}</code></i>\n"
        "Tap below to delete this post from all chats where it was sent.",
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
    active_bots = _get_active_broadcast_bots(context)
    if not active_bots:
        await message.reply_text("⚠️ No active bots available to broadcast from.")
        return ConversationHandler.END

    bots_by_key = {b["key"]: b for b in active_bots if b["key"]}
    bot_by_token: dict[str, dict] = {b["token"]: b for b in active_bots}

    routes, route_stats = await get_user_bot_routes_with_stats(active_only=True)
    excluded_uids = route_stats.get("excluded_uids") or set()
    extra_local = [u for u in get_all_user_ids() if u not in routes and u not in excluded_uids]
    all_uids = list(dict.fromkeys(list(routes.keys()) + extra_local))
    total_users = len(all_uids)
    if not total_users:
        await message.reply_text("⚠️ No active deliverable users in database to broadcast to.")
        return ConversationHandler.END

    # Build per-bot target buckets: every user is added to ALL active bots they started.
    # Users with no active recorded bot yet (legacy) are probed on all active bots.
    buckets: dict[str, list[tuple[int, bool]]] = {b["token"]: [] for b in active_bots}
    legacy_uids: set[int] = set()

    for uid in all_uids:
        known_keys = routes.get(uid, [])
        matched: list[dict] = []
        for k in known_keys:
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
    blocked_updates: list[tuple[int, str, str]] = []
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
        "📣 [Broadcast %s] START label='%s' from=%s kind=%s bots=%d unique_users=%d legacy=%d queued_deliveries=%d rate=%d/s/bot [%s]",
        bc_id, bc_label, src_disp, msg_kind, len(active_bots), total_users, len(legacy_uids),
        total_targets, BROADCAST_RATE_PER_SEC, queue_summary,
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
                    if kind == "unreachable" and entry["username"]:
                        blocked_updates.append((uid, entry["username"], "blocked"))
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

    if blocked_updates:
        await mark_user_bot_status_batch(blocked_updates)
    if legacy_uids:
        await mark_legacy_users_probed_batch(list(legacy_uids))

    to_remove = list(dict.fromkeys(deactivated + blocked_single))
    if to_remove:
        batch_remove_users(to_remove)

    total_elapsed = _time.monotonic() - t_start
    per_bot_log = ", ".join(
        f"{blbl}=sent:{sent_by_bot.get(blbl, 0)}/fail:{failed_by_bot.get(blbl, 0)}"
        for blbl in dict.fromkeys(list(sent_by_bot.keys()) + list(failed_by_bot.keys()))
    ) or "none"
    logger.info(
        "✅ [Broadcast %s] DONE label='%s' messages_sent=%d unique_users=%d failed=%d removed=%d elapsed=%.2fs [%s]%s",
        bc_id, bc_label, sent, len(reached_uids), failed, len(to_remove), total_elapsed, per_bot_log,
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
        f"{warn_line}\n"
        f"<i>Broadcast ID: <code>{bc_id}</code></i>\n"
        "Tap below to delete <b>this</b> broadcast from all bots &amp; chats.",
        parse_mode='HTML',
        reply_markup=delete_btn,
    )
    return ConversationHandler.END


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
        if not bc:
            await query.message.edit_text(
                "⚠️ This broadcast/post is no longer in memory (bot may have restarted)."
            )
            return

        bc_label = bc['label']
        cur_tok = _get_bot_token(context)
        deliveries: list[tuple[str, int, int]] = list(bc.get('deliveries') or [])
        if not deliveries and bc.get('ids'):
            legacy_tok = bc.get('bot_token') or cur_tok
            deliveries = [(legacy_tok, uid, mid) for uid, mid in bc['ids'].items()]

        bots_by_token = {b["token"]: b["bot"] for b in _get_active_broadcast_bots(context)}
        if cur_tok and getattr(context, "bot", None) is not None:
            bots_by_token.setdefault(cur_tok, context.bot)

        try:
            await query.message.edit_text(
                f"⏳ Deleting ‘<b>{html.escape(bc_label)}</b>’ from <code>{len(deliveries)}</code> chats "
                f"({BROADCAST_RATE_PER_SEC}/sec per bot)…",
                parse_mode='HTML',
            )
        except Exception:
            pass

        by_bot: dict[str, list[tuple[int, int]]] = {}
        for tok, uid, mid in deliveries:
            by_bot.setdefault(tok, []).append((uid, mid))

        t_del_start = _time.monotonic()
        logger.info(
            "🗑️ [DeleteBroadcast %s] START label='%s' messages=%d bots=%d rate=%d/s/bot",
            bc_id, bc_label, len(deliveries), len(by_bot), BROADCAST_RATE_PER_SEC,
        )

        deleted = 0
        failed = 0

        async def _delete_bucket(tok: str, items: list[tuple[int, int]]) -> None:
            nonlocal deleted, failed
            bot_obj = bots_by_token.get(tok)
            bot_lbl = getattr(bot_obj, "username", None) or f"tok={tok[:8]}"
            if bot_obj is None:
                failed += len(items)
                logger.warning("⚠️ [DeleteBroadcast %s] Bot %s offline — skipped %d message(s)", bc_id, bot_lbl, len(items))
                return
            b_del = 0
            b_fail = 0
            for uid, mid in items:
                try:
                    await _call_bot_with_rate_limit(
                        tok,
                        lambda bot_obj=bot_obj, uid=uid, mid=mid: bot_obj.delete_message(chat_id=uid, message_id=mid),
                        log_label=f"DeleteBroadcast {bc_id} @{bot_lbl}",
                    )
                    deleted += 1
                    b_del += 1
                except Exception:
                    failed += 1
                    b_fail += 1
            logger.info(
                "🗑️ [DeleteBroadcast %s] BOT DONE %s deleted=%d failed=%d",
                bc_id, bot_lbl, b_del, b_fail,
            )

        await asyncio.gather(*[_delete_bucket(tok, items) for tok, items in by_bot.items()])
        _broadcast_history.pop(bc_id, None)
        logger.info(
            "✅ [DeleteBroadcast %s] DONE label='%s' deleted=%d failed=%d elapsed=%.2fs",
            bc_id, bc_label, deleted, failed, _time.monotonic() - t_del_start,
        )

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
    matching_bcs = [
        (bc_id, bc)
        for bc_id, bc in list(_broadcast_history.items())
        if (
            bc.get('mode') == 'all'
            or not bc.get('bot_token')
            or bc.get('bot_token') == cur_tok
            or bc.get('target_token') == cur_tok
        )
    ]

    if not matching_bcs:
        await update.message.reply_text(
            "⚠️ No broadcasts or posts in history for this bot.\n"
            "Send one first using /broadcast or /post."
        )
        return

    text = "🗑️ <b>Select a broadcast or post to delete:</b>\n\n"
    keyboard = []
    for bc_id, bc in matching_bcs:
        label = bc.get('label', bc_id)
        scope = bc.get('scope_label', 'All Bots' if bc.get('mode') == 'all' else 'This Bot')
        sent = bc.get('sent', len(bc.get('deliveries') or bc.get('ids') or []))
        text += f"  • <b>{html.escape(label)}</b> [{html.escape(scope)}] — <code>{sent}</code> users\n"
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


# ──────────────────────────────────────────────────────────────


def _register_bot_handlers(application: Application, fleet_manager: BotFleetManager | None = None, slot=None):
    """Attach all user, admin, and error handlers to a bot Application."""
    application.add_handler(TypeHandler(Update, track_user_action_handler), group=-10)

    application.add_handler(CommandHandler("start", start_command))
    application.add_handler(CommandHandler("help", help_command))

    # ── Admin commands (@Deep12048 only) ──
    application.add_handler(CommandHandler("stats", admin_stats_command))
    application.add_handler(CommandHandler("botstatus", admin_botstatus_command))
    application.add_handler(CommandHandler(["sendstart", "starthint"], admin_send_start_hint_command))
    application.add_handler(CommandHandler("deletebroadcast", admin_delete_broadcast_command))
    application.add_handler(CommandHandler("cleanvideos", admin_clean_videos_command))
    application.add_handler(CommandHandler("videolikes", admin_video_likes_command))
    application.add_handler(CommandHandler("adminhelp", admin_help_command))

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
    application.add_handler(CallbackQueryHandler(button_callback))

    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_messages))
    application.add_handler(ChatMemberHandler(
        handle_chat_member_update,
        ChatMemberHandler.CHAT_MEMBER
    ))
    application.add_handler(ChatMemberHandler(
        handle_my_chat_member_update,
        ChatMemberHandler.MY_CHAT_MEMBER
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
    global _primary_bot_token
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

    await register_bot_token(slot.token, uname)

    await load_videos_from_channel(
        application,
        channel_identifier=slot.channel_identifier,
        slot_num=slot.slot,
        max_message_id=slot.max_message_id,
    )

    asyncio.create_task(
        _startup_pending_deletion_cleanup(application, is_primary=(slot.slot == 1)),
        name=f"startup_pending_deletion_cleanup_{slot.slot}"
    )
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

    logger.info("🚀 [Bot #%d] ONLINE & POLLING: @%s (ID: %s)", slot.slot, uname, slot.bot_id)
    print(f"🚀 [Bot #{slot.slot}] ONLINE & POLLING: @{uname} (ID: {slot.bot_id})", flush=True)


async def _send_restart_start_hint(
    fleet: BotFleetManager,
    delay_sec: float = 0.0,
    cooldown_minutes: int = 0,
    notify_bot=None,
    status_msg=None,
) -> dict:
    """Admin on-demand: send compact '/start' hint to all active users across online bots at <=10/s/bot."""
    global _start_hint_running
    if _start_hint_running:
        return {"already_running": True, "sent": 0, "failed": 0, "skipped_blocked": 0, "skipped_recent": 0}
    _start_hint_running = True
    try:
        if delay_sec > 0:
            await asyncio.sleep(delay_sec)

        if not is_shared_db_ready():
            logger.warning("⚠️ [SendStartHint] Shared DB is not ready — skipping send.")
            if status_msg is not None:
                try:
                    await status_msg.edit_text("⚠️ Shared DB is not ready — cannot send /start hint.")
                except Exception:
                    pass
            return {"sent": 0, "failed": 0, "skipped_blocked": 0, "skipped_recent": 0}

        active_bots: list[dict] = []
        for slot in (fleet.slots if fleet else []):
            if slot.status in ("dead", "banned", "stopped"):
                continue
            bot_obj = getattr(getattr(slot, "application", None), "bot", None)
            if bot_obj is None:
                continue
            uname = str(slot.username or slot.hint_username or getattr(bot_obj, "username", "") or "").strip().lstrip("@")
            active_bots.append({
                "slot": int(slot.slot),
                "token": slot.token,
                "username": uname,
                "key": f"@{uname.lower()}" if uname else "",
                "bot": bot_obj,
            })

        if not active_bots:
            if status_msg is not None:
                try:
                    await status_msg.edit_text("⚠️ No active online video bots available.")
                except Exception:
                    pass
            return {"sent": 0, "failed": 0, "skipped_blocked": 0, "skipped_recent": 0}

        eff_cooldown = max(0, int(cooldown_minutes or 0))
        recently_hinted = await get_recently_hinted_pairs(cooldown_minutes=eff_cooldown) if eff_cooldown > 0 else set()

        routes, route_stats = await get_user_bot_routes_with_stats(active_only=True)
        skipped_blocked = int(route_stats.get("skipped_blocked_pairs") or 0)
        all_uids = list(routes.keys())

        bots_by_key = {b["key"]: b for b in active_bots if b["key"]}
        bot_by_token = {b["token"]: b for b in active_bots}
        buckets: dict[str, list[tuple[int, bool]]] = {b["token"]: [] for b in active_bots}
        legacy_uids: set[int] = set()
        skipped_recent = 0

        for uid in all_uids:
            known_keys = routes.get(uid, [])
            matched: list[dict] = []
            for k in known_keys:
                entry = bots_by_key.get(k)
                if entry is not None and entry not in matched:
                    matched.append(entry)
            if matched:
                for entry in matched:
                    if (uid, entry["key"]) in recently_hinted:
                        skipped_recent += 1
                        continue
                    buckets[entry["token"]].append((uid, False))
            else:
                legacy_uids.add(uid)
                for entry in active_bots:
                    if (uid, entry["key"]) in recently_hinted:
                        skipped_recent += 1
                        continue
                    buckets[entry["token"]].append((uid, True))

        total_queued = sum(len(v) for v in buckets.values())
        if total_queued == 0:
            logger.info(
                "🎬 [SendStartHint] Nothing to send (pre_skipped_blocked=%d, skipped_already_sent=%d)",
                skipped_blocked, skipped_recent,
            )
            if status_msg is not None:
                try:
                    await status_msg.edit_text(
                        f"ℹ️ No active users queued to send (pre-skipped blocked: <code>{skipped_blocked:,}</code>).",
                        parse_mode="HTML",
                    )
                except Exception:
                    pass
            return {"sent": 0, "failed": 0, "skipped_blocked": skipped_blocked, "skipped_recent": skipped_recent}

        hint_text = "🎬 Want to watch videos? Press /start or tap below 👇"
        hint_kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("🎬 Watch Videos", callback_data="next_video")]
        ])

        def _lbl(entry: dict) -> str:
            return f"@{entry['username']}" if entry["username"] else f"Slot #{entry['slot']}"

        queue_summary = ", ".join(
            f"{_lbl(bot_by_token[tok])}={len(items)}" for tok, items in buckets.items() if items
        )
        logger.info(
            "🎬 [SendStartHint] START bots=%d active_users=%d legacy=%d pre_skipped=%d skipped_recent=%d queued=%d rate=%d/s/bot [%s]",
            len(active_bots), len(all_uids), len(legacy_uids), skipped_blocked, skipped_recent,
            total_queued, BROADCAST_RATE_PER_SEC, queue_summary,
        )

        t0 = _time.monotonic()
        sent = 0
        failed = 0
        reached_uids: set[int] = set()
        deactivated: list[int] = []
        blocked_updates: list[tuple[int, str, str]] = []
        hinted_pairs: list[tuple[int, str]] = []
        sent_by_bot: dict[str, int] = {}
        failed_by_bot: dict[str, int] = {}

        async def _run_bot(bot_tok: str, items: list[tuple[int, bool]]) -> None:
            nonlocal sent, failed
            entry = bot_by_token[bot_tok]
            lbl = _lbl(entry)
            bot_obj = entry["bot"]
            b_sent = 0
            b_fail = 0
            b_t0 = _time.monotonic()
            for uid, is_legacy in items:
                try:
                    await _call_bot_with_rate_limit(
                        bot_tok,
                        lambda b=bot_obj, uid=uid: b.send_message(
                            chat_id=uid,
                            text=hint_text,
                            parse_mode="HTML",
                            reply_markup=hint_kb,
                        ),
                        log_label=f"SendStartHint {lbl}",
                    )
                    sent += 1
                    b_sent += 1
                    reached_uids.add(uid)
                    if entry["username"]:
                        hinted_pairs.append((uid, entry["username"]))
                    if b_sent % 50 == 0:
                        logger.info("🎬 [SendStartHint] PROGRESS %s sent=%d/%d failed=%d", lbl, b_sent, len(items), b_fail)
                    if is_legacy and entry["username"]:
                        await record_user_bot_reachable(uid, entry["username"])
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    kind = _classify_delivery_error(exc)
                    if kind == "deactivated":
                        deactivated.append(uid)
                        if not is_legacy:
                            failed += 1
                            b_fail += 1
                    elif is_legacy and kind == "unreachable":
                        continue
                    else:
                        failed += 1
                        b_fail += 1
                        if kind == "unreachable" and entry["username"]:
                            blocked_updates.append((uid, entry["username"], "blocked"))
            sent_by_bot[lbl] = b_sent
            failed_by_bot[lbl] = b_fail
            logger.info(
                "🤖 [SendStartHint] BOT DONE %s sent=%d failed=%d queued=%d elapsed=%.2fs",
                lbl, b_sent, b_fail, len(items), _time.monotonic() - b_t0,
            )

        try:
            await asyncio.gather(*[_run_bot(tok, items) for tok, items in buckets.items() if items])
        except asyncio.CancelledError:
            if hinted_pairs:
                await record_start_hint_sent_batch(hinted_pairs)
            logger.info("🛑 [SendStartHint] Cancelled during shutdown (sent so far=%d)", sent)
            raise

        if hinted_pairs:
            await record_start_hint_sent_batch(hinted_pairs)
        newly_blocked = await mark_user_bot_status_batch(blocked_updates) if blocked_updates else 0
        if legacy_uids:
            await mark_legacy_users_probed_batch(list(legacy_uids))
        if deactivated:
            batch_remove_users(deactivated)

        elapsed = _time.monotonic() - t0
        per_bot_log = ", ".join(
            f"{lbl}=sent:{sent_by_bot.get(lbl, 0)}/fail:{failed_by_bot.get(lbl, 0)}"
            for lbl in dict.fromkeys(list(sent_by_bot.keys()) + list(failed_by_bot.keys()))
        )
        logger.info(
            "✅ [SendStartHint] DONE sent=%d unique_users=%d failed=%d pre_skipped=%d skipped_recent=%d newly_blocked=%d removed=%d elapsed=%.2fs [%s]",
            sent, len(reached_uids), failed, skipped_blocked, skipped_recent, newly_blocked, len(set(deactivated)), elapsed, per_bot_log,
        )

        bot_lines = "\n".join(
            f"  • {html.escape(lbl)}: <code>{sent_by_bot.get(lbl, 0):,}</code> sent / <code>{failed_by_bot.get(lbl, 0):,}</code> failed"
            for lbl in dict.fromkeys(list(sent_by_bot.keys()) + list(failed_by_bot.keys()))
        )
        summary_html = (
            "✅ <b>'/start' Hint Broadcast Complete!</b>\n\n"
            f"  📬 Sent: <code>{sent:,}</code> (unique users: <code>{len(reached_uids):,}</code>)\n"
            f"  ⏭️ Pre-Skipped Blocked: <code>{skipped_blocked:,}</code> | 🚫 Newly Blocked: <code>{newly_blocked:,}</code>\n"
            f"  ❌ Failed: <code>{failed:,}</code> | 🔕 Deactivated Removed: <code>{len(set(deactivated)):,}</code>\n"
            f"  ⚡ Rate Limit: <code>{BROADCAST_RATE_PER_SEC} users/sec per bot</code> | ⏱️ <code>{elapsed:.1f}s</code>\n\n"
            f"{bot_lines}"
        )
        try:
            if status_msg is not None:
                await status_msg.edit_text(summary_html, parse_mode="HTML")
            else:
                target_notify = notify_bot or active_bots[0]["bot"]
                await target_notify.send_message(chat_id=ADMIN_USER_ID, text=summary_html, parse_mode="HTML")
        except Exception:
            pass

        return {
            "sent": sent,
            "unique": len(reached_uids),
            "failed": failed,
            "skipped_blocked": skipped_blocked,
            "skipped_recent": skipped_recent,
            "newly_blocked": newly_blocked,
        }
    finally:
        _start_hint_running = False


async def admin_send_start_hint_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Admin-only: /sendstart (or /starthint) — send compact '/start' Watch Videos hint to all active users anytime."""
    global _restart_hint_task
    if not _is_admin(update.effective_user.id):
        await update.message.reply_text("⛔ You are not authorized to use this command.")
        return

    if _start_hint_running:
        await update.message.reply_text("⏳ A '/start' hint broadcast is already running!")
        return

    if not _fleet_manager or not _fleet_manager.slots:
        await update.message.reply_text("⚠️ Fleet manager is not initialized.")
        return

    status_msg = await update.message.reply_text(
        f"⏳ Sending compact <b>'/start'</b> Watch Videos hint to all active users across online bots "
        f"(<code>{BROADCAST_RATE_PER_SEC} users/sec per bot</code>)…",
        parse_mode="HTML",
    )
    _restart_hint_task = asyncio.create_task(
        _send_restart_start_hint(
            _fleet_manager,
            delay_sec=0.0,
            cooldown_minutes=0,
            notify_bot=context.bot,
            status_msg=status_msg,
        ),
        name="manual_send_start_hint",
    )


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
