"""
User State Storage Module — SQLite + In-Memory Write-Behind Cache
-----------------------------------------------------------------
Architecture:
  • All READS  → instant from in-memory dict (zero I/O)
  • All WRITES → update in-memory dict + add user_id to _dirty_set
  • Background task flushes dirty users to SQLite every 10 seconds
  • On shutdown, does a final forced flush

This gives the bot zero-lag writes on the hot path while keeping
data safely persisted to a proper indexed database.
"""

import json
import os
import asyncio
import aiosqlite
from datetime import datetime, timezone, timedelta
from typing import Dict, Any, Optional, Set

# ── Config ────────────────────────────────────────────────────────────────────
DB_FILE         = "user_states.db"
OLD_JSON_FILE   = "user_states.json"        # migrated automatically if present
FLUSH_INTERVAL  = 30                         # seconds between background flushes
MAX_SEEN_VIDEOS = 5000                       # cap per user to keep DB lean

# Module-level IST offset — avoids recreating timedelta on every new user init
_IST_OFFSET = timedelta(hours=5, minutes=30)

# ── In-memory state ───────────────────────────────────────────────────────────
_cache: Dict[int, Dict[str, Any]] = {}       # THE single source of truth for reads
_dirty: Set[int] = set()                     # user_ids that need writing to DB
_flush_task: Optional[asyncio.Task] = None
_db_initialized: bool = False
_persistent_db = None                        # reused connection (avoids open/close every flush)


# ── Helpers ───────────────────────────────────────────────────────────────────
def _ser_dt(dt) -> Optional[str]:
    """Serialize datetime → ISO string."""
    if dt is None:
        return None
    if isinstance(dt, datetime):
        return dt.isoformat()
    return dt

def _des_dt(s) -> Optional[datetime]:
    """Deserialize ISO string → timezone-aware datetime (always UTC)."""
    if s is None or not isinstance(s, str):
        return None
    try:
        dt = datetime.fromisoformat(s)
        # Older rows may have been stored without timezone info — assume UTC
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except ValueError:
        return None


# ── Database schema ───────────────────────────────────────────────────────────
_CREATE_TABLE = """
CREATE TABLE IF NOT EXISTS users (
    user_id            INTEGER PRIMARY KEY,
    seen_videos        TEXT    NOT NULL DEFAULT '[]',
    hourly_count       INTEGER NOT NULL DEFAULT 0,
    last_reset         TEXT,
    premium_until      TEXT,
    ad_link            TEXT,
    ad_token           TEXT,
    downloaded_count   INTEGER NOT NULL DEFAULT 0,
    failed_message_ids TEXT    NOT NULL DEFAULT '[]',
    seen_by_channel    TEXT    NOT NULL DEFAULT '{}',
    failed_by_channel  TEXT    NOT NULL DEFAULT '{}',
    updated_at         TEXT    NOT NULL DEFAULT (datetime('now'))
)
"""
_CREATE_IDX_PREMIUM = """
CREATE INDEX IF NOT EXISTS idx_premium
    ON users(premium_until)
    WHERE premium_until IS NOT NULL
"""
_UPSERT = """
INSERT INTO users
    (user_id, seen_videos, hourly_count, last_reset, premium_until,
     ad_link, ad_token, downloaded_count, failed_message_ids,
     seen_by_channel, failed_by_channel, updated_at)
VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, datetime('now'))
ON CONFLICT(user_id) DO UPDATE SET
    seen_videos        = excluded.seen_videos,
    hourly_count       = excluded.hourly_count,
    last_reset         = excluded.last_reset,
    premium_until      = excluded.premium_until,
    ad_link            = excluded.ad_link,
    ad_token           = excluded.ad_token,
    downloaded_count   = excluded.downloaded_count,
    failed_message_ids = excluded.failed_message_ids,
    seen_by_channel    = excluded.seen_by_channel,
    failed_by_channel  = excluded.failed_by_channel,
    updated_at         = excluded.updated_at
"""


def _des_channel_sets(raw: Any) -> Dict[str, Set[int]]:
    """Deserialize JSON mapping {channel_key: [id, ...]} into {channel_key: set[int]}."""
    if not raw or not isinstance(raw, str):
        return {}
    try:
        parsed = json.loads(raw)
        if not isinstance(parsed, dict):
            return {}
        return {
            str(k): {int(x) for x in v}
            for k, v in parsed.items()
            if isinstance(v, list)
        }
    except Exception:
        return {}


def _ser_channel_sets(mapping: Any, cap: Optional[int] = None) -> str:
    """Serialize {channel_key: set[int]} cleanly into JSON."""
    if not isinstance(mapping, dict):
        return "{}"
    out: Dict[str, list] = {}
    for k, v in mapping.items():
        if not v:
            continue
        lst = list(v)
        if cap and len(lst) > cap:
            lst = lst[-cap:]
        out[str(k)] = lst
    return json.dumps(out)


# ── Init ──────────────────────────────────────────────────────────────────────
async def init_db():
    """
    Create the SQLite database, load all users into the cache,
    and migrate data from old JSON file if it exists.
    Called once from post_init (async context).
    """
    global _db_initialized

    async with aiosqlite.connect(DB_FILE) as db:
        # Enable WAL mode — much faster for concurrent reads + writes
        await db.execute("PRAGMA journal_mode=WAL")
        await db.execute("PRAGMA synchronous=NORMAL")   # safe + fast
        await db.execute("PRAGMA cache_size=-32000")    # 32 MB page cache
        await db.execute(_CREATE_TABLE)
        await db.execute(_CREATE_IDX_PREMIUM)
        # Auto-migrate existing DBs without losing data
        async with db.execute("PRAGMA table_info(users)") as cur:
            cols = {row[1] for row in await cur.fetchall()}
        if "seen_by_channel" not in cols:
            await db.execute("ALTER TABLE users ADD COLUMN seen_by_channel TEXT NOT NULL DEFAULT '{}'")
        if "failed_by_channel" not in cols:
            await db.execute("ALTER TABLE users ADD COLUMN failed_by_channel TEXT NOT NULL DEFAULT '{}'")
        await db.commit()

    # Load all existing rows into cache
    await _load_all_into_cache()

    # Migrate from old JSON file if SQLite is empty and JSON exists
    if not _cache and os.path.exists(OLD_JSON_FILE):
        print(f"📦 Migrating data from {OLD_JSON_FILE} → {DB_FILE} ...")
        await _migrate_from_json()

    _db_initialized = True
    now_utc = datetime.now(timezone.utc)
    premium_count = sum(
        1 for s in _cache.values()
        if isinstance(s.get('premium_until'), datetime) and s['premium_until'] > now_utc
    )
    print(f"🗄️  SQLite DB ready: {DB_FILE}")
    print(f"   👥 {len(_cache)} users loaded into memory cache")
    if premium_count:
        print(f"   💎 {premium_count} active premium users")


async def _load_all_into_cache():
    """Read every row from users table into _cache.
    seen_videos and failed_message_ids are stored as Python sets in memory
    so get_random_video() never has to reconstruct them.
    """
    async with aiosqlite.connect(DB_FILE) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("SELECT * FROM users") as cur:
            async for row in cur:
                uid = row["user_id"]
                _cache[uid] = {
                    # ← sets in memory, serialised to lists for DB only
                    "seen_videos":        set(json.loads(row["seen_videos"] or "[]")),
                    "hourly_count":       row["hourly_count"],
                    "last_reset":         _des_dt(row["last_reset"]),
                    "premium_until":      _des_dt(row["premium_until"]),
                    "ad_link":            row["ad_link"],
                    "ad_token":           row["ad_token"],
                    "downloaded_count":   row["downloaded_count"],
                    "failed_message_ids": set(json.loads(row["failed_message_ids"] or "[]")),
                    "seen_by_channel":    _des_channel_sets(row["seen_by_channel"] if "seen_by_channel" in row.keys() else "{}"),
                    "failed_by_channel":  _des_channel_sets(row["failed_by_channel"] if "failed_by_channel" in row.keys() else "{}"),
                }


async def _migrate_from_json():
    """One-time migration: read old JSON → write to SQLite → rename JSON as backup."""
    try:
        with open(OLD_JSON_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)

        async with aiosqlite.connect(DB_FILE) as db:
            for uid_str, state in data.items():
                uid = int(uid_str)
                sv = state.get("seen_videos", [])
                if len(sv) > MAX_SEEN_VIDEOS:
                    sv = list(sv)[-MAX_SEEN_VIDEOS:]  # handle list or set
                _cache[uid] = {
                    "seen_videos":        set(sv),
                    "hourly_count":       state.get("hourly_count", 0),
                    "last_reset":         _des_dt(state.get("last_reset")),
                    "premium_until":      _des_dt(state.get("premium_until")),
                    "ad_link":            state.get("ad_link"),
                    "ad_token":           state.get("ad_token"),
                    "downloaded_count":   state.get("downloaded_count", 0),
                    "failed_message_ids": set(state.get("failed_message_ids", [])),
                }
                await db.execute(_UPSERT, _row_params(uid, _cache[uid]))
            await db.commit()

        # Rename old file so we never migrate twice
        os.rename(OLD_JSON_FILE, OLD_JSON_FILE + ".migrated")
        print(f"✅ Migrated {len(_cache)} users. Old file → {OLD_JSON_FILE}.migrated")
    except Exception as e:
        print(f"⚠️ Migration error: {e}")


# ── Background flush loop ─────────────────────────────────────────────────────
def start_flush_loop() -> asyncio.Task:
    """Start the background task that flushes dirty users every FLUSH_INTERVAL seconds."""
    global _flush_task
    _flush_task = asyncio.create_task(_flush_loop(), name="db_flush_loop")
    return _flush_task


async def _flush_loop():
    """Background coroutine — flushes dirty users to SQLite every FLUSH_INTERVAL seconds."""
    while True:
        try:
            await asyncio.sleep(FLUSH_INTERVAL)
            await _flush_dirty()
        except asyncio.CancelledError:
            await _flush_dirty(force=True)   # Final save on shutdown
            break
        except Exception as e:
            print(f"⚠️ DB flush loop error: {e}")


async def _flush_dirty(force: bool = False):
    """Write all dirty users to SQLite in a single transaction.
    Reuses a persistent connection to avoid open/close overhead every cycle.
    """
    global _persistent_db
    if not _dirty:
        return

    to_save = list(_dirty)
    _dirty.clear()                     # Clear before await so new dirties aren't lost

    try:
        if _persistent_db is None:
            _persistent_db = await aiosqlite.connect(DB_FILE)
            await _persistent_db.execute("PRAGMA journal_mode=WAL")
            await _persistent_db.execute("PRAGMA synchronous=NORMAL")
        for uid in to_save:
            if uid in _cache:
                await _persistent_db.execute(_UPSERT, _row_params(uid, _cache[uid]))
        await _persistent_db.commit()
    except Exception as e:
        _dirty.update(to_save)         # Re-queue on failure so data isn't lost
        # Connection may be broken — force reconnect next cycle
        try:
            if _persistent_db:
                await _persistent_db.close()
        except Exception:
            pass
        _persistent_db = None


def stop_flush_loop():
    """Cancel the background flush task (triggers final forced flush via CancelledError)."""
    if _flush_task and not _flush_task.done():
        _flush_task.cancel()


async def close_persistent_db():
    """Close the persistent DB connection — call from post_shutdown after stop_flush_loop."""
    global _persistent_db
    if _persistent_db:
        try:
            await _persistent_db.close()
        except Exception:
            pass
        _persistent_db = None


def _row_params(uid: int, state: Dict[str, Any]) -> tuple:
    """Build the parameter tuple for the UPSERT statement.
    Converts in-memory sets to lists for JSON serialisation.
    """
    sv = state.get("seen_videos", set())
    sv_list = list(sv) if isinstance(sv, set) else list(sv)
    if len(sv_list) > MAX_SEEN_VIDEOS:
        sv_list = sv_list[-MAX_SEEN_VIDEOS:]

    fids = state.get("failed_message_ids", set())
    fids_list = list(fids) if isinstance(fids, set) else list(fids)

    return (
        uid,
        json.dumps(sv_list),
        state.get("hourly_count", 0),
        _ser_dt(state.get("last_reset")),
        _ser_dt(state.get("premium_until")),
        state.get("ad_link"),
        state.get("ad_token"),
        state.get("downloaded_count", 0),
        json.dumps(fids_list),
        _ser_channel_sets(state.get("seen_by_channel"), cap=MAX_SEEN_VIDEOS),
        _ser_channel_sets(state.get("failed_by_channel")),
    )


# ── Public API  (called by video69_bot.py — keeps same interface) ─────────────
def load_user_states() -> Dict[int, Dict[str, Any]]:
    """Return the in-memory cache (populated by init_db at startup)."""
    return _cache


def save_user_states(states: Dict[int, Dict[str, Any]], _hint_uid: int = None):
    """
    Mark user(s) as dirty for background flush (returns instantly, no I/O).
    Pass _hint_uid to mark only one user; otherwise all users in `states` are marked.
    """
    if _hint_uid is not None:
        _dirty.add(_hint_uid)
    else:
        _dirty.update(states.keys())


def save_user_state(user_id: int):
    """Mark a single user as dirty — cheapest possible way to schedule a save."""
    _dirty.add(user_id)


def init_user_state_data(user_id: int, states: Dict[int, Dict[str, Any]]) -> Dict[str, Any]:
    """Initialize user state with defaults if not present."""
    if user_id in states:
        return states[user_id]

    # last_reset = start of current day in IST (midnight), converted back to UTC
    now = datetime.now(timezone.utc)
    now_ist = now + _IST_OFFSET
    midnight_ist = now_ist.replace(hour=0, minute=0, second=0, microsecond=0)
    last_reset = midnight_ist - _IST_OFFSET   # store as UTC

    new_state = {
        "seen_videos":        set(),
        "hourly_count":       0,
        "last_reset":         last_reset,
        "premium_until":      None,
        "ad_link":            None,
        "ad_token":           None,
        "downloaded_count":   0,
        "failed_message_ids": set(),
        "seen_by_channel":    {},
        "failed_by_channel":  {},
    }
    states[user_id] = new_state
    save_user_state(user_id)
    return new_state


def cleanup_expired_data(states: Dict[int, Dict[str, Any]]) -> int:
    """Clear expired premium tokens. premium_until is already a datetime in memory."""
    now = datetime.now(timezone.utc)
    cleaned = 0
    for uid, state in states.items():
        puntil = state.get("premium_until")
        # Already a datetime in memory — no _des_dt() needed
        if isinstance(puntil, datetime) and now > puntil and state.get("ad_token"):
            state["ad_token"] = None
            state["ad_link"]  = None
            save_user_state(uid)
            cleaned += 1
    return cleaned


def get_premium_users_count(states: Dict[int, Dict[str, Any]]) -> int:
    now = datetime.now(timezone.utc)
    return sum(
        1 for s in states.values()
        if isinstance(s.get("premium_until"), datetime) and s["premium_until"] > now
    )


def get_stats(states: Dict[int, Dict[str, Any]]) -> Dict[str, Any]:
    now = datetime.now(timezone.utc)
    total  = len(states)
    prem   = 0
    videos = 0
    for s in states.values():
        puntil = s.get("premium_until")
        if isinstance(puntil, datetime) and puntil > now:
            prem += 1
        videos += len(s.get("seen_videos", set()))
        sbc = s.get("seen_by_channel")
        if isinstance(sbc, dict):
            videos += sum(len(v) for v in sbc.values())
    return {
        "total_users":          total,
        "premium_users":        prem,
        "free_users":           total - prem,
        "total_videos_watched": videos,
        "avg_videos_per_user":  videos / total if total else 0,
    }
