"""
premium_sync.py — Shared Premium + Download Database (Cross-Bot Sync)
----------------------------------------------------------------------
All bot instances on the same server read/write from ONE central SQLite file.

What is synced:
  1. PREMIUM status  — unlocked on any bot, visible on all bots  (≤60 s)
  2. DOWNLOAD count  — downloaded on any bot, counted on all bots (immediate)
     Daily download limits reset at midnight IST across all bots together.

Architecture:
  • Central DB   : /home/ubuntu/premium_shared.db  (same absolute path for every bot)
  • Premium reads : in-memory cache (TTL=60 s) — max 1 DB read per user per minute
  • Download reads: always fresh from DB (single fast SELECT, no cache needed)
  • Download writes: atomic increment via SQL (safe under concurrent bots)
  • Thread-safe    : asyncio.Lock for write operations

Usage in video69_bot.py:
    from premium_sync import (
        init_premium_sync,
        is_premium_synced, grant_premium_synced, get_premium_until_synced,
        get_synced_download_count, increment_synced_download,
        reset_synced_downloads_if_new_day,
        invalidate_cache,
    )

    await init_premium_sync()                          # call once in post_init

    # Premium
    if await is_premium_synced(user_id): ...
    await grant_premium_synced(user_id, hours=12)

    # Downloads
    count = await get_synced_download_count(user_id)   # how many downloaded today
    await increment_synced_download(user_id)            # record a new download
    await reset_synced_downloads_if_new_day(user_id)   # auto-reset at midnight IST
"""

import os
import asyncio
import aiosqlite
from datetime import datetime, timezone, timedelta
from typing import Optional, Dict, Tuple, Any
from dotenv import load_dotenv

load_dotenv()

# ── Config ────────────────────────────────────────────────────────────────────
# ALL bots on the same server must use this exact path.
def _get_shared_db_path() -> str:
    path = os.getenv("SHARED_PREMIUM_DB", "")
    if path:
        parent = os.path.dirname(path)
        if not parent or os.path.exists(parent):
            return path
    if os.path.exists("/home/ubuntu"):
        return "/home/ubuntu/premium_shared.db"
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), "premium_shared.db")

SHARED_DB_PATH = _get_shared_db_path()

# IST offset (UTC+5:30) — used for midnight reset of download counts
_IST = timedelta(hours=5, minutes=30)

# Premium cache TTL: how long (seconds) to trust a cached result before re-querying DB.
# 1 s = instant cross-bot premium grant propagation.
PREMIUM_CACHE_TTL = 1

def _norm_token(token: Optional[str] = None) -> str:
    """Normalize bot token by removing leading 'bot' if present."""
    if not token:
        token = os.getenv("BOT_TOKEN", "")
    t = str(token or "").strip()
    if t.startswith("bot"):
        t = t[3:]
    return t

# ── In-memory caches ──────────────────────────────────────────────────────────
# Premium: { (user_id, bot_token): (premium_until, cached_at_monotonic) }
_prem_cache: Dict[Any, Tuple[Optional[datetime], float]] = {}

# Shared users cache: { user_id: username } (None if no username set)
# Preloaded on startup. Fast in-memory lookup ensures 0 DB I/O for returning users.
_synced_usernames: Dict[int, Optional[str]] = {}
_synced_bot_starts: set[Tuple[int, str]] = set()

_write_lock = asyncio.Lock()
_db_ready = False


# ── SQL schemas ───────────────────────────────────────────────────────────────
_DDL = """
-- ── Bot-specific premium table (Strict Bot Isolation) ──────────────────────
CREATE TABLE IF NOT EXISTS bot_premium (
    user_id           INTEGER NOT NULL,
    bot_token         TEXT NOT NULL,
    premium_until     TEXT,               -- ISO-8601 UTC, NULL = no premium
    notified_expired  INTEGER NOT NULL DEFAULT 0,  -- 1 = expiry msg already sent
    updated_at        TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (user_id, bot_token)
);
CREATE INDEX IF NOT EXISTS idx_bp_lookup
    ON bot_premium(user_id, bot_token);

-- ── Shared premium table (Legacy fallback) ────────────────────────────────
CREATE TABLE IF NOT EXISTS shared_premium (
    user_id           INTEGER PRIMARY KEY,
    premium_until     TEXT,               -- ISO-8601 UTC, NULL = no premium
    notified_expired  INTEGER NOT NULL DEFAULT 0,  -- 1 = expiry msg already sent
    updated_at        TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_sp_premium
    ON shared_premium(premium_until)
    WHERE premium_until IS NOT NULL;

-- ── Shared download counter table ────────────────────────────────────────
-- reset_date is stored as YYYY-MM-DD in IST so each bot knows when to reset
CREATE TABLE IF NOT EXISTS shared_downloads (
    user_id          INTEGER PRIMARY KEY,
    downloaded_count INTEGER NOT NULL DEFAULT 0,
    reset_date       TEXT    NOT NULL DEFAULT ''   -- IST date 'YYYY-MM-DD'
);

-- ── Shared video watch counter table ─────────────────────────────────────
-- reset_date is stored as YYYY-MM-DD in IST so all bot instances reset at midnight IST
CREATE TABLE IF NOT EXISTS shared_video_watches (
    user_id          INTEGER PRIMARY KEY,
    watched_count    INTEGER NOT NULL DEFAULT 0,
    reset_date       TEXT    NOT NULL DEFAULT ''   -- IST date 'YYYY-MM-DD'
);

-- ── Bot Tokens table ───────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS bot_tokens (
    token TEXT PRIMARY KEY,
    bot_username TEXT,
    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
);

-- ── Shared users / username registry (central database) ──────────────────
CREATE TABLE IF NOT EXISTS shared_users (
    user_id     INTEGER PRIMARY KEY,
    first_name  TEXT NOT NULL DEFAULT '',
    username    TEXT,
    started_bot TEXT NOT NULL DEFAULT '',
    joined_date TEXT NOT NULL DEFAULT (datetime('now')),
    last_seen   TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at  TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_shared_users_username
    ON shared_users(username)
    WHERE username IS NOT NULL;

CREATE TABLE IF NOT EXISTS bot_user_starts (
    user_id          INTEGER NOT NULL,
    bot_username     TEXT NOT NULL DEFAULT '',
    username         TEXT,
    first_name       TEXT NOT NULL DEFAULT '',
    first_started_at TEXT NOT NULL DEFAULT (datetime('now')),
    last_seen_at     TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (user_id, bot_username)
);
CREATE INDEX IF NOT EXISTS idx_bus_username
    ON bot_user_starts(username)
    WHERE username IS NOT NULL;
"""


# ── Internal helpers ──────────────────────────────────────────────────────────
def _ser(dt: Optional[datetime]) -> Optional[str]:
    return dt.isoformat() if dt else None


def _des(s) -> Optional[datetime]:
    if not s or not isinstance(s, str):
        return None
    try:
        dt = datetime.fromisoformat(s)
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


def _today_ist() -> str:
    """Return today's date in IST as 'YYYY-MM-DD' string."""
    return (_now_utc() + _IST).strftime("%Y-%m-%d")


async def _open_db() -> aiosqlite.Connection:
    """Open the shared DB with WAL mode enabled."""
    db = await aiosqlite.connect(SHARED_DB_PATH, timeout=15.0)
    await db.execute("PRAGMA journal_mode=WAL")
    await db.execute("PRAGMA busy_timeout=10000")
    await db.execute("PRAGMA synchronous=NORMAL")
    return db


# ── Init ──────────────────────────────────────────────────────────────────────
async def init_premium_sync():
    """
    Create all shared tables if they don't exist. Call ONCE in post_init.
    Sets _db_ready=True on success; on failure bots degrade gracefully to
    independent operation (no crash, just no cross-bot sync).
    """
    global _db_ready
    try:
        db = await _open_db()
        # Execute each statement individually (aiosqlite doesn't support executescript)
        for stmt in _DDL.split(";"):
            stmt = stmt.strip()
            if stmt:
                await db.execute(stmt)
        # Migrate: add notified_expired column if it doesn't exist yet
        try:
            await db.execute(
                "ALTER TABLE shared_premium ADD COLUMN notified_expired INTEGER NOT NULL DEFAULT 0"
            )
        except Exception:
            pass  # Column already exists — safe to ignore

        # Migrate shared_users columns if missing
        for col_def in (
            "first_name TEXT NOT NULL DEFAULT ''",
            "started_bot TEXT NOT NULL DEFAULT ''",
            "joined_date TEXT NOT NULL DEFAULT (datetime('now'))",
            "last_seen TEXT NOT NULL DEFAULT (datetime('now'))",
            "updated_at TEXT NOT NULL DEFAULT (datetime('now'))"
        ):
            try:
                await db.execute(f"ALTER TABLE shared_users ADD COLUMN {col_def}")
            except Exception:
                pass

        # Preload known usernames & per-bot start pairs into memory so returning users cause ZERO DB I/O
        try:
            async with db.execute("SELECT user_id, username FROM shared_users") as cur:
                async for row in cur:
                    _synced_usernames[row[0]] = row[1]
            async with db.execute("SELECT user_id, bot_username FROM bot_user_starts") as cur:
                async for row in cur:
                    if row[1]:
                        _synced_bot_starts.add((row[0], str(row[1])))
            print(f"👥 [SharedSync] Preloaded {len(_synced_usernames)} usernames from central DB")
        except Exception as e:
            print(f"⚠️ [SharedSync] Could not preload usernames: {e}")

        await db.commit()
        await db.close()
        _db_ready = True
        print(f"✅ [SharedSync] Shared DB ready: {SHARED_DB_PATH}")
    except Exception as e:
        print(f"⚠️ [SharedSync] Could not init shared DB: {e}")
        print(f"⚠️ [SharedSync] Running without cross-bot sync.")
        _db_ready = False


# ══════════════════════════════════════════════════════════════════════════════
#  PREMIUM SYNC
# ══════════════════════════════════════════════════════════════════════════════

async def _fetch_premium_until(user_id: int, bot_token: Optional[str] = None) -> Optional[datetime]:
    """Read premium_until from shared DB (both shared_premium and bot_premium).
    If ANY bot granted premium, it is fetched and shared across ALL bots."""
    try:
        db = await _open_db()
        # 1. Check shared_premium table (central cross-bot subscription)
        shared_dt = None
        async with db.execute(
            "SELECT premium_until FROM shared_premium WHERE user_id = ?", (user_id,)
        ) as cur:
            row = await cur.fetchone()
            if row and row[0]:
                shared_dt = _des(row[0])

        # 2. Check bot_premium table
        bot_dt = None
        norm_tk = _norm_token(bot_token)
        if norm_tk:
            async with db.execute(
                "SELECT premium_until FROM bot_premium WHERE user_id = ? AND (bot_token = ? OR bot_token = ?)",
                (user_id, norm_tk, f"bot{norm_tk}")
            ) as cur:
                b_row = await cur.fetchone()
                if b_row and b_row[0]:
                    bot_dt = _des(b_row[0])
        else:
            async with db.execute(
                "SELECT premium_until FROM bot_premium WHERE user_id = ? ORDER BY premium_until DESC LIMIT 1",
                (user_id,)
            ) as cur:
                b_row = await cur.fetchone()
                if b_row and b_row[0]:
                    bot_dt = _des(b_row[0])

        await db.close()

        # Return latest active expiry
        if shared_dt and bot_dt:
            return max(shared_dt, bot_dt)
        return shared_dt or bot_dt
    except Exception as e:
        print(f"⚠️ [SharedSync] premium read error uid={user_id}: {e}")
        return None


async def is_premium_synced(user_id: int, bot_token: Optional[str] = None) -> bool:
    """
    True if user has active premium subscription in shared DB.
    Fetched across ALL bots sharing premium_shared.db.
    """
    if not _db_ready:
        await init_premium_sync()
    if not _db_ready:
        return False

    norm_tk = _norm_token(bot_token)
    import time as _t
    now_mono = _t.monotonic()
    cache_key = (user_id, norm_tk) if norm_tk else user_id

    cached = _prem_cache.get(cache_key) or _prem_cache.get(user_id)
    if cached:
        puntil, at = cached
        if now_mono - at < PREMIUM_CACHE_TTL:
            return bool(puntil) and _now_utc() < puntil

    puntil = await _fetch_premium_until(user_id, norm_tk)
    _prem_cache[cache_key] = (puntil, now_mono)
    _prem_cache[user_id] = (puntil, now_mono)
    return bool(puntil) and _now_utc() < puntil


async def grant_premium_synced(user_id: int, hours: int = 12, bot_token: Optional[str] = None) -> datetime:
    """
    Write premium_until for THIS bot to the DB.
    """
    puntil = _now_utc() + timedelta(hours=hours)
    return await grant_premium_until_synced(user_id, puntil, bot_token=bot_token)


async def grant_premium_until_synced(user_id: int, premium_until: datetime, bot_token: Optional[str] = None) -> datetime:
    """
    Write an EXACT premium_until datetime to shared DB.
    Updates shared_premium table so ALL bots recognize this subscription,
    and updates bot_premium table.
    """
    if not _db_ready:
        await init_premium_sync()

    norm_tk = _norm_token(bot_token)
    import time as _t
    now_m = _t.monotonic()
    _prem_cache[user_id] = (premium_until, now_m)
    if norm_tk:
        _prem_cache[(user_id, norm_tk)] = (premium_until, now_m)

    if not _db_ready:
        return premium_until

    async with _write_lock:
        try:
            db = await _open_db()
            # 1. Update shared_premium so ALL bots fetch and see premium
            await db.execute("""
                INSERT INTO shared_premium (user_id, premium_until, notified_expired, updated_at)
                VALUES (?, ?, 0, datetime('now'))
                ON CONFLICT(user_id) DO UPDATE SET
                    premium_until = excluded.premium_until,
                    notified_expired = 0,
                    updated_at    = excluded.updated_at
            """, (user_id, _ser(premium_until)))

            # 2. Update bot_premium
            if norm_tk:
                await db.execute("""
                    INSERT INTO bot_premium (user_id, bot_token, premium_until, notified_expired, updated_at)
                    VALUES (?, ?, ?, 0, datetime('now'))
                    ON CONFLICT(user_id, bot_token) DO UPDATE SET
                        premium_until = excluded.premium_until,
                        notified_expired = 0,
                        updated_at    = excluded.updated_at
                """, (user_id, norm_tk, _ser(premium_until)))

            await db.commit()
            await db.close()
            print(f"✅ [SharedSync] Premium granted uid={user_id} across all bots until {premium_until.isoformat()}")
        except Exception as e:
            print(f"⚠️ [SharedSync] premium write error uid={user_id}: {e}")

    return premium_until


async def get_premium_until_synced(user_id: int, bot_token: Optional[str] = None) -> Optional[datetime]:
    """
    Return active premium_until datetime from shared DB (cached).
    Returns None if no premium across any bot or it has expired.
    """
    if not _db_ready:
        await init_premium_sync()
    if not _db_ready:
        return None

    norm_tk = _norm_token(bot_token)
    import time as _t
    now_mono = _t.monotonic()
    cache_key = (user_id, norm_tk) if norm_tk else user_id

    cached = _prem_cache.get(cache_key) or _prem_cache.get(user_id)
    if cached:
        puntil, at = cached
        if now_mono - at < PREMIUM_CACHE_TTL:
            return puntil if (puntil and _now_utc() < puntil) else None

    puntil = await _fetch_premium_until(user_id, norm_tk)
    _prem_cache[cache_key] = (puntil, now_mono)
    _prem_cache[user_id] = (puntil, now_mono)
    return puntil if (puntil and _now_utc() < puntil) else None


async def revoke_premium_synced(user_id: int, bot_token: Optional[str] = None):
    """Set premium_until = NULL in shared DB across all bots."""
    if not _db_ready:
        await init_premium_sync()
    norm_tk = _norm_token(bot_token)
    _prem_cache.pop(user_id, None)
    if norm_tk:
        _prem_cache.pop((user_id, norm_tk), None)
    async with _write_lock:
        try:
            db = await _open_db()
            await db.execute(
                "UPDATE shared_premium SET premium_until=NULL, notified_expired=0, updated_at=datetime('now') "
                "WHERE user_id=?", (user_id,)
            )
            if norm_tk:
                await db.execute(
                    "UPDATE bot_premium SET premium_until=NULL, notified_expired=0, updated_at=datetime('now') "
                    "WHERE user_id=? AND (bot_token=? OR bot_token=?)",
                    (user_id, norm_tk, f"bot{norm_tk}")
                )
            else:
                await db.execute(
                    "UPDATE bot_premium SET premium_until=NULL, notified_expired=0, updated_at=datetime('now') "
                    "WHERE user_id=?", (user_id,)
                )
            await db.commit()
            await db.close()
            print(f"🗑️ [SharedSync] Premium revoked uid={user_id}")
        except Exception as e:
            print(f"⚠️ [SharedSync] revoke error uid={user_id}: {e}")


async def get_all_premium_users_synced() -> Dict[int, datetime]:
    """Return {user_id: premium_until} for all currently active premium users."""
    result = {}
    if not _db_ready:
        return result
    try:
        db = await _open_db()
        now_iso = _ser(_now_utc())
        async with db.execute(
            "SELECT user_id, premium_until FROM shared_premium "
            "WHERE premium_until IS NOT NULL AND premium_until > ?", (now_iso,)
        ) as cur:
            async for row in cur:
                puntil = _des(row[1])
                if puntil:
                    result[row[0]] = puntil
        await db.close()
    except Exception as e:
        print(f"⚠️ [SharedSync] get_all_premium_users error: {e}")
    return result


async def register_bot_token(token: str, username: str):
    """Register a bot token so payment handlers can send notifications from all bots."""
    if not _db_ready or not token:
        return
    async with _write_lock:
        try:
            db = await _open_db()
            await db.execute("""
                INSERT INTO bot_tokens (token, bot_username, updated_at)
                VALUES (?, ?, datetime('now'))
                ON CONFLICT(token) DO UPDATE SET
                    bot_username = excluded.bot_username,
                    updated_at   = excluded.updated_at
            """, (token, username))
            await db.commit()
            await db.close()
        except Exception as e:
            print(f"⚠️ [SharedSync] register_bot_token error: {e}")

DEFAULT_BOT_TOKENS = [
    "8677608542:AAGi6E0WrjU_lXoS9AmElQAPutqVRSN3OeM",  # Videos69 bot
    "8675152026:AAEDDCIvDj0eaZ6TCLRN7FAr01WfNyfqlfQ",  # Direct Channel link bot
]

async def get_all_bot_tokens() -> list[str]:
    """Get all registered bot tokens across all bots."""
    tokens = set(DEFAULT_BOT_TOKENS)
    env_tok = os.getenv("BOT_TOKEN", "")
    if env_tok:
        tokens.add(env_tok)
    if not _db_ready:
        await init_premium_sync()
    if not _db_ready:
        return list(tokens)
    try:
        db = await _open_db()
        async with db.execute("SELECT token FROM bot_tokens") as cur:
            async for row in cur:
                if row[0]:
                    tokens.add(row[0])
        await db.close()
    except Exception as e:
        print(f"⚠️ [SharedSync] get_all_bot_tokens error: {e}")
    return list(tokens)


# ══════════════════════════════════════════════════════════════════════════════
#  DOWNLOAD SYNC
# ══════════════════════════════════════════════════════════════════════════════

async def get_synced_download_count(user_id: int) -> int:
    """
    Return how many downloads this user has made TODAY (IST) across ALL bots.
    If the stored reset_date is older than today, returns 0 (treats as reset).
    Returns 0 on DB error (fail-open — don't block downloads on DB failure).
    """
    if not _db_ready:
        return 0
    today = _today_ist()
    try:
        db = await _open_db()
        async with db.execute(
            "SELECT downloaded_count, reset_date FROM shared_downloads WHERE user_id=?",
            (user_id,)
        ) as cur:
            row = await cur.fetchone()
        await db.close()

        if row is None:
            return 0
        count, reset_date = row[0], row[1]
        # If the stored date is from a previous day, treat as 0 (new day)
        return count if reset_date == today else 0
    except Exception as e:
        print(f"⚠️ [SharedSync] download read error uid={user_id}: {e}")
        return 0


async def increment_synced_download(user_id: int) -> int:
    """
    Atomically increment the shared download counter for user_id (today IST).
    If the stored date is a previous day, resets the counter to 1 first.
    Returns the NEW total download count after increment.
    """
    if not _db_ready:
        return 0

    today = _today_ist()
    async with _write_lock:
        try:
            db = await _open_db()

            async with db.execute(
                "SELECT downloaded_count, reset_date FROM shared_downloads WHERE user_id=?",
                (user_id,)
            ) as cur:
                row = await cur.fetchone()

            if row is None:
                # First ever download for this user
                new_count = 1
                await db.execute(
                    "INSERT INTO shared_downloads (user_id, downloaded_count, reset_date) "
                    "VALUES (?, 1, ?)",
                    (user_id, today)
                )
            elif row[1] != today:
                # New day — reset counter to 1
                new_count = 1
                await db.execute(
                    "UPDATE shared_downloads SET downloaded_count=1, reset_date=? WHERE user_id=?",
                    (today, user_id)
                )
            else:
                # Same day — increment
                new_count = row[0] + 1
                await db.execute(
                    "UPDATE shared_downloads SET downloaded_count=downloaded_count+1 WHERE user_id=?",
                    (user_id,)
                )

            await db.commit()
            await db.close()
            print(f"📥 [SharedSync] Download #{new_count} recorded for uid={user_id} (date={today})")
            return new_count
        except Exception as e:
            print(f"⚠️ [SharedSync] download write error uid={user_id}: {e}")
            return 0


async def reset_synced_downloads(user_id: int):
    """
    Manually reset a user's shared download counter to 0.
    Useful for admin commands or midnight cron cleanup.
    """
    if not _db_ready:
        return
    async with _write_lock:
        try:
            db = await _open_db()
            await db.execute(
                "UPDATE shared_downloads SET downloaded_count=0, reset_date=? WHERE user_id=?",
                (_today_ist(), user_id)
            )
            await db.commit()
            await db.close()
            print(f"🔄 [SharedSync] Downloads reset for uid={user_id}")
        except Exception as e:
            print(f"⚠️ [SharedSync] download reset error uid={user_id}: {e}")


async def get_total_synced_downloads_today() -> int:
    """Return total downloads across ALL users today (for admin stats)."""
    if not _db_ready:
        return 0
    today = _today_ist()
    try:
        db = await _open_db()
        async with db.execute(
            "SELECT SUM(downloaded_count) FROM shared_downloads WHERE reset_date=?", (today,)
        ) as cur:
            row = await cur.fetchone()
        await db.close()
        return row[0] or 0 if row else 0
    except Exception as e:
        print(f"⚠️ [SharedSync] total downloads error: {e}")
        return 0


# ══════════════════════════════════════════════════════════════════════════════
#  VIDEO WATCH SYNC
# ══════════════════════════════════════════════════════════════════════════════

async def get_synced_video_watch_count(user_id: int) -> int:
    """
    Return how many videos this user has watched TODAY (IST) across ALL bots.
    If the stored reset_date is older than today, returns 0 (treats as reset).
    Returns 0 on DB error (fail-open — don't block watching on DB failure).
    """
    if not _db_ready:
        return 0
    today = _today_ist()
    try:
        db = await _open_db()
        async with db.execute(
            "SELECT watched_count, reset_date FROM shared_video_watches WHERE user_id=?",
            (user_id,)
        ) as cur:
            row = await cur.fetchone()
        await db.close()

        if row is None:
            return 0
        count, reset_date = row[0], row[1]
        return count if reset_date == today else 0
    except Exception as e:
        print(f"⚠️ [SharedSync] video watch read error uid={user_id}: {e}")
        return 0


async def increment_synced_video_watch(user_id: int) -> int:
    """
    Atomically increment the shared video watch counter for user_id (today IST).
    If the stored date is a previous day, resets the counter to 1 first.
    Returns the NEW total watched count after increment.
    """
    if not _db_ready:
        return 0

    today = _today_ist()
    async with _write_lock:
        try:
            db = await _open_db()

            async with db.execute(
                "SELECT watched_count, reset_date FROM shared_video_watches WHERE user_id=?",
                (user_id,)
            ) as cur:
                row = await cur.fetchone()

            if row is None:
                new_count = 1
                await db.execute(
                    "INSERT INTO shared_video_watches (user_id, watched_count, reset_date) "
                    "VALUES (?, 1, ?)",
                    (user_id, today)
                )
            elif row[1] != today:
                new_count = 1
                await db.execute(
                    "UPDATE shared_video_watches SET watched_count=1, reset_date=? WHERE user_id=?",
                    (today, user_id)
                )
            else:
                new_count = row[0] + 1
                await db.execute(
                    "UPDATE shared_video_watches SET watched_count=watched_count+1 WHERE user_id=?",
                    (user_id,)
                )

            await db.commit()
            await db.close()
            print(f"🎬 [SharedSync] Video watch #{new_count} recorded for uid={user_id} (date={today})")
            return new_count
        except Exception as e:
            print(f"⚠️ [SharedSync] video watch write error uid={user_id}: {e}")
            return 0


async def reset_synced_video_watches(user_id: int):
    """
    Manually reset a user's shared video watch counter to 0.
    Useful for admin commands or midnight cron cleanup.
    """
    if not _db_ready:
        return
    async with _write_lock:
        try:
            db = await _open_db()
            await db.execute(
                "UPDATE shared_video_watches SET watched_count=0, reset_date=? WHERE user_id=?",
                (_today_ist(), user_id)
            )
            await db.commit()
            await db.close()
            print(f"🔄 [SharedSync] Video watch count reset for uid={user_id}")
        except Exception as e:
            print(f"⚠️ [SharedSync] video watch reset error uid={user_id}: {e}")


async def get_total_synced_video_watches_today() -> int:
    """Return total video watches across ALL users today (for admin stats)."""
    if not _db_ready:
        return 0
    today = _today_ist()
    try:
        db = await _open_db()
        async with db.execute(
            "SELECT SUM(watched_count) FROM shared_video_watches WHERE reset_date=?", (today,)
        ) as cur:
            row = await cur.fetchone()
        await db.close()
        return row[0] or 0 if row else 0
    except Exception as e:
        print(f"⚠️ [SharedSync] total video watches error: {e}")
        return 0


# ══════════════════════════════════════════════════════════════════════════════
#  CACHE UTILITIES
# ══════════════════════════════════════════════════════════════════════════════

def invalidate_cache(user_id: int, bot_token: Optional[str] = None):
    """Force premium cache eviction for a user."""
    norm_tk = _norm_token(bot_token) if bot_token else None
    if norm_tk:
        _prem_cache.pop((user_id, norm_tk), None)
    else:
        keys_to_del = [k for k in _prem_cache if isinstance(k, tuple) and k[0] == user_id]
        for k in keys_to_del:
            _prem_cache.pop(k, None)
    _prem_cache.pop(user_id, None)


async def claim_expiry_notification(user_id: int, bot_token: Optional[str] = None) -> bool:
    """
    Atomically claim the right to send the 'premium expired' notification for THIS bot.
    Uses a conditional UPDATE on bot_premium that only succeeds when notified_expired = 0.
    """
    if not _db_ready:
        return True
    norm_tk = _norm_token(bot_token)
    if not norm_tk:
        return True
    async with _write_lock:
        try:
            db = await _open_db()
            await db.execute(
                """
                UPDATE bot_premium
                SET notified_expired = 1, updated_at = datetime('now')
                WHERE user_id = ? AND (bot_token = ? OR bot_token = ?) AND notified_expired = 0
                """,
                (user_id, norm_tk, f"bot{norm_tk}")
            )
            rows_changed = db.total_changes
            await db.commit()
            await db.close()
            return rows_changed > 0
        except Exception as e:
            print(f"⚠️ [SharedSync] claim_expiry_notification error uid={user_id}: {e}")
            return True


async def reset_expiry_notification(user_id: int, bot_token: Optional[str] = None):
    """
    Reset the notified_expired flag when premium is granted again on THIS bot.
    """
    if not _db_ready:
        return
    norm_tk = _norm_token(bot_token)
    if not norm_tk:
        return
    async with _write_lock:
        try:
            db = await _open_db()
            await db.execute(
                "UPDATE bot_premium SET notified_expired = 0 WHERE user_id = ? AND (bot_token = ? OR bot_token = ?)",
                (user_id, norm_tk, f"bot{norm_tk}")
            )
            await db.commit()
            await db.close()
        except Exception as e:
            print(f"⚠️ [SharedSync] reset_expiry_notification error uid={user_id}: {e}")


# ══════════════════════════════════════════════════════════════════════════════
#  CENTRAL USERS / USERNAME SYNC (ZERO LOAD)
# ══════════════════════════════════════════════════════════════════════════════

def _format_username(raw_username: Optional[str]) -> Optional[str]:
    clean = str(raw_username or "").strip().lstrip("@")
    return f"@{clean}" if clean else None


def _format_bot_username(bot_username: Optional[str]) -> str:
    clean = str(bot_username or "").strip().lstrip("@")
    return f"@{clean}" if clean else ""


async def _write_user_to_shared_db(
    user_id: int,
    username: Optional[str],
    first_name: Optional[str],
    bot_username: str = "",
):
    """Write user & starter bot into central shared_users + bot_user_starts under write lock."""
    if not _db_ready:
        return
    now_iso = _ser(_now_utc())
    bot_clean = _format_bot_username(bot_username)
    async with _write_lock:
        try:
            db = await _open_db()
            await db.execute("""
                INSERT INTO shared_users (user_id, username, first_name, started_bot, joined_date, last_seen, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(user_id) DO UPDATE SET
                    username    = COALESCE(excluded.username, shared_users.username),
                    first_name  = excluded.first_name,
                    started_bot = CASE
                        WHEN shared_users.started_bot = '' AND excluded.started_bot != '' THEN excluded.started_bot
                        ELSE shared_users.started_bot
                    END,
                    last_seen   = excluded.last_seen,
                    updated_at  = excluded.updated_at
            """, (user_id, username, first_name or "", bot_clean, now_iso, now_iso, now_iso))

            if bot_clean:
                await db.execute("""
                    INSERT INTO bot_user_starts
                        (user_id, bot_username, username, first_name, first_started_at, last_seen_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(user_id, bot_username) DO UPDATE SET
                        username     = COALESCE(excluded.username, bot_user_starts.username),
                        first_name   = excluded.first_name,
                        last_seen_at = excluded.last_seen_at
                """, (user_id, bot_clean, username, first_name or "", now_iso, now_iso))

            await db.commit()
            await db.close()
        except Exception as e:
            print(f"⚠️ [SharedSync] error saving username uid={user_id}: {e}")


async def record_user_bot_start(
    user_id: int,
    raw_username: Optional[str],
    first_name: Optional[str] = "",
    bot_username: Optional[str] = "",
) -> None:
    """Persist a user who ran /start on ANY bot immediately into central DB."""
    if not user_id:
        return
    if not _db_ready:
        await init_premium_sync()
    username = _format_username(raw_username)
    bot_clean = _format_bot_username(bot_username)
    _synced_usernames[user_id] = username
    if bot_clean:
        _synced_bot_starts.add((user_id, bot_clean))
    await _write_user_to_shared_db(user_id, username, first_name or "", bot_username=bot_clean)


def sync_user_action_fast(
    user_id: int,
    raw_username: Optional[str],
    first_name: Optional[str] = "",
    bot_username: Optional[str] = "",
) -> None:
    """
    Record user action and update username in the central DB.
    ZERO-LOAD ARCHITECTURE:
      - If user is already in memory with the same username and started bot -> returns in 0ms.
      - Otherwise updates memory cache immediately and writes asynchronously in background.
    """
    if not user_id:
        return

    username = _format_username(raw_username)
    bot_clean = _format_bot_username(bot_username)

    if (
        user_id in _synced_usernames
        and _synced_usernames[user_id] == username
        and (not bot_clean or (user_id, bot_clean) in _synced_bot_starts)
    ):
        return

    _synced_usernames[user_id] = username
    if bot_clean:
        _synced_bot_starts.add((user_id, bot_clean))

    try:
        loop = asyncio.get_running_loop()
        loop.create_task(_write_user_to_shared_db(user_id, username, first_name or "", bot_username=bot_clean))
    except RuntimeError:
        pass


async def get_recent_shared_users(limit: int = 25) -> tuple[int, int, list[dict]]:
    """Return (total_users, users_with_username, recent_users_with_bots) from central DB."""
    if not _db_ready:
        await init_premium_sync()
    if not _db_ready:
        return 0, 0, []
    try:
        db = await _open_db()
        db.row_factory = aiosqlite.Row
        async with db.execute("SELECT COUNT(*) FROM shared_users") as cur:
            total = int((await cur.fetchone())[0] or 0)
        async with db.execute(
            "SELECT COUNT(*) FROM shared_users WHERE username IS NOT NULL AND username != ''"
        ) as cur:
            with_uname = int((await cur.fetchone())[0] or 0)

        async with db.execute(
            """
            SELECT u.user_id, u.username, u.first_name, u.started_bot, u.last_seen,
                   GROUP_CONCAT(b.bot_username, ', ') AS bots_list
            FROM shared_users u
            LEFT JOIN bot_user_starts b ON b.user_id = u.user_id
            GROUP BY u.user_id
            ORDER BY u.last_seen DESC
            LIMIT ?
            """,
            (int(limit),),
        ) as cur:
            rows = [dict(r) for r in await cur.fetchall()]
        await db.close()
        return total, with_uname, rows
    except Exception as e:
        print(f"⚠️ [SharedSync] get_recent_shared_users error: {e}")
        return 0, 0, []


async def get_bot_user_counts(bot_usernames: Optional[list[str]] = None) -> dict[str, int]:
    """Return {bot_username_lower: distinct_user_count} across bot_user_starts + shared_users.

    Keys are normalized to lowercase with leading '@' (e.g. '@videos69_b8_bot').
    When bot_usernames is provided, every requested bot is guaranteed to appear in the
    returned dict (with 0 if no users have started it yet).
    """
    counts: dict[str, int] = {}
    if bot_usernames:
        for b in bot_usernames:
            bkey = _format_bot_username(b).lower()
            if bkey:
                counts[bkey] = 0

    if not _db_ready:
        await init_premium_sync()
    if not _db_ready:
        return counts

    try:
        db = await _open_db()
        async with db.execute(
            """
            SELECT
                CASE
                    WHEN SUBSTR(TRIM(bot_raw), 1, 1) = '@' THEN LOWER(TRIM(bot_raw))
                    ELSE '@' || LOWER(TRIM(bot_raw))
                END AS bot_key,
                COUNT(DISTINCT user_id) AS cnt
            FROM (
                SELECT user_id, bot_username AS bot_raw
                FROM bot_user_starts
                WHERE TRIM(COALESCE(bot_username, '')) != ''
                UNION
                SELECT user_id, started_bot AS bot_raw
                FROM shared_users
                WHERE TRIM(COALESCE(started_bot, '')) != ''
            )
            GROUP BY bot_key
            """
        ) as cur:
            async for row in cur:
                bkey = str(row[0] or "").strip().lower()
                cnt = int(row[1] or 0)
                if not bkey:
                    continue
                if bot_usernames is None or bkey in counts:
                    counts[bkey] = cnt
        await db.close()
    except Exception as e:
        print(f"⚠️ [SharedSync] get_bot_user_counts error: {e}")
    return counts


async def get_users_for_bot(bot_username: str) -> list[int]:
    """Return unique user_ids who have started a specific bot (most recently seen first)."""
    bot_key = _format_bot_username(bot_username).lower()
    if not bot_key:
        return []
    if not _db_ready:
        await init_premium_sync()
    if not _db_ready:
        return []
    seen: set[int] = set()
    ordered: list[int] = []
    try:
        db = await _open_db()
        async with db.execute(
            """
            SELECT user_id
            FROM bot_user_starts
            WHERE LOWER(bot_username) = ?
            ORDER BY last_seen_at DESC
            """,
            (bot_key,),
        ) as cur:
            async for row in cur:
                uid = int(row[0])
                if uid not in seen:
                    seen.add(uid)
                    ordered.append(uid)

        async with db.execute(
            """
            SELECT user_id
            FROM shared_users
            WHERE LOWER(started_bot) = ?
            ORDER BY last_seen DESC
            """,
            (bot_key,),
        ) as cur:
            async for row in cur:
                uid = int(row[0])
                if uid not in seen:
                    seen.add(uid)
                    ordered.append(uid)
        await db.close()
    except Exception as e:
        print(f"⚠️ [SharedSync] get_users_for_bot error ({bot_key}): {e}")
    return ordered


async def get_user_bot_routes() -> dict[int, list[str]]:
    """Return {user_id: [bot_username_lower, ...]} for all known users (most recent first).

    Users who exist only in shared_users with no bot recorded get an empty list [] so
    cross-bot broadcast can try fallback bots automatically.
    """
    routes: dict[int, list[str]] = {}
    if not _db_ready:
        await init_premium_sync()
    if not _db_ready:
        return routes
    try:
        db = await _open_db()
        async with db.execute(
            """
            SELECT user_id, bot_username
            FROM bot_user_starts
            ORDER BY last_seen_at DESC
            """
        ) as cur:
            async for row in cur:
                uid = int(row[0])
                bkey = _format_bot_username(row[1]).lower()
                lst = routes.setdefault(uid, [])
                if bkey and bkey not in lst:
                    lst.append(bkey)

        async with db.execute(
            "SELECT user_id, started_bot FROM shared_users ORDER BY last_seen DESC"
        ) as cur:
            async for row in cur:
                uid = int(row[0])
                bkey = _format_bot_username(row[1]).lower()
                lst = routes.setdefault(uid, [])
                if bkey and bkey not in lst:
                    lst.append(bkey)
        await db.close()
    except Exception as e:
        print(f"⚠️ [SharedSync] get_user_bot_routes error: {e}")
    return routes


async def record_user_bot_reachable(user_id: int, bot_username: str) -> None:
    """Record that user_id is reachable via bot_username without touching username cache."""
    if not user_id:
        return
    bot_clean = _format_bot_username(bot_username)
    if not bot_clean:
        return
    if not _db_ready:
        await init_premium_sync()
    if not _db_ready:
        return
    now_iso = _ser(_now_utc())
    _synced_bot_starts.add((int(user_id), bot_clean))
    async with _write_lock:
        try:
            db = await _open_db()
            await db.execute(
                """
                INSERT INTO bot_user_starts
                    (user_id, bot_username, username, first_name, first_started_at, last_seen_at)
                VALUES (
                    ?, ?,
                    (SELECT username FROM shared_users WHERE user_id = ?),
                    COALESCE((SELECT first_name FROM shared_users WHERE user_id = ?), ''),
                    ?, ?
                )
                ON CONFLICT(user_id, bot_username) DO UPDATE SET
                    last_seen_at = excluded.last_seen_at
                """,
                (int(user_id), bot_clean, int(user_id), int(user_id), now_iso, now_iso),
            )
            await db.commit()
            await db.close()
        except Exception as e:
            print(f"⚠️ [SharedSync] record_user_bot_reachable error uid={user_id}: {e}")


async def sync_existing_users_batch(users_list: list) -> None:
    """
    One-time startup batch insert of existing users into shared_users.
    Runs in background with executemany (takes ~10-20ms total).
    """
    if not _db_ready or not users_list:
        return

    to_insert = []
    for u in users_list:
        uid = u.get("user_id") if isinstance(u, dict) else getattr(u, "user_id", None)
        if not uid:
            continue
        raw_uname = u.get("username") if isinstance(u, dict) else getattr(u, "username", None)
        uname = _format_username(raw_uname)
        fname = u.get("first_name", "") if isinstance(u, dict) else getattr(u, "first_name", "")
        if uid not in _synced_usernames or _synced_usernames[uid] != uname:
            _synced_usernames[uid] = uname
            to_insert.append((uid, uname, fname))

    if not to_insert:
        return

    async with _write_lock:
        try:
            db = await _open_db()
            await db.executemany("""
                INSERT INTO shared_users (user_id, username, first_name, updated_at)
                VALUES (?, ?, ?, datetime('now'))
                ON CONFLICT(user_id) DO UPDATE SET
                    username   = excluded.username,
                    first_name = excluded.first_name,
                    updated_at = excluded.updated_at
            """, to_insert)
            await db.commit()
            await db.close()
            print(f"✅ [SharedSync] Synced {len(to_insert)} existing users to central DB")
        except Exception as e:
            print(f"⚠️ [SharedSync] batch sync error: {e}")


async def load_all_shared_users() -> dict[int, dict]:
    """Load all users from central DB shared_users table into memory."""
    users = {}
    if not _db_ready:
        return users
    try:
        db = await _open_db()
        db.row_factory = aiosqlite.Row
        now_iso = _ser(_now_utc())
        async with db.execute("SELECT * FROM shared_users") as cur:
            async for row in cur:
                uid = row["user_id"]
                fname = row["first_name"] if "first_name" in row.keys() else ""
                uname = _format_username(row["username"])
                jdate = row["joined_date"] if "joined_date" in row.keys() else now_iso
                lseen = row["last_seen"] if "last_seen" in row.keys() else now_iso
                users[uid] = {
                    "user_id":     uid,
                    "first_name":  fname,
                    "username":    uname,
                    "joined_date": jdate,
                    "last_seen":   lseen,
                }
                _synced_usernames[uid] = uname
        await db.close()
    except Exception as e:
        print(f"⚠️ [SharedSync] load_all_shared_users error: {e}")
    return users


async def flush_shared_users_batch(users_list: list) -> None:
    """Batch write/update dirty users directly to central shared_users table."""
    if not _db_ready or not users_list:
        return
    to_save = []
    now_iso = _ser(_now_utc())
    for u in users_list:
        uid = u.get("user_id") if isinstance(u, dict) else getattr(u, "user_id", None)
        if not uid:
            continue
        fname = u.get("first_name", "") if isinstance(u, dict) else getattr(u, "first_name", "")
        raw_uname = u.get("username") if isinstance(u, dict) else getattr(u, "username", None)
        uname = _format_username(raw_uname)
        jdate = u.get("joined_date", now_iso) if isinstance(u, dict) else getattr(u, "joined_date", now_iso)
        lseen = u.get("last_seen", now_iso) if isinstance(u, dict) else getattr(u, "last_seen", now_iso)
        to_save.append((uid, uname, fname, jdate, lseen, now_iso))
        _synced_usernames[uid] = uname

    if not to_save:
        return

    async with _write_lock:
        try:
            db = await _open_db()
            await db.executemany("""
                INSERT INTO shared_users
                    (user_id, username, first_name, joined_date, last_seen, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(user_id) DO UPDATE SET
                    username   = COALESCE(excluded.username, shared_users.username),
                    first_name = excluded.first_name,
                    last_seen  = excluded.last_seen,
                    updated_at = excluded.updated_at
            """, to_save)
            await db.commit()
            await db.close()
        except Exception as e:
            print(f"⚠️ [SharedSync] flush_shared_users_batch error: {e}")


async def delete_shared_users_batch(uids: list[int]) -> None:
    """Delete users from central DB shared_users table."""
    if not _db_ready or not uids:
        return
    for uid in uids:
        _synced_usernames.pop(uid, None)
    async with _write_lock:
        try:
            db = await _open_db()
            await db.executemany(
                "DELETE FROM shared_users WHERE user_id = ?",
                [(uid,) for uid in uids]
            )
            await db.commit()
            await db.close()
            print(f"🗑️ [SharedSync] Deleted {len(uids)} users from central DB")
        except Exception as e:
            print(f"⚠️ [SharedSync] delete_shared_users error: {e}")
