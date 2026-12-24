"""
broadcast_bot.py — Standalone Admin-Only Scheduled Broadcast Bot
----------------------------------------------------------------
Completely independent script from video69_bot.py (start separately!).

Features:
  - Strictly Admin-only (non-admin users are blocked from starting/using it).
  - Admin selects an available 24-hour slot (or sends immediately) and sends a
    post (text, photo, video <= 20 MB, GIF, document, audio, voice, sticker).
  - Schedules the post in premium_shared.db (survives restarts) and broadcasts
    automatically across ALL active video bots at the scheduled IST time.
  - Sends live-updating progress status to Admin (progress bar, total sent,
    unique users reached, failed count, elapsed time, and per-bot live counts).
  - Enforces <= 10 users/sec per video bot token with RetryAfter handling.
  - Automatically deletes the broadcast from ALL video bots after 24 hours
    (with live deletion progress and full nohup/file logging).

Setup in .env:
    BROADCAST_BOT_TOKEN=<token_from_BotFather>
    ADMIN_USER_ID=7708376300

Run separately:
    nohup python3 -u broadcast_bot.py >> broadcast_nohup.out 2>&1 &
"""

import asyncio
import html
import io
import json
import logging
import os
import random
import re
import signal
import sys
import time as _time
import traceback
import warnings
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any, Optional

import aiosqlite
from dotenv import dotenv_values, load_dotenv

# ── Force unbuffered stdout/stderr so nohup captures live logs immediately ────
try:
    sys.stdout.reconfigure(line_buffering=True)
    sys.stderr.reconfigure(line_buffering=True)
except Exception:
    pass

from telegram import Bot, InlineKeyboardButton, InlineKeyboardMarkup, MessageEntity, Update
from telegram.error import RetryAfter
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    ConversationHandler,
    MessageHandler,
    filters,
)
from telegram.request import HTTPXRequest
from telegram.warnings import PTBUserWarning

warnings.filterwarnings("ignore", category=PTBUserWarning)

import premium_sync
from bot_fleet import _build_configs_from_map, _norm_token, mask_token

# ── Paths & Environment ───────────────────────────────────────────────────────
_BOT_DIR = os.path.dirname(os.path.abspath(__file__))
_ENV_FILE = os.path.join(_BOT_DIR, ".env")
_LOG_FILE = os.path.join(_BOT_DIR, "broadcast_bot.log")

load_dotenv(dotenv_path=_ENV_FILE, override=True)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
    handlers=[
        logging.StreamHandler(sys.stdout),
        logging.FileHandler(_LOG_FILE, encoding="utf-8"),
    ],
)
logger = logging.getLogger("broadcast_bot")
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)

# ── Configuration ─────────────────────────────────────────────────────────────
_IST = timezone(timedelta(hours=5, minutes=30))

DEFAULT_ADMIN_USER_ID = 7708376300
ADMIN_USER_ID = int(os.getenv("ADMIN_USER_ID", str(DEFAULT_ADMIN_USER_ID)) or DEFAULT_ADMIN_USER_ID)
_EXTRA_ADMIN_IDS = {
    int(x.strip())
    for x in re.split(r"[,;\s]+", str(os.getenv("BROADCAST_ADMIN_IDS", "") or ""))
    if x.strip().isdigit()
}
ADMIN_USER_IDS = {ADMIN_USER_ID} | _EXTRA_ADMIN_IDS

BROADCAST_BOT_TOKEN = _norm_token(
    os.getenv("BROADCAST_BOT_TOKEN", "") or os.getenv("BROADCAST_TOKEN", "")
)
BROADCAST_RATE_PER_SEC = max(1, int(os.getenv("BROADCAST_RATE_PER_SEC", "10")))
BROADCAST_MIN_INTERVAL = 1.0 / BROADCAST_RATE_PER_SEC
BROADCAST_TTL_HOURS = max(1, int(os.getenv("BROADCAST_TTL_HOURS", "24")))
SLOT_DURATION_HOURS = max(1, int(os.getenv("BROADCAST_SLOT_DURATION_HOURS", str(BROADCAST_TTL_HOURS))))
DAILY_DOWNLOAD_LIMIT = max(1, int(os.getenv("DAILY_DOWNLOAD_LIMIT", "100")))
SEND_WELCOME_AFTER_BROADCAST = str(
    os.getenv("SEND_WELCOME_AFTER_BROADCAST", "1")
).strip().lower() not in ("0", "false", "no", "off")
LIVE_STATUS_INTERVAL_SEC = max(2.0, float(os.getenv("BROADCAST_LIVE_UPDATE_SEC", "3.0")))
SCHEDULER_POLL_SEC = max(5, int(os.getenv("BROADCAST_SCHEDULER_POLL_SEC", "10")))
_TELEGRAM_MAX_DOWNLOAD_BYTES = 20 * 1024 * 1024  # 20 MB Bot API download limit

# ConversationHandler states
_STATE_CHOOSE_DATE = 1
_STATE_CHOOSE_TIME = 2
_STATE_SEND_POST = 3

ACTIVE_SLOT_STATUSES = ("scheduled", "sending", "live")

_db_lock = asyncio.Lock()
_db_ready = False
_db_path_override: Optional[str] = None
_scheduler_task: Optional[asyncio.Task] = None
_broadcast_app: Optional[Application] = None
_check_users_running: bool = False
_manual_hint_running: bool = False


# ── Helpers ───────────────────────────────────────────────────────────────────

def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


def _to_iso(dt: datetime) -> str:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat()


def _from_iso(raw: Optional[str]) -> Optional[datetime]:
    if not raw:
        return None
    dt = datetime.fromisoformat(str(raw))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def format_ist(dt_utc: Optional[datetime], with_year: bool = False) -> str:
    if dt_utc is None:
        return "—"
    if dt_utc.tzinfo is None:
        dt_utc = dt_utc.replace(tzinfo=timezone.utc)
    dt_ist = dt_utc.astimezone(_IST)
    fmt = "%d %b %Y, %I:%M %p IST" if with_year else "%d %b, %I:%M %p IST"
    return dt_ist.strftime(fmt)


def _is_admin(user_id: Optional[int]) -> bool:
    return user_id is not None and int(user_id) in ADMIN_USER_IDS


def _progress_bar(done: int, total: int, width: int = 10) -> str:
    if total <= 0:
        return f"[{'░' * width}] 0%"
    ratio = min(1.0, max(0.0, done / total))
    filled = int(round(ratio * width))
    pct = int(round(ratio * 100))
    return f"[{'█' * filled}{'░' * (width - filled)}] {pct}%"


def _build_http_request() -> HTTPXRequest:
    return HTTPXRequest(
        connection_pool_size=32,
        pool_timeout=30.0,
        connect_timeout=15.0,
        read_timeout=45.0,
        write_timeout=45.0,
    )


def _get_db_path() -> str:
    return _db_path_override or premium_sync.SHARED_DB_PATH


async def _open_db() -> aiosqlite.Connection:
    db = await aiosqlite.connect(_get_db_path(), timeout=15)
    await db.execute("PRAGMA journal_mode=WAL")
    await db.execute("PRAGMA synchronous=NORMAL")
    await db.execute("PRAGMA busy_timeout=5000")
    return db


# ══════════════════════════════════════════════════════════════════════════════
#  SQLITE SCHEMA & SCHEDULED BROADCAST PERSISTENCE (premium_shared.db)
# ══════════════════════════════════════════════════════════════════════════════

_DDL = """
CREATE TABLE IF NOT EXISTS scheduled_broadcasts (
    job_id              TEXT PRIMARY KEY,
    label               TEXT NOT NULL,
    scheduled_start_utc TEXT NOT NULL,
    scheduled_end_utc   TEXT NOT NULL,
    payload_json        TEXT NOT NULL DEFAULT '{}',
    source_chat_id      INTEGER NOT NULL DEFAULT 0,
    source_message_id   INTEGER NOT NULL DEFAULT 0,
    status              TEXT NOT NULL DEFAULT 'scheduled',
    sent_count          INTEGER NOT NULL DEFAULT 0,
    unique_users        INTEGER NOT NULL DEFAULT 0,
    failed_count        INTEGER NOT NULL DEFAULT 0,
    delete_at_utc       TEXT,
    status_chat_id      INTEGER,
    status_message_id   INTEGER,
    created_at          TEXT NOT NULL,
    sent_at             TEXT,
    deleted_at          TEXT,
    error_msg           TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_sched_bc_status_start
    ON scheduled_broadcasts(status, scheduled_start_utc);
CREATE INDEX IF NOT EXISTS idx_sched_bc_status_delete
    ON scheduled_broadcasts(status, delete_at_utc);

CREATE TABLE IF NOT EXISTS scheduled_broadcast_deliveries (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id     TEXT NOT NULL,
    bot_token  TEXT NOT NULL,
    chat_id    INTEGER NOT NULL,
    message_id INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_sched_bc_deliv_job
    ON scheduled_broadcast_deliveries(job_id);
"""


async def init_broadcast_db(db_path: Optional[str] = None) -> None:
    """Initialize scheduled broadcast & 24h auto-delete tables in premium_shared.db."""
    global _db_ready, _db_path_override
    if db_path is not None:
        _db_path_override = db_path
        _db_ready = False
    async with _db_lock:
        db = await _open_db()
        try:
            await db.executescript(_DDL)
            # Recover any deletion interrupted by a sudden restart
            await db.execute("UPDATE scheduled_broadcasts SET status = 'live' WHERE status = 'deleting'")
            await db.commit()
            _db_ready = True
        finally:
            await db.close()


async def _ensure_db() -> None:
    if not _db_ready:
        await init_broadcast_db()


def _decode_job_row(row: dict[str, Any]) -> dict[str, Any]:
    out = dict(row)
    try:
        out["payload"] = json.loads(out.get("payload_json") or "{}")
    except Exception:
        out["payload"] = {}
    out["start_dt"] = _from_iso(out.get("scheduled_start_utc"))
    out["end_dt"] = _from_iso(out.get("scheduled_end_utc"))
    out["delete_dt"] = _from_iso(out.get("delete_at_utc"))
    return out


async def _fetch_active_intervals_unlocked(
    db: aiosqlite.Connection,
    now_utc: datetime,
) -> list[tuple[datetime, datetime, dict[str, Any]]]:
    placeholders = ",".join("?" for _ in ACTIVE_SLOT_STATUSES)
    db.row_factory = aiosqlite.Row
    intervals: list[tuple[datetime, datetime, dict[str, Any]]] = []
    async with db.execute(
        f"""
        SELECT * FROM scheduled_broadcasts
        WHERE status IN ({placeholders})
          AND COALESCE(delete_at_utc, scheduled_end_utc) > ?
        ORDER BY scheduled_start_utc ASC
        """,
        (*ACTIVE_SLOT_STATUSES, _to_iso(now_utc)),
    ) as cur:
        for r in await cur.fetchall():
            rec = _decode_job_row(dict(r))
            start_dt = rec["start_dt"]
            end_dt = rec["delete_dt"] or rec["end_dt"]
            if start_dt and end_dt:
                intervals.append((start_dt, end_dt, rec))
    intervals.sort(key=lambda x: x[0])
    return intervals


def _find_overlap(
    intervals: list[tuple[datetime, datetime, Any]],
    start_utc: datetime,
    duration_hours: int = SLOT_DURATION_HOURS,
) -> Optional[tuple[datetime, datetime, Any]]:
    end_utc = start_utc + timedelta(hours=duration_hours)
    for b_start, b_end, rec in intervals:
        if start_utc < b_end and end_utc > b_start:
            return (b_start, b_end, rec)
    return None


def _next_clean_hour_ist(now_utc: datetime, min_lead_minutes: int = 5) -> datetime:
    target = (now_utc + timedelta(minutes=min_lead_minutes)).astimezone(_IST)
    floored = target.replace(minute=0, second=0, microsecond=0)
    if target > floored:
        floored += timedelta(hours=1)
    return floored


async def get_active_slot_jobs(now_utc: Optional[datetime] = None) -> list[dict[str, Any]]:
    await _ensure_db()
    ref_now = now_utc or _now_utc()
    db = await _open_db()
    try:
        intervals = await _fetch_active_intervals_unlocked(db, ref_now)
        return [x[2] for x in intervals]
    finally:
        await db.close()


async def is_slot_free(
    start_utc: datetime,
    now_utc: Optional[datetime] = None,
    duration_hours: int = SLOT_DURATION_HOURS,
) -> tuple[bool, Optional[dict[str, Any]]]:
    await _ensure_db()
    ref_now = now_utc or _now_utc()
    db = await _open_db()
    try:
        intervals = await _fetch_active_intervals_unlocked(db, ref_now)
        hit = _find_overlap(intervals, start_utc, duration_hours=duration_hours)
        return (hit is None, hit[2] if hit else None)
    finally:
        await db.close()


async def get_earliest_free_slot_ist(
    now_utc: Optional[datetime] = None,
    duration_hours: int = SLOT_DURATION_HOURS,
) -> tuple[datetime, list[dict[str, Any]]]:
    """Compute earliest non-overlapping 24-hour slot start time in IST."""
    await _ensure_db()
    ref_now = now_utc or _now_utc()
    cand_utc = _next_clean_hour_ist(ref_now, min_lead_minutes=5).astimezone(timezone.utc)

    db = await _open_db()
    try:
        intervals = await _fetch_active_intervals_unlocked(db, ref_now)
    finally:
        await db.close()

    for b_start, b_end, _ in intervals:
        if b_end <= cand_utc:
            continue
        if cand_utc + timedelta(hours=duration_hours) <= b_start:
            break
        cand_utc = b_end

    return cand_utc.astimezone(_IST), [x[2] for x in intervals]


async def get_available_times_for_date_ist(
    target_date_ist: date,
    now_utc: Optional[datetime] = None,
    duration_hours: int = SLOT_DURATION_HOURS,
) -> list[datetime]:
    """Return sorted non-overlapping start times (IST) on target_date_ist."""
    await _ensure_db()
    ref_now = now_utc or _now_utc()
    min_start_utc = ref_now + timedelta(minutes=2)

    db = await _open_db()
    try:
        intervals = await _fetch_active_intervals_unlocked(db, ref_now)
    finally:
        await db.close()

    candidates: set[datetime] = {
        datetime(target_date_ist.year, target_date_ist.month, target_date_ist.day, hr, 0, tzinfo=_IST)
        for hr in range(24)
    }
    for _, b_end, _ in intervals:
        b_end_ist = b_end.astimezone(_IST).replace(second=0, microsecond=0)
        if b_end_ist.date() == target_date_ist:
            candidates.add(b_end_ist)

    avail: list[datetime] = []
    for cand_ist in sorted(candidates):
        cand_utc = cand_ist.astimezone(timezone.utc)
        if cand_utc < min_start_utc:
            continue
        if _find_overlap(intervals, cand_utc, duration_hours=duration_hours) is None:
            avail.append(cand_ist)
    return avail


def parse_custom_ist_datetime(raw_text: str, now_utc: Optional[datetime] = None) -> Optional[datetime]:
    """Parse flexible IST date/time text like '21 Dec 12:30 PM', 'today 6 PM', '22/12 18:00'."""
    s = re.sub(r"\s+", " ", str(raw_text or "").strip())
    if not s:
        return None
    s_clean = re.sub(r"\bist\b", "", s, flags=re.IGNORECASE).strip()
    now_ist = (now_utc or _now_utc()).astimezone(_IST)

    m_rel = re.match(r"^(today|tomorrow)\s+(.+)$", s_clean, flags=re.IGNORECASE)
    if m_rel:
        base_d = now_ist.date() + (timedelta(days=1) if m_rel.group(1).lower() == "tomorrow" else timedelta(days=0))
        t_part = m_rel.group(2).strip()
        for tfmt in ("%I:%M %p", "%I %p", "%I:%M%p", "%I%p", "%H:%M"):
            try:
                tp = datetime.strptime(t_part.upper(), tfmt)
                return datetime(base_d.year, base_d.month, base_d.day, tp.hour, tp.minute, tzinfo=_IST)
            except ValueError:
                continue
        return None

    s_norm = re.sub(r"(\d)(am|pm)\b", r"\1 \2", s_clean, flags=re.IGNORECASE)
    s_norm = re.sub(r"\s+", " ", s_norm.replace(",", " ")).strip()

    for fmt in (
        "%d %b %Y %I:%M %p", "%d %b %Y %I %p", "%d %B %Y %I:%M %p", "%d %B %Y %I %p",
        "%d %b %Y %H:%M", "%d-%m-%Y %I:%M %p", "%d-%m-%Y %I %p", "%d-%m-%Y %H:%M",
        "%d/%m/%Y %I:%M %p", "%d/%m/%Y %I %p", "%d/%m/%Y %H:%M",
        "%Y-%m-%d %H:%M", "%Y-%m-%d %I:%M %p",
    ):
        try:
            return datetime.strptime(s_norm, fmt).replace(tzinfo=_IST)
        except ValueError:
            continue

    for fmt in (
        "%d %b %I:%M %p", "%d %b %I %p", "%d %B %I:%M %p", "%d %B %I %p",
        "%d %b %H:%M", "%d-%m %I:%M %p", "%d-%m %I %p", "%d-%m %H:%M",
        "%d/%m %I:%M %p", "%d/%m %I %p", "%d/%m %H:%M",
    ):
        try:
            cand = datetime.strptime(s_norm, fmt).replace(year=now_ist.year, tzinfo=_IST)
            if cand < now_ist - timedelta(days=30):
                cand = cand.replace(year=now_ist.year + 1)
            return cand
        except ValueError:
            continue
    return None


async def create_scheduled_broadcast(
    *,
    scheduled_start_utc: datetime,
    payload_dict: dict[str, Any],
    source_chat_id: int,
    source_message_id: int,
    duration_hours: int = SLOT_DURATION_HOURS,
    now_utc: Optional[datetime] = None,
) -> dict[str, Any]:
    """Persist a new admin-scheduled broadcast job into premium_shared.db."""
    await _ensure_db()
    ref_now = now_utc or _now_utc()
    start_utc = scheduled_start_utc.astimezone(timezone.utc)
    end_utc = start_utc + timedelta(hours=int(duration_hours))
    ist_start = start_utc.astimezone(_IST)
    job_id = f"BC{ist_start.strftime('%d%m')}_{random.randint(1000, 9999)}"
    label = ist_start.strftime("%d %b %I:%M %p")

    async with _db_lock:
        db = await _open_db()
        try:
            await db.execute(
                """
                INSERT INTO scheduled_broadcasts (
                    job_id, label, scheduled_start_utc, scheduled_end_utc,
                    payload_json, source_chat_id, source_message_id,
                    status, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, 'scheduled', ?)
                """,
                (
                    job_id,
                    label,
                    _to_iso(start_utc),
                    _to_iso(end_utc),
                    json.dumps(payload_dict or {}, ensure_ascii=False),
                    int(source_chat_id),
                    int(source_message_id),
                    _to_iso(ref_now),
                ),
            )
            await db.commit()
            db.row_factory = aiosqlite.Row
            async with db.execute("SELECT * FROM scheduled_broadcasts WHERE job_id = ?", (job_id,)) as cur:
                return _decode_job_row(dict(await cur.fetchone()))
        finally:
            await db.close()


async def get_scheduled_job(job_id: str) -> Optional[dict[str, Any]]:
    await _ensure_db()
    db = await _open_db()
    try:
        db.row_factory = aiosqlite.Row
        async with db.execute("SELECT * FROM scheduled_broadcasts WHERE job_id = ?", (job_id,)) as cur:
            row = await cur.fetchone()
            return _decode_job_row(dict(row)) if row else None
    finally:
        await db.close()


async def get_job_deliveries(job_id: str) -> list[tuple[str, int, int]]:
    await _ensure_db()
    db = await _open_db()
    try:
        async with db.execute(
            "SELECT bot_token, chat_id, message_id FROM scheduled_broadcast_deliveries WHERE job_id = ?",
            (job_id,),
        ) as cur:
            return [(str(r[0]), int(r[1]), int(r[2])) for r in await cur.fetchall()]
    finally:
        await db.close()


async def list_active_jobs(limit: int = 20) -> list[dict[str, Any]]:
    await _ensure_db()
    placeholders = ",".join("?" for _ in ACTIVE_SLOT_STATUSES)
    db = await _open_db()
    try:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            f"""
            SELECT * FROM scheduled_broadcasts
            WHERE status IN ({placeholders})
            ORDER BY
                CASE status WHEN 'sending' THEN 0 WHEN 'scheduled' THEN 1 WHEN 'live' THEN 2 ELSE 3 END,
                scheduled_start_utc ASC
            LIMIT ?
            """,
            (*ACTIVE_SLOT_STATUSES, int(limit)),
        ) as cur:
            return [_decode_job_row(dict(r)) for r in await cur.fetchall()]
    finally:
        await db.close()


async def cancel_scheduled_job(job_id: str) -> tuple[bool, str]:
    await _ensure_db()
    async with _db_lock:
        db = await _open_db()
        try:
            async with db.execute("SELECT status FROM scheduled_broadcasts WHERE job_id = ?", (job_id,)) as cur:
                row = await cur.fetchone()
            if not row:
                return False, "Broadcast job not found."
            if row[0] != "scheduled":
                return False, f"Cannot cancel job with status '{row[0]}'."
            await db.execute(
                "UPDATE scheduled_broadcasts SET status = 'cancelled' WHERE job_id = ? AND status = 'scheduled'",
                (job_id,),
            )
            await db.commit()
            return True, "Scheduled broadcast cancelled."
        finally:
            await db.close()


async def claim_due_scheduled_jobs(now_utc: Optional[datetime] = None) -> list[dict[str, Any]]:
    await _ensure_db()
    now_iso = _to_iso(now_utc or _now_utc())
    claimed: list[dict[str, Any]] = []
    async with _db_lock:
        db = await _open_db()
        try:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                """
                SELECT * FROM scheduled_broadcasts
                WHERE status = 'scheduled' AND scheduled_start_utc <= ?
                ORDER BY scheduled_start_utc ASC
                """,
                (now_iso,),
            ) as cur:
                rows = [dict(r) for r in await cur.fetchall()]
            for r in rows:
                jid = r["job_id"]
                await db.execute(
                    "UPDATE scheduled_broadcasts SET status = 'sending' WHERE job_id = ? AND status = 'scheduled'",
                    (jid,),
                )
                rec = _decode_job_row(r)
                rec["status"] = "sending"
                claimed.append(rec)
            if rows:
                await db.commit()
        finally:
            await db.close()
    return claimed


async def mark_job_live(
    job_id: str,
    deliveries: list[tuple[str, int, int]],
    sent_count: int,
    unique_users: int,
    failed_count: int,
    ttl_hours: float = BROADCAST_TTL_HOURS,
    status_chat_id: Optional[int] = None,
    status_message_id: Optional[int] = None,
    sent_at_utc: Optional[datetime] = None,
) -> datetime:
    await _ensure_db()
    sent_at = sent_at_utc or _now_utc()
    delete_at = sent_at + timedelta(hours=float(ttl_hours))
    new_status = "live" if deliveries else "deleted"
    deleted_iso = _to_iso(sent_at) if not deliveries else None

    async with _db_lock:
        db = await _open_db()
        try:
            await db.execute(
                """
                UPDATE scheduled_broadcasts
                SET status = ?, sent_count = ?, unique_users = ?, failed_count = ?,
                    sent_at = ?, delete_at_utc = ?, scheduled_end_utc = ?,
                    status_chat_id = ?, status_message_id = ?, deleted_at = ?
                WHERE job_id = ?
                """,
                (
                    new_status,
                    int(sent_count),
                    int(unique_users),
                    int(failed_count),
                    _to_iso(sent_at),
                    _to_iso(delete_at),
                    _to_iso(delete_at),
                    status_chat_id,
                    status_message_id,
                    deleted_iso,
                    job_id,
                ),
            )
            await db.execute("DELETE FROM scheduled_broadcast_deliveries WHERE job_id = ?", (job_id,))
            if deliveries:
                await db.executemany(
                    "INSERT INTO scheduled_broadcast_deliveries (job_id, bot_token, chat_id, message_id) VALUES (?, ?, ?, ?)",
                    [(job_id, str(tok), int(uid), int(mid)) for tok, uid, mid in deliveries],
                )
            await db.commit()
        finally:
            await db.close()
    return delete_at


async def mark_job_failed(job_id: str, error_msg: str) -> None:
    await _ensure_db()
    async with _db_lock:
        db = await _open_db()
        try:
            await db.execute(
                "UPDATE scheduled_broadcasts SET status = 'failed', error_msg = ? WHERE job_id = ?",
                (str(error_msg or "")[:500], job_id),
            )
            await db.commit()
        finally:
            await db.close()


async def claim_due_auto_deletions(now_utc: Optional[datetime] = None) -> list[dict[str, Any]]:
    await _ensure_db()
    now_iso = _to_iso(now_utc or _now_utc())
    claimed: list[dict[str, Any]] = []
    async with _db_lock:
        db = await _open_db()
        try:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                """
                SELECT * FROM scheduled_broadcasts
                WHERE status = 'live' AND delete_at_utc IS NOT NULL AND delete_at_utc <= ?
                ORDER BY delete_at_utc ASC
                """,
                (now_iso,),
            ) as cur:
                rows = [dict(r) for r in await cur.fetchall()]
            for r in rows:
                jid = r["job_id"]
                await db.execute(
                    "UPDATE scheduled_broadcasts SET status = 'deleting' WHERE job_id = ? AND status = 'live'",
                    (jid,),
                )
                async with db.execute(
                    "SELECT bot_token, chat_id, message_id FROM scheduled_broadcast_deliveries WHERE job_id = ?",
                    (jid,),
                ) as dcur:
                    rec = _decode_job_row(r)
                    rec["deliveries"] = [(str(x[0]), int(x[1]), int(x[2])) for x in await dcur.fetchall()]
                    rec["status"] = "deleting"
                    claimed.append(rec)
            if rows:
                await db.commit()
        finally:
            await db.close()
    return claimed


async def claim_job_for_early_delete(job_id: str) -> Optional[dict[str, Any]]:
    await _ensure_db()
    async with _db_lock:
        db = await _open_db()
        try:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                "SELECT * FROM scheduled_broadcasts WHERE job_id = ? AND status = 'live'",
                (job_id,),
            ) as cur:
                row = await cur.fetchone()
            if not row:
                return None
            await db.execute(
                "UPDATE scheduled_broadcasts SET status = 'deleting' WHERE job_id = ? AND status = 'live'",
                (job_id,),
            )
            async with db.execute(
                "SELECT bot_token, chat_id, message_id FROM scheduled_broadcast_deliveries WHERE job_id = ?",
                (job_id,),
            ) as dcur:
                rec = _decode_job_row(dict(row))
                rec["deliveries"] = [(str(x[0]), int(x[1]), int(x[2])) for x in await dcur.fetchall()]
            await db.commit()
            return rec
        finally:
            await db.close()


async def mark_job_deleted(job_id: str) -> None:
    await _ensure_db()
    async with _db_lock:
        db = await _open_db()
        try:
            await db.execute(
                "UPDATE scheduled_broadcasts SET status = 'deleted', deleted_at = ? WHERE job_id = ?",
                (_to_iso(_now_utc()), job_id),
            )
            await db.execute("DELETE FROM scheduled_broadcast_deliveries WHERE job_id = ?", (job_id,))
            await db.commit()
        finally:
            await db.close()


# ══════════════════════════════════════════════════════════════════════════════
#  RATE LIMITER, VIDEO BOT CLIENT POOL & CROSS-BOT PAYLOAD
# ══════════════════════════════════════════════════════════════════════════════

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
        async with self._get_lock(bot_token):
            now = _time.monotonic()
            last = self._last_sent.get(bot_token)
            if last is not None:
                wait_for = self.min_interval - (now - last)
                if wait_for > 0:
                    await asyncio.sleep(wait_for)
            self._last_sent[bot_token] = _time.monotonic()

    async def backoff(self, bot_token: str, seconds: float) -> None:
        delay = max(0.5, float(seconds))
        async with self._get_lock(bot_token):
            await asyncio.sleep(delay)
            self._last_sent[bot_token] = _time.monotonic()


_rate_limiter = _BotRateLimiter()


async def _call_with_rate_limit(bot_token: str, action_fn, max_retries: int = 2, log_label: str = ""):
    for attempt in range(max_retries + 1):
        await _rate_limiter.wait(bot_token)
        try:
            return await action_fn()
        except RetryAfter as exc:
            if attempt >= max_retries:
                raise
            wait_sec = float(exc.retry_after) + 0.5
            logger.warning(
                "⏳ [RateLimit] %s RetryAfter %.1fs (attempt %d/%d)",
                log_label or mask_token(bot_token), wait_sec, attempt + 1, max_retries,
            )
            await _rate_limiter.backoff(bot_token, wait_sec)


def _classify_delivery_error(err: Exception) -> str:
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
            "user_is_blocked",
            "chat_write_forbidden",
            "bot was kicked",
        )
    ):
        return "unreachable"
    return "other"


class _CrossBotUnsupportedError(Exception):
    pass


class _CrossBotPayload:
    """Captures an admin post and delivers it across all target video bots (text + media <= 20 MB)."""

    def __init__(self, message, source_bot, source_token: str):
        self.source_bot = source_bot
        self.source_token = source_token or ""
        self.from_chat_id = getattr(message, "chat_id", 0)
        self.message_id = getattr(message, "message_id", 0)
        self.text = getattr(message, "text", None)
        self.entities = getattr(message, "entities", None)
        self.caption = getattr(message, "caption", None)
        self.caption_entities = getattr(message, "caption_entities", None)
        self.reply_markup = getattr(message, "reply_markup", None)
        self.has_spoiler = bool(getattr(message, "has_spoiler", False))
        self.media_kind: Optional[str] = None
        self.file_obj = None
        self.filename: str = ""
        self._raw_bytes: Optional[bytes] = None
        self._prepared = False
        self.cross_bot_error: Optional[str] = None
        self._prep_lock = asyncio.Lock()
        self._file_ids: dict[str, str] = {}
        self._upload_locks: dict[str, asyncio.Lock] = {}
        self._detect_media(message)

    def _detect_media(self, msg) -> None:
        if getattr(msg, "photo", None):
            self.media_kind = "photo"
            self.file_obj = msg.photo[-1]
            self.filename = "photo.jpg"
            return
        for kind, fallback_name in (
            ("video", "video.mp4"),
            ("document", "document.bin"),
            ("audio", "audio.mp3"),
            ("animation", "animation.mp4"),
            ("voice", "voice.ogg"),
            ("video_note", "video_note.mp4"),
            ("sticker", "sticker.webp"),
        ):
            obj = getattr(msg, kind, None)
            if obj is not None:
                self.media_kind = kind
                self.file_obj = obj
                self.filename = getattr(obj, "file_name", None) or fallback_name
                return

    def to_dict(self) -> dict[str, Any]:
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
    def from_dict(cls, data: dict[str, Any], source_bot, source_token: str) -> "_CrossBotPayload":
        obj = cls.__new__(cls)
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
        raw_cap = data.get("caption_entities")
        obj.caption_entities = (
            [MessageEntity.de_json(e, source_bot) for e in raw_cap if isinstance(e, dict)]
            if raw_cap else None
        )
        raw_kb = data.get("reply_markup")
        obj.reply_markup = (
            InlineKeyboardMarkup.de_json(raw_kb, source_bot)
            if isinstance(raw_kb, dict) else None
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

    async def _ensure_prepared(self) -> None:
        if self._prepared:
            return
        async with self._prep_lock:
            if self._prepared:
                return
            if self.media_kind and self.file_obj is not None:
                fsize = int(getattr(self.file_obj, "file_size", None) or 0)
                if fsize > _TELEGRAM_MAX_DOWNLOAD_BYTES:
                    self.cross_bot_error = (
                        "Media exceeds Telegram's 20 MB Bot API download limit for cross-bot sending."
                    )
                else:
                    try:
                        tg_file = await self.source_bot.get_file(self.file_obj.file_id)
                        self._raw_bytes = bytes(await tg_file.download_as_bytearray())
                    except Exception as exc:
                        self.cross_bot_error = f"Could not download media for cross-bot sending: {exc}"
            elif self.text is None:
                self.cross_bot_error = "Unsupported message type for cross-bot broadcast."
            self._prepared = True

    def _extract_file_id(self, sent_msg) -> Optional[str]:
        if not sent_msg or not self.media_kind:
            return None
        if self.media_kind == "photo":
            photos = getattr(sent_msg, "photo", None)
            return photos[-1].file_id if photos else None
        obj = getattr(sent_msg, self.media_kind, None)
        return getattr(obj, "file_id", None) if obj else None

    async def _send_media(self, target_bot, target_token: str, chat_id: int):
        cached_fid = self._file_ids.get(target_token)
        if cached_fid:
            media_arg = cached_fid
        else:
            media_arg = io.BytesIO(self._raw_bytes or b"")
            media_arg.name = self.filename

        kwargs: dict[str, Any] = {"chat_id": chat_id}
        if self.reply_markup is not None:
            kwargs["reply_markup"] = self.reply_markup
        if self.media_kind in ("photo", "video", "document", "audio", "animation", "voice"):
            if self.caption is not None:
                kwargs["caption"] = self.caption
            if self.caption_entities is not None:
                kwargs["caption_entities"] = self.caption_entities
        if self.media_kind in ("photo", "video", "animation") and self.has_spoiler:
            kwargs["has_spoiler"] = True

        kind = self.media_kind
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
            raise _CrossBotUnsupportedError(f"Unsupported media kind: {kind}")

        if not cached_fid:
            fid = self._extract_file_id(sent_msg)
            if fid:
                self._file_ids[target_token] = fid
        return sent_msg

    async def send_via(self, target_entry: dict[str, Any], chat_id: int):
        target_bot = target_entry["bot"]
        target_token = target_entry["token"]

        await self._ensure_prepared()
        if self.cross_bot_error:
            raise _CrossBotUnsupportedError(self.cross_bot_error)

        if self.media_kind:
            if target_token not in self._file_ids:
                u_lock = self._upload_locks.setdefault(target_token, asyncio.Lock())
                async with u_lock:
                    return await self._send_media(target_bot, target_token, chat_id)
            return await self._send_media(target_bot, target_token, chat_id)

        return await target_bot.send_message(
            chat_id=chat_id,
            text=self.text,
            entities=self.entities,
            reply_markup=self.reply_markup,
        )


class _VideoBotClientPool:
    """Manages outbound-only telegram.Bot clients for all video bots in .env (NO polling!)."""

    def __init__(self):
        self._clients: dict[str, dict[str, Any]] = {}  # token -> {slot, token, username, key, bot}
        self._lock = asyncio.Lock()

    def _read_env_configs(self) -> list[dict[str, Any]]:
        merged: dict[str, str] = {}
        if os.path.exists(_ENV_FILE):
            for k, v in dotenv_values(_ENV_FILE).items():
                if v is not None:
                    merged[str(k)] = str(v)
        for k, v in os.environ.items():
            if k not in merged:
                merged[k] = v

        bc_tok = _norm_token(merged.get("BROADCAST_BOT_TOKEN", "") or merged.get("BROADCAST_TOKEN", "") or BROADCAST_BOT_TOKEN)
        cfgs = _build_configs_from_map(merged)
        out: list[dict[str, Any]] = []
        for c in cfgs:
            tok = _norm_token(c.get("token", ""))
            uname = str(c.get("hint_username", "") or "").strip().lstrip("@")
            if not tok or (bc_tok and tok == bc_tok):
                continue
            if uname.lower() == "videos69_broadcast_bot":
                continue
            out.append(c)
        return out

    async def get_active_video_bots(self) -> list[dict[str, Any]]:
        """Return active outbound Bot entries for every valid video bot configured in .env."""
        configs = self._read_env_configs()
        active: list[dict[str, Any]] = []

        async with self._lock:
            for cfg in configs:
                tok = _norm_token(cfg["token"])
                slot_num = int(cfg["slot"])
                hint_uname = str(cfg.get("hint_username") or "").strip().lstrip("@")

                cached = self._clients.get(tok)
                if cached is not None:
                    cached["slot"] = slot_num
                    active.append(cached)
                    continue

                bot_obj = Bot(token=tok, request=_build_http_request())
                try:
                    await bot_obj.initialize()
                    me = await bot_obj.get_me()
                    real_uname = str(getattr(me, "username", "") or hint_uname).strip().lstrip("@")
                    if real_uname.lower() == "videos69_broadcast_bot":
                        await bot_obj.shutdown()
                        continue
                    entry = {
                        "slot": slot_num,
                        "token": tok,
                        "username": real_uname,
                        "key": f"@{real_uname.lower()}" if real_uname else "",
                        "bot": bot_obj,
                    }
                    self._clients[tok] = entry
                    active.append(entry)
                    logger.info("🤖 [BotPool] Ready video bot #%d: @%s (%s)", slot_num, real_uname, mask_token(tok))
                except Exception as exc:
                    logger.warning("⚠️ [BotPool] Skipping bot #%d (%s): %s", slot_num, mask_token(tok), exc)
                    try:
                        await bot_obj.shutdown()
                    except Exception:
                        pass
        return active

    async def get_bot_by_token(self, token: str):
        tok = _norm_token(token)
        if not tok:
            return None
        cached = self._clients.get(tok)
        if cached is not None:
            return cached["bot"]
        await self.get_active_video_bots()
        cached = self._clients.get(tok)
        if cached is not None:
            return cached["bot"]
        # Fallback: initialize client directly for a previously active token still needed for 24h delete
        async with self._lock:
            if tok in self._clients:
                return self._clients[tok]["bot"]
            bot_obj = Bot(token=tok, request=_build_http_request())
            try:
                await bot_obj.initialize()
                me = await bot_obj.get_me()
                uname = str(getattr(me, "username", "") or "").strip().lstrip("@")
                self._clients[tok] = {
                    "slot": 0,
                    "token": tok,
                    "username": uname,
                    "key": f"@{uname.lower()}" if uname else "",
                    "bot": bot_obj,
                }
                return bot_obj
            except Exception as exc:
                logger.warning("⚠️ [BotPool] Cannot init token %s for deletion: %s", mask_token(tok), exc)
                try:
                    await bot_obj.shutdown()
                except Exception:
                    pass
                return None

    async def shutdown_all(self) -> None:
        async with self._lock:
            for entry in list(self._clients.values()):
                try:
                    await entry["bot"].shutdown()
                except Exception:
                    pass
            self._clients.clear()


_bot_pool = _VideoBotClientPool()


# ══════════════════════════════════════════════════════════════════════════════
#  SCHEDULED BROADCAST EXECUTION & 24-HOUR AUTO-DELETE ENGINE (LIVE UPDATES!)
# ══════════════════════════════════════════════════════════════════════════════

def _build_post_broadcast_hint() -> tuple[str, InlineKeyboardMarkup]:
    """Build a compact, non-intrusive '/start' hint sent in Phase 2 after broadcast finishes."""
    text = "🎬 Want to watch videos? Press /start or tap below 👇"
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("🎬 Watch Videos", callback_data="next_video")]
    ])
    return text, kb


async def _execute_scheduled_job(job: dict[str, Any], admin_bot) -> dict[str, Any]:
    """Send a scheduled broadcast across ALL active video bots with live status updates."""
    job_id = job["job_id"]
    label = job.get("label") or job_id
    target_bots = await _bot_pool.get_active_video_bots()
    if not target_bots:
        err = "No active video bots found in .env to broadcast to."
        logger.error("❌ [ScheduledBC %s] %s", job_id, err)
        await mark_job_failed(job_id, err)
        if admin_bot is not None:
            try:
                await admin_bot.send_message(
                    chat_id=ADMIN_USER_ID,
                    text=f"❌ <b>Broadcast <code>{html.escape(job_id)}</code> Failed</b>\n\n{html.escape(err)}",
                    parse_mode="HTML",
                )
            except Exception:
                pass
        return {"ok": False, "error": err}

    routes, route_stats = await premium_sync.get_user_bot_routes_with_stats(active_only=True)
    skipped_blocked_pairs = int(route_stats.get("skipped_blocked_pairs") or 0)
    skipped_dead_users = int(route_stats.get("skipped_dead_users") or 0)
    bots_by_key = {b["key"]: b for b in target_bots if b["key"]}
    bot_by_token = {b["token"]: b for b in target_bots}

    buckets: dict[str, list[tuple[int, bool]]] = {b["token"]: [] for b in target_bots}
    legacy_uids: set[int] = set()
    total_unique_target_users = 0

    for uid, known_keys in routes.items():
        clean_keys = [k for k in known_keys if k != "@videos69_broadcast_bot"]
        if known_keys and not clean_keys:
            continue  # user only started broadcast bot
        total_unique_target_users += 1
        matched: list[dict[str, Any]] = []
        for k in clean_keys:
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

    total_queued = sum(len(v) for v in buckets.values())
    if total_queued == 0:
        err = "No users found in premium_shared.db to broadcast to."
        logger.warning("⚠️ [ScheduledBC %s] %s", job_id, err)
        await mark_job_failed(job_id, err)
        if admin_bot is not None:
            try:
                await admin_bot.send_message(
                    chat_id=ADMIN_USER_ID,
                    text=f"⚠️ <b>Broadcast <code>{html.escape(job_id)}</code> Skipped</b>\n\n{html.escape(err)}",
                    parse_mode="HTML",
                )
            except Exception:
                pass
        return {"ok": False, "error": err}

    payload = _CrossBotPayload.from_dict(job.get("payload") or {}, admin_bot, BROADCAST_BOT_TOKEN)
    msg_kind = payload.media_kind or ("text" if payload.text is not None else "other")

    def _bot_lbl(entry: dict[str, Any]) -> str:
        return f"@{entry['username']}" if entry["username"] else f"Slot #{entry['slot']}"

    queue_counts = {_bot_lbl(bot_by_token[tok]): len(items) for tok, items in buckets.items() if items}
    sent_by_bot: dict[str, int] = {lbl: 0 for lbl in queue_counts}
    failed_by_bot: dict[str, int] = {lbl: 0 for lbl in queue_counts}
    done_by_bot: dict[str, int] = {lbl: 0 for lbl in queue_counts}

    deliveries: list[tuple[str, int, int]] = []
    reached_uids: set[int] = set()
    deactivated: list[int] = []
    blocked_updates: list[tuple[int, str, str]] = []
    phase2_hinted_pairs: list[tuple[int, str]] = []
    sent = 0
    welcome_sent = 0
    welcome_failed = 0
    welcome_done = 0
    welcome_total = 0
    current_phase = 1  # 1 = Promo Broadcast, 2 = Compact /start Hint Follow-Up
    failed = 0
    processed = 0
    cross_bot_warning: Optional[str] = None
    t_start = _time.monotonic()

    queue_log = ", ".join(f"{k}={v}" for k, v in queue_counts.items())
    logger.info(
        "📣 [ScheduledBC %s] START label='%s' kind=%s bots=%d active_users=%d legacy=%d skipped_blocked=%d queued=%d rate=%d/s/bot [%s]",
        job_id, label, msg_kind, len(target_bots), total_unique_target_users,
        len(legacy_uids), skipped_blocked_pairs, total_queued, BROADCAST_RATE_PER_SEC, queue_log,
    )

    def _render_live_text() -> str:
        elapsed_s = int(_time.monotonic() - t_start)
        skip_line = (
            f"⏭️ <b>Pre-Skipped Blocked/Dead:</b> <code>{skipped_blocked_pairs:,}</code>\n"
            if skipped_blocked_pairs else ""
        )
        if current_phase == 2:
            bar = _progress_bar(welcome_done, welcome_total)
            return (
                "🎬 <b>PHASE 2/2 — SENDING /start HINT (LIVE)</b>\n"
                "━━━━━━━━━━━━━━━━━━━━\n"
                f"🆔 <b>Job ID:</b> <code>{html.escape(job_id)}</code>\n"
                f"✅ <b>Phase 1 Promo Delivered:</b> <code>{sent:,}</code> (unique: <code>{len(reached_uids):,}</code>)\n"
                f"⚡ <b>Speed:</b> {BROADCAST_RATE_PER_SEC} users/sec per bot\n\n"
                f"📊 <b>Phase 2 Progress:</b> <code>{bar}</code>\n"
                f"💬 <b>Hints Sent:</b> <code>{welcome_sent:,}</code> / <code>{welcome_total:,}</code>"
                + (f" (fail: <code>{welcome_failed:,}</code>)" if welcome_failed else "")
                + f"\n⏱️ <b>Elapsed:</b> <code>{elapsed_s}s</code>"
            )

        bar = _progress_bar(processed, total_queued)
        bot_lines = "\n".join(
            f"  • {html.escape(lbl)}: <code>{sent_by_bot[lbl]:,}/{queue_counts[lbl]:,}</code> sent"
            + (f" (fail: <code>{failed_by_bot[lbl]}</code>)" if failed_by_bot[lbl] else "")
            for lbl in queue_counts
        )
        phase_title = (
            "📡 <b>PHASE 1/2 — BROADCAST IN PROGRESS (LIVE)</b>"
            if SEND_WELCOME_AFTER_BROADCAST
            else "📡 <b>BROADCAST IN PROGRESS — LIVE STATUS</b>"
        )
        return (
            f"{phase_title}\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            f"🆔 <b>Job ID:</b> <code>{html.escape(job_id)}</code>\n"
            f"⏰ <b>Slot:</b> {html.escape(format_ist(job.get('start_dt')))}\n"
            f"⚡ <b>Speed:</b> {BROADCAST_RATE_PER_SEC} users/sec per bot\n\n"
            f"📊 <b>Progress:</b> <code>{bar}</code>\n"
            f"📬 <b>Sent:</b> <code>{sent:,}</code> / <code>{total_queued:,}</code> "
            f"(unique users: <code>{len(reached_uids):,}</code>)\n"
            f"{skip_line}"
            f"❌ <b>Failed:</b> <code>{failed:,}</code>\n"
            f"⏱️ <b>Elapsed:</b> <code>{elapsed_s}s</code>\n\n"
            f"🤖 <b>Per-Bot Live Breakdown:</b>\n{bot_lines}"
        )

    status_msg = None
    if admin_bot is not None:
        try:
            status_msg = await admin_bot.send_message(
                chat_id=ADMIN_USER_ID,
                text=_render_live_text(),
                parse_mode="HTML",
                disable_web_page_preview=True,
            )
        except Exception as exc:
            logger.warning("⚠️ [ScheduledBC %s] Could not send live status msg: %s", job_id, exc)

    stop_live_event = asyncio.Event()

    async def _live_updater() -> None:
        last_rendered = ""
        while not stop_live_event.is_set():
            try:
                await asyncio.wait_for(stop_live_event.wait(), timeout=LIVE_STATUS_INTERVAL_SEC)
                break
            except asyncio.TimeoutError:
                pass
            if status_msg is None or admin_bot is None:
                continue
            txt = _render_live_text()
            if txt == last_rendered:
                continue
            try:
                await admin_bot.edit_message_text(
                    chat_id=ADMIN_USER_ID,
                    message_id=status_msg.message_id,
                    text=txt,
                    parse_mode="HTML",
                    disable_web_page_preview=True,
                )
                last_rendered = txt
            except Exception:
                pass

    updater_task = asyncio.create_task(_live_updater(), name=f"live_status_{job_id}")

    async def _run_bucket(bot_tok: str, items: list[tuple[int, bool]]) -> None:
        nonlocal sent, failed, processed, cross_bot_warning
        entry = bot_by_token[bot_tok]
        lbl = _bot_lbl(entry)
        b_t0 = _time.monotonic()
        for uid, is_legacy in items:
            try:
                sent_msg = await _call_with_rate_limit(
                    bot_tok,
                    lambda entry=entry, uid=uid: payload.send_via(entry, uid),
                    log_label=f"ScheduledBC {job_id} {lbl}",
                )
                deliveries.append((bot_tok, uid, sent_msg.message_id))
                sent += 1
                sent_by_bot[lbl] += 1
                reached_uids.add(uid)

                if sent_by_bot[lbl] % 25 == 0:
                    logger.info(
                        "📣 [ScheduledBC %s] PROGRESS %s sent=%d/%d failed=%d",
                        job_id, lbl, sent_by_bot[lbl], len(items), failed_by_bot[lbl],
                    )
                if is_legacy and entry["username"]:
                    await premium_sync.record_user_bot_reachable(uid, entry["username"])
            except _CrossBotUnsupportedError as exc:
                cross_bot_warning = str(exc)
                if not is_legacy:
                    failed += 1
                    failed_by_bot[lbl] += 1
                logger.warning("⚠️ [ScheduledBC %s] %s UNSUPPORTED media: %s", job_id, lbl, exc)
                processed += (len(items) - done_by_bot[lbl])
                done_by_bot[lbl] = len(items)
                break
            except Exception as exc:
                kind = _classify_delivery_error(exc)
                if kind == "deactivated":
                    deactivated.append(uid)
                    if not is_legacy:
                        failed += 1
                        failed_by_bot[lbl] += 1
                elif is_legacy and kind == "unreachable":
                    pass
                else:
                    failed += 1
                    failed_by_bot[lbl] += 1
                    if kind == "unreachable" and entry["username"]:
                        blocked_updates.append((uid, entry["username"], "blocked"))
            finally:
                if done_by_bot[lbl] < len(items):
                    done_by_bot[lbl] += 1
                    processed += 1

        logger.info(
            "🤖 [ScheduledBC %s] BOT DONE %s sent=%d failed=%d queued=%d elapsed=%.2fs",
            job_id, lbl, sent_by_bot[lbl], failed_by_bot[lbl], len(items), _time.monotonic() - b_t0,
        )

    async def _run_followup_bucket(bot_tok: str, uids: list[int], hint_text: str, hint_kb: InlineKeyboardMarkup) -> None:
        nonlocal welcome_sent, welcome_failed, welcome_done
        entry = bot_by_token[bot_tok]
        lbl = _bot_lbl(entry)
        bot_obj = entry["bot"]
        b_sent = 0
        b_fail = 0
        b_t0 = _time.monotonic()
        for uid in uids:
            try:
                await _call_with_rate_limit(
                    bot_tok,
                    lambda b=bot_obj, uid=uid: b.send_message(
                        chat_id=uid,
                        text=hint_text,
                        parse_mode="HTML",
                        reply_markup=hint_kb,
                    ),
                    log_label=f"StartHint {job_id} {lbl}",
                )
                welcome_sent += 1
                b_sent += 1
                if entry["username"]:
                    phase2_hinted_pairs.append((uid, entry["username"]))
            except Exception as w_exc:
                welcome_failed += 1
                b_fail += 1
                logger.warning("⚠️ [ScheduledBC %s] Phase2 %s uid=%d failed: %s", job_id, lbl, uid, w_exc)
            finally:
                welcome_done += 1
        logger.info(
            "🎬 [ScheduledBC %s] PHASE2 BOT DONE %s sent=%d failed=%d elapsed=%.2fs",
            job_id, lbl, b_sent, b_fail, _time.monotonic() - b_t0,
        )

    try:
        # ── PHASE 1: Send broadcast promo across all active bots at 10/sec/bot ──
        await asyncio.gather(*[_run_bucket(btok, items) for btok, items in buckets.items() if items])

        for uid in legacy_uids:
            if uid not in reached_uids:
                failed += 1

        newly_blocked_cnt = 0
        if blocked_updates:
            newly_blocked_cnt = await premium_sync.mark_user_bot_status_batch(blocked_updates)
        if legacy_uids:
            await premium_sync.mark_legacy_users_probed_batch(list(legacy_uids))

        unique_deactivated = list(dict.fromkeys(deactivated))
        if unique_deactivated:
            await premium_sync.delete_shared_users_batch(unique_deactivated)

        # Persist promo deliveries immediately so 24h auto-delete is guaranteed even before Phase 2
        delete_at = await mark_job_live(
            job_id=job_id,
            deliveries=deliveries,
            sent_count=sent,
            unique_users=len(reached_uids),
            failed_count=failed,
            ttl_hours=BROADCAST_TTL_HOURS,
            status_chat_id=ADMIN_USER_ID if status_msg else None,
            status_message_id=status_msg.message_id if status_msg else None,
        )

        # ── PHASE 2: After promo finishes, send compact '/start' hint at 10/sec/bot ──
        if SEND_WELCOME_AFTER_BROADCAST and deliveries:
            followup_by_bot: dict[str, list[int]] = {}
            for tok, uid, _ in deliveries:
                followup_by_bot.setdefault(tok, []).append(uid)
            welcome_total = len(deliveries)
            current_phase = 2
            hint_text, hint_kb = _build_post_broadcast_hint()
            logger.info(
                "🎬 [ScheduledBC %s] PHASE2 START sending compact /start hint to %d delivered chats across %d bots at %d/s/bot",
                job_id, welcome_total, len(followup_by_bot), BROADCAST_RATE_PER_SEC,
            )
            await asyncio.gather(
                *[
                    _run_followup_bucket(btok, uids, hint_text, hint_kb)
                    for btok, uids in followup_by_bot.items()
                    if uids
                ]
            )
            if phase2_hinted_pairs:
                await premium_sync.record_start_hint_sent_batch(phase2_hinted_pairs)
    finally:
        stop_live_event.set()
        try:
            await updater_task
        except Exception:
            pass

    elapsed = _time.monotonic() - t_start

    per_bot_log = ", ".join(f"{lbl}=sent:{sent_by_bot[lbl]}/fail:{failed_by_bot[lbl]}" for lbl in queue_counts)
    logger.info(
        "✅ [ScheduledBC %s] DONE messages_sent=%d start_hint_sent=%d unique_users=%d failed=%d pre_skipped=%d newly_blocked=%d removed=%d elapsed=%.2fs auto_delete='%s' [%s]",
        job_id, sent, welcome_sent, len(reached_uids), failed, skipped_blocked_pairs, newly_blocked_cnt, len(unique_deactivated), elapsed, format_ist(delete_at), per_bot_log,
    )

    bot_summary = "\n".join(
        f"  • {html.escape(lbl)}: <code>{sent_by_bot[lbl]:,}</code> sent / <code>{failed_by_bot[lbl]:,}</code> failed"
        for lbl in queue_counts
    )
    warn_line = f"\n⚠️ {html.escape(cross_bot_warning)}\n" if cross_bot_warning else ""
    welcome_line = (
        f"🎬 <b>Phase 2 '/start' Hint Sent:</b> <code>{welcome_sent:,}</code> (kept permanently)\n"
        if SEND_WELCOME_AFTER_BROADCAST else ""
    )
    status_clean_line = (
        f"⏭️ <b>Pre-Skipped Blocked/Dead:</b> <code>{skipped_blocked_pairs:,}</code>"
        + (f" | 🚫 <b>Newly Marked Blocked:</b> <code>{newly_blocked_cnt:,}</code>" if newly_blocked_cnt else "")
        + "\n"
        if (skipped_blocked_pairs or newly_blocked_cnt) else ""
    )
    final_text = (
        "✅ <b>BROADCAST COMPLETE!</b>\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        f"🆔 <b>Job ID:</b> <code>{html.escape(job_id)}</code>\n"
        f"📬 <b>Messages Sent:</b> <code>{sent:,}</code> (unique users: <code>{len(reached_uids):,}</code>)\n"
        f"{welcome_line}"
        f"{status_clean_line}"
        f"❌ <b>Failed:</b> <code>{failed:,}</code> | 🔕 <b>Deactivated Removed:</b> <code>{len(unique_deactivated):,}</code>\n"
        f"⚡ <b>Rate Limit:</b> <code>{BROADCAST_RATE_PER_SEC} users/sec per bot</code>\n"
        f"⏱️ <b>Time Taken:</b> <code>{elapsed:.1f}s</code>\n"
        f"🗑️ <b>Auto-Delete ({BROADCAST_TTL_HOURS}h):</b> <b>{html.escape(format_ist(delete_at))}</b>\n\n"
        f"🤖 <b>Per-Bot Results:</b>\n{bot_summary}"
        f"{warn_line}"
    )
    del_kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("🗑️ Delete Now (Early)", callback_data=f"bc_del_job_{job_id}")],
        [InlineKeyboardButton("📋 View All Jobs", callback_data="bc_list_jobs")],
    ]) if deliveries else None

    if admin_bot is not None:
        try:
            if status_msg is not None:
                await admin_bot.edit_message_text(
                    chat_id=ADMIN_USER_ID,
                    message_id=status_msg.message_id,
                    text=final_text,
                    parse_mode="HTML",
                    reply_markup=del_kb,
                    disable_web_page_preview=True,
                )
            else:
                await admin_bot.send_message(
                    chat_id=ADMIN_USER_ID,
                    text=final_text,
                    parse_mode="HTML",
                    reply_markup=del_kb,
                    disable_web_page_preview=True,
                )
        except Exception as exc:
            logger.warning("⚠️ [ScheduledBC %s] Could not send final status: %s", job_id, exc)

    return {"ok": True, "job_id": job_id, "sent": sent, "unique": len(reached_uids), "failed": failed}


async def _execute_job_deletion(
    rec: dict[str, Any],
    admin_bot,
    reason_tag: str = "AutoDelete24h",
    status_message_id: Optional[int] = None,
) -> tuple[int, int, float]:
    """Delete all delivered messages for a broadcast across all video bots with live progress."""
    job_id = rec["job_id"]
    label = rec.get("label") or job_id
    deliveries: list[tuple[str, int, int]] = list(rec.get("deliveries") or [])
    total = len(deliveries)

    by_bot: dict[str, list[tuple[int, int]]] = {}
    for tok, uid, mid in deliveries:
        by_bot.setdefault(tok, []).append((uid, mid))

    t_start = _time.monotonic()
    logger.info(
        "🗑️ [%s %s] START label='%s' messages=%d bots=%d rate=%d/s/bot",
        reason_tag, job_id, label, total, len(by_bot), BROADCAST_RATE_PER_SEC,
    )

    deleted = 0
    failed = 0
    done = 0

    def _render_del_progress() -> str:
        bar = _progress_bar(done, total)
        heading = "🧹 <b>24-HOUR AUTO-DELETE IN PROGRESS</b>" if reason_tag == "AutoDelete24h" else "🗑️ <b>DELETING BROADCAST...</b>"
        return (
            f"{heading}\n"
            f"🆔 <b>Job ID:</b> <code>{html.escape(job_id)}</code>\n"
            f"📊 <b>Progress:</b> <code>{bar}</code>\n"
            f"🗑️ <b>Deleted:</b> <code>{deleted:,}</code> / <code>{total:,}</code> | ❌ <b>Failed:</b> <code>{failed:,}</code>"
        )

    del_msg_id = status_message_id
    if admin_bot is not None and del_msg_id is None and total > 0:
        try:
            m = await admin_bot.send_message(
                chat_id=ADMIN_USER_ID,
                text=_render_del_progress(),
                parse_mode="HTML",
            )
            del_msg_id = m.message_id
        except Exception:
            pass

    stop_evt = asyncio.Event()

    async def _del_updater() -> None:
        last_txt = ""
        while not stop_evt.is_set():
            try:
                await asyncio.wait_for(stop_evt.wait(), timeout=LIVE_STATUS_INTERVAL_SEC)
                break
            except asyncio.TimeoutError:
                pass
            if admin_bot is None or del_msg_id is None:
                continue
            txt = _render_del_progress()
            if txt == last_txt:
                continue
            try:
                await admin_bot.edit_message_text(
                    chat_id=ADMIN_USER_ID, message_id=del_msg_id, text=txt, parse_mode="HTML"
                )
                last_txt = txt
            except Exception:
                pass

    upd_task = asyncio.create_task(_del_updater())

    async def _del_bucket(tok: str, items: list[tuple[int, int]]) -> None:
        nonlocal deleted, failed, done
        bot_obj = await _bot_pool.get_bot_by_token(tok)
        bot_lbl = getattr(bot_obj, "username", None) or mask_token(tok)
        if bot_obj is None:
            failed += len(items)
            done += len(items)
            logger.warning("⚠️ [%s %s] Bot %s unavailable — skipped %d message(s)", reason_tag, job_id, bot_lbl, len(items))
            return
        b_del = 0
        b_fail = 0
        for uid, mid in items:
            try:
                await _call_with_rate_limit(
                    tok,
                    lambda bot_obj=bot_obj, uid=uid, mid=mid: bot_obj.delete_message(chat_id=uid, message_id=mid),
                    log_label=f"{reason_tag} {job_id} @{bot_lbl}",
                )
                deleted += 1
                b_del += 1
            except Exception:
                failed += 1
                b_fail += 1
            finally:
                done += 1
        logger.info("🗑️ [%s %s] BOT DONE %s deleted=%d failed=%d", reason_tag, job_id, bot_lbl, b_del, b_fail)

    try:
        if by_bot:
            await asyncio.gather(*[_del_bucket(tok, items) for tok, items in by_bot.items()])
    finally:
        stop_evt.set()
        try:
            await upd_task
        except Exception:
            pass

    await mark_job_deleted(job_id)
    elapsed = _time.monotonic() - t_start
    logger.info(
        "✅ [%s %s] DONE label='%s' deleted=%d failed=%d elapsed=%.2fs",
        reason_tag, job_id, label, deleted, failed, elapsed,
    )

    if admin_bot is not None:
        done_title = (
            "🧹 <b>24-Hour Auto-Delete Completed!</b>"
            if reason_tag == "AutoDelete24h"
            else "✅ <b>Broadcast Deleted Early!</b>"
        )
        done_text = (
            f"{done_title}\n\n"
            f"🆔 <b>Job ID:</b> <code>{html.escape(job_id)}</code> (<code>{html.escape(label)}</code>)\n"
            f"🗑️ <b>Deleted from:</b> <code>{deleted:,}</code> chats across <code>{len(by_bot)}</code> bot(s)\n"
            f"⚠️ <b>Could not delete:</b> <code>{failed:,}</code> (already gone/expired)\n"
            f"⏱️ <b>Elapsed:</b> <code>{elapsed:.1f}s</code>"
        )
        try:
            if del_msg_id is not None:
                await admin_bot.edit_message_text(
                    chat_id=ADMIN_USER_ID, message_id=del_msg_id, text=done_text, parse_mode="HTML"
                )
            else:
                await admin_bot.send_message(chat_id=ADMIN_USER_ID, text=done_text, parse_mode="HTML")
        except Exception:
            pass

    return deleted, failed, elapsed


async def process_scheduler_tick(admin_bot=None, now_utc: Optional[datetime] = None) -> dict[str, int]:
    """Single scheduler tick: run due scheduled broadcasts and 24-hour auto-deletions."""
    ref_now = now_utc or _now_utc()
    bot_ref = admin_bot or (getattr(_broadcast_app, "bot", None) if _broadcast_app else None)
    sent_jobs = 0
    deleted_jobs = 0

    due_jobs = await claim_due_scheduled_jobs(now_utc=ref_now)
    for job in due_jobs:
        try:
            res = await _execute_scheduled_job(job, bot_ref)
            if res.get("ok"):
                sent_jobs += 1
        except Exception as exc:
            logger.error("❌ [ScheduledBC %s] Unhandled error: %s", job.get("job_id"), exc)
            await mark_job_failed(job["job_id"], str(exc))

    due_dels = await claim_due_auto_deletions(now_utc=ref_now)
    for rec in due_dels:
        try:
            await _execute_job_deletion(rec, bot_ref, reason_tag="AutoDelete24h")
            deleted_jobs += 1
        except Exception as exc:
            logger.error("❌ [AutoDelete24h %s] Unhandled error: %s", rec.get("job_id"), exc)

    return {"sent_jobs": sent_jobs, "deleted_jobs": deleted_jobs}


async def _scheduler_loop() -> None:
    logger.info(
        "⏰ Scheduler loop online (poll=%ds, rate=%d/s/bot, auto-delete=%dh)",
        SCHEDULER_POLL_SEC, BROADCAST_RATE_PER_SEC, BROADCAST_TTL_HOURS,
    )
    while True:
        try:
            await process_scheduler_tick()
        except asyncio.CancelledError:
            logger.info("🛑 Scheduler loop stopped.")
            break
        except Exception as exc:
            logger.warning("⚠️ Scheduler loop error: %s", exc)
        await asyncio.sleep(SCHEDULER_POLL_SEC)


# ══════════════════════════════════════════════════════════════════════════════
#  ADMIN-ONLY UI & SLOT SCHEDULING HANDLERS
# ══════════════════════════════════════════════════════════════════════════════

async def _deny_non_admin(update: Update) -> None:
    if update.callback_query:
        try:
            await update.callback_query.answer("⛔ Admin only.", show_alert=True)
        except Exception:
            pass
    elif update.effective_message:
        try:
            await update.effective_message.reply_text(
                "⛔ Access denied. This broadcast bot is restricted to the Admin only."
            )
        except Exception:
            pass


async def _reply_or_edit(update: Update, text: str, reply_markup=None):
    if update.callback_query and update.callback_query.message:
        try:
            return await update.callback_query.message.edit_text(
                text, parse_mode="HTML", reply_markup=reply_markup, disable_web_page_preview=True
            )
        except Exception:
            pass
    if update.effective_message:
        return await update.effective_message.reply_text(
            text, parse_mode="HTML", reply_markup=reply_markup, disable_web_page_preview=True
        )
    return None


async def _run_user_status_check(admin_bot) -> dict[str, int]:
    """Silently check active user reachability across all video bots via send_chat_action('typing').

    Sends ZERO messages and ZERO notifications to users. Marks blocked/unreachable pairs as
    'blocked' and removes deactivated accounts so future broadcasts deliver cleanly with minimal failures.
    """
    global _check_users_running
    if _check_users_running:
        return {"already_running": 1}
    _check_users_running = True
    try:
        target_bots = await _bot_pool.get_active_video_bots()
        if not target_bots:
            if admin_bot is not None:
                await admin_bot.send_message(
                    chat_id=ADMIN_USER_ID,
                    text="⚠️ No active video bots found in <code>.env</code> to check.",
                    parse_mode="HTML",
                )
            return {"active": 0, "blocked": 0, "deactivated": 0}

        routes, route_stats = await premium_sync.get_user_bot_routes_with_stats(active_only=True)
        pre_skipped = int(route_stats.get("skipped_blocked_pairs") or 0)
        bots_by_key = {b["key"]: b for b in target_bots if b["key"]}
        bot_by_token = {b["token"]: b for b in target_bots}

        buckets: dict[str, list[tuple[int, bool]]] = {b["token"]: [] for b in target_bots}
        legacy_uids: set[int] = set()
        for uid, known_keys in routes.items():
            clean_keys = [k for k in known_keys if k != "@videos69_broadcast_bot"]
            if known_keys and not clean_keys:
                continue
            matched: list[dict[str, Any]] = []
            for k in clean_keys:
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

        total_checks = sum(len(v) for v in buckets.values())
        if total_checks == 0:
            if admin_bot is not None:
                await admin_bot.send_message(
                    chat_id=ADMIN_USER_ID,
                    text=f"✅ No active users queued to check (already pre-skipped: <code>{pre_skipped:,}</code> blocked pairs).",
                    parse_mode="HTML",
                )
            return {"active": 0, "blocked": 0, "deactivated": 0}

        def _bot_lbl(entry: dict[str, Any]) -> str:
            return f"@{entry['username']}" if entry["username"] else f"Slot #{entry['slot']}"

        queue_counts = {_bot_lbl(bot_by_token[tok]): len(items) for tok, items in buckets.items() if items}
        active_by_bot: dict[str, int] = {lbl: 0 for lbl in queue_counts}
        blocked_by_bot: dict[str, int] = {lbl: 0 for lbl in queue_counts}
        checked = 0
        total_active = 0
        total_blocked = 0
        deactivated: list[int] = []
        blocked_updates: list[tuple[int, str, str]] = []
        t_start = _time.monotonic()

        logger.info(
            "🔍 [CheckUsers] START bots=%d checks=%d legacy=%d pre_skipped=%d rate=%d/s/bot",
            len(target_bots), total_checks, len(legacy_uids), pre_skipped, BROADCAST_RATE_PER_SEC,
        )

        def _render_check_live() -> str:
            elapsed_s = int(_time.monotonic() - t_start)
            bar = _progress_bar(checked, total_checks)
            bot_lines = "\n".join(
                f"  • {html.escape(lbl)}: ✅ <code>{active_by_bot[lbl]:,}</code> | 🚫 <code>{blocked_by_bot[lbl]:,}</code> / <code>{queue_counts[lbl]:,}</code>"
                for lbl in queue_counts
            )
            return (
                "🔍 <b>CHECKING USER STATUS (SILENT) — LIVE</b>\n"
                "━━━━━━━━━━━━━━━━━━━━\n"
                f"📊 <b>Progress:</b> <code>{bar}</code> (<code>{checked:,}/{total_checks:,}</code>)\n"
                f"✅ <b>Deliverable Active:</b> <code>{total_active:,}</code>\n"
                f"🚫 <b>Blocked / Unreachable:</b> <code>{total_blocked:,}</code>\n"
                f"🔕 <b>Deactivated:</b> <code>{len(set(deactivated)):,}</code> | ⏱️ <code>{elapsed_s}s</code>\n\n"
                f"🤖 <b>Per-Bot Breakdown:</b>\n{bot_lines}"
            )

        status_msg = None
        if admin_bot is not None:
            try:
                status_msg = await admin_bot.send_message(
                    chat_id=ADMIN_USER_ID,
                    text=_render_check_live(),
                    parse_mode="HTML",
                )
            except Exception:
                pass

        stop_evt = asyncio.Event()

        async def _check_updater() -> None:
            last_txt = ""
            while not stop_evt.is_set():
                try:
                    await asyncio.wait_for(stop_evt.wait(), timeout=LIVE_STATUS_INTERVAL_SEC)
                    break
                except asyncio.TimeoutError:
                    pass
                if admin_bot is None or status_msg is None:
                    continue
                txt = _render_check_live()
                if txt == last_txt:
                    continue
                try:
                    await admin_bot.edit_message_text(
                        chat_id=ADMIN_USER_ID, message_id=status_msg.message_id, text=txt, parse_mode="HTML"
                    )
                    last_txt = txt
                except Exception:
                    pass

        upd_task = asyncio.create_task(_check_updater())

        async def _probe_bucket(bot_tok: str, items: list[tuple[int, bool]]) -> None:
            nonlocal checked, total_active, total_blocked
            entry = bot_by_token[bot_tok]
            lbl = _bot_lbl(entry)
            bot_obj = entry["bot"]
            for uid, is_legacy in items:
                try:
                    await _call_with_rate_limit(
                        bot_tok,
                        lambda b=bot_obj, uid=uid: b.send_chat_action(chat_id=uid, action="typing"),
                        log_label=f"CheckUsers {lbl}",
                    )
                    total_active += 1
                    active_by_bot[lbl] += 1
                    if is_legacy and entry["username"]:
                        await premium_sync.record_user_bot_reachable(uid, entry["username"])
                except Exception as exc:
                    kind = _classify_delivery_error(exc)
                    if kind == "deactivated":
                        deactivated.append(uid)
                        if not is_legacy:
                            total_blocked += 1
                            blocked_by_bot[lbl] += 1
                    elif kind == "unreachable":
                        if not is_legacy:
                            total_blocked += 1
                            blocked_by_bot[lbl] += 1
                            if entry["username"]:
                                blocked_updates.append((uid, entry["username"], "blocked"))
                finally:
                    checked += 1

        try:
            await asyncio.gather(*[_probe_bucket(btok, items) for btok, items in buckets.items() if items])
        finally:
            stop_evt.set()
            try:
                await upd_task
            except Exception:
                pass

        marked_blocked = await premium_sync.mark_user_bot_status_batch(blocked_updates) if blocked_updates else 0
        if legacy_uids:
            await premium_sync.mark_legacy_users_probed_batch(list(legacy_uids))
        unique_deactivated = list(dict.fromkeys(deactivated))
        if unique_deactivated:
            await premium_sync.delete_shared_users_batch(unique_deactivated)

        elapsed = _time.monotonic() - t_start
        logger.info(
            "✅ [CheckUsers] DONE active=%d marked_blocked=%d deactivated_removed=%d elapsed=%.2fs",
            total_active, marked_blocked, len(unique_deactivated), elapsed,
        )

        bot_summary = "\n".join(
            f"  • {html.escape(lbl)}: ✅ <code>{active_by_bot[lbl]:,}</code> active | 🚫 <code>{blocked_by_bot[lbl]:,}</code> blocked"
            for lbl in queue_counts
        )
        done_text = (
            "✅ <b>USER STATUS CHECK COMPLETE!</b>\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            f"✅ <b>Verified Deliverable:</b> <code>{total_active:,}</code>\n"
            f"🚫 <b>Marked Blocked (will skip next broadcast):</b> <code>{marked_blocked:,}</code>\n"
            f"🔕 <b>Deactivated Removed:</b> <code>{len(unique_deactivated):,}</code>\n"
            f"⏭️ <b>Previously Blocked (already skipped):</b> <code>{pre_skipped:,}</code>\n"
            f"⏱️ <b>Time Taken:</b> <code>{elapsed:.1f}s</code>\n\n"
            f"🤖 <b>Per-Bot Active Users Ready for Broadcast:</b>\n{bot_summary}"
        )
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("📅 Schedule Clean Broadcast", callback_data="bc_schedule_start")],
            [InlineKeyboardButton("⬅️ Main Menu", callback_data="bc_menu")],
        ])
        if admin_bot is not None:
            try:
                if status_msg is not None:
                    await admin_bot.edit_message_text(
                        chat_id=ADMIN_USER_ID, message_id=status_msg.message_id,
                        text=done_text, parse_mode="HTML", reply_markup=kb,
                    )
                else:
                    await admin_bot.send_message(
                        chat_id=ADMIN_USER_ID, text=done_text, parse_mode="HTML", reply_markup=kb
                    )
            except Exception:
                pass
        return {"active": total_active, "blocked": marked_blocked, "deactivated": len(unique_deactivated)}
    finally:
        _check_users_running = False


async def _run_manual_start_hint(admin_bot) -> dict[str, int]:
    """Admin on-demand: send compact '/start' Watch Videos hint to all active users across all video bots."""
    global _manual_hint_running
    if _manual_hint_running:
        return {"already_running": 1}
    _manual_hint_running = True
    try:
        target_bots = await _bot_pool.get_active_video_bots()
        if not target_bots:
            if admin_bot is not None:
                await admin_bot.send_message(
                    chat_id=ADMIN_USER_ID,
                    text="⚠️ No active video bots found in <code>.env</code>.",
                    parse_mode="HTML",
                )
            return {"sent": 0, "failed": 0}

        routes, route_stats = await premium_sync.get_user_bot_routes_with_stats(active_only=True)
        pre_skipped = int(route_stats.get("skipped_blocked_pairs") or 0)
        bots_by_key = {b["key"]: b for b in target_bots if b["key"]}
        bot_by_token = {b["token"]: b for b in target_bots}

        buckets: dict[str, list[tuple[int, bool]]] = {b["token"]: [] for b in target_bots}
        legacy_uids: set[int] = set()
        for uid, known_keys in routes.items():
            clean_keys = [k for k in known_keys if k != "@videos69_broadcast_bot"]
            if known_keys and not clean_keys:
                continue
            matched: list[dict[str, Any]] = []
            for k in clean_keys:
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

        total_queued = sum(len(v) for v in buckets.values())
        if total_queued == 0:
            if admin_bot is not None:
                await admin_bot.send_message(
                    chat_id=ADMIN_USER_ID,
                    text=f"ℹ️ No active deliverable users queued (pre-skipped blocked: <code>{pre_skipped:,}</code>).",
                    parse_mode="HTML",
                )
            return {"sent": 0, "failed": 0}

        hint_text, hint_kb = _build_post_broadcast_hint()

        def _bot_lbl(entry: dict[str, Any]) -> str:
            return f"@{entry['username']}" if entry["username"] else f"Slot #{entry['slot']}"

        queue_counts = {_bot_lbl(bot_by_token[tok]): len(items) for tok, items in buckets.items() if items}
        sent_by_bot: dict[str, int] = {lbl: 0 for lbl in queue_counts}
        failed_by_bot: dict[str, int] = {lbl: 0 for lbl in queue_counts}
        sent = 0
        failed = 0
        done = 0
        reached_uids: set[int] = set()
        deactivated: list[int] = []
        blocked_updates: list[tuple[int, str, str]] = []
        hinted_pairs: list[tuple[int, str]] = []
        t_start = _time.monotonic()

        logger.info(
            "🎬 [ManualStartHint] START bots=%d queued=%d pre_skipped=%d rate=%d/s/bot",
            len(target_bots), total_queued, pre_skipped, BROADCAST_RATE_PER_SEC,
        )

        def _render_live() -> str:
            elapsed_s = int(_time.monotonic() - t_start)
            bar = _progress_bar(done, total_queued)
            bot_lines = "\n".join(
                f"  • {html.escape(lbl)}: <code>{sent_by_bot[lbl]:,}/{queue_counts[lbl]:,}</code> sent"
                + (f" (fail: <code>{failed_by_bot[lbl]}</code>)" if failed_by_bot[lbl] else "")
                for lbl in queue_counts
            )
            return (
                "🎬 <b>SENDING '/start' HINT — LIVE STATUS</b>\n"
                "━━━━━━━━━━━━━━━━━━━━\n"
                f"📊 <b>Progress:</b> <code>{bar}</code>\n"
                f"📬 <b>Sent:</b> <code>{sent:,}</code> / <code>{total_queued:,}</code> "
                f"(unique: <code>{len(reached_uids):,}</code>)\n"
                f"❌ <b>Failed:</b> <code>{failed:,}</code> | ⏱️ <code>{elapsed_s}s</code>\n\n"
                f"🤖 <b>Per-Bot Live Breakdown:</b>\n{bot_lines}"
            )

        status_msg = None
        if admin_bot is not None:
            try:
                status_msg = await admin_bot.send_message(
                    chat_id=ADMIN_USER_ID, text=_render_live(), parse_mode="HTML"
                )
            except Exception:
                pass

        stop_evt = asyncio.Event()

        async def _updater() -> None:
            last_txt = ""
            while not stop_evt.is_set():
                try:
                    await asyncio.wait_for(stop_evt.wait(), timeout=LIVE_STATUS_INTERVAL_SEC)
                    break
                except asyncio.TimeoutError:
                    pass
                if admin_bot is None or status_msg is None:
                    continue
                txt = _render_live()
                if txt == last_txt:
                    continue
                try:
                    await admin_bot.edit_message_text(
                        chat_id=ADMIN_USER_ID, message_id=status_msg.message_id, text=txt, parse_mode="HTML"
                    )
                    last_txt = txt
                except Exception:
                    pass

        upd_task = asyncio.create_task(_updater())

        async def _run_bucket(bot_tok: str, items: list[tuple[int, bool]]) -> None:
            nonlocal sent, failed, done
            entry = bot_by_token[bot_tok]
            lbl = _bot_lbl(entry)
            bot_obj = entry["bot"]
            for uid, is_legacy in items:
                try:
                    await _call_with_rate_limit(
                        bot_tok,
                        lambda b=bot_obj, uid=uid: b.send_message(
                            chat_id=uid, text=hint_text, parse_mode="HTML", reply_markup=hint_kb
                        ),
                        log_label=f"ManualStartHint {lbl}",
                    )
                    sent += 1
                    sent_by_bot[lbl] += 1
                    reached_uids.add(uid)
                    if entry["username"]:
                        hinted_pairs.append((uid, entry["username"]))
                    if is_legacy and entry["username"]:
                        await premium_sync.record_user_bot_reachable(uid, entry["username"])
                except Exception as exc:
                    kind = _classify_delivery_error(exc)
                    if kind == "deactivated":
                        deactivated.append(uid)
                        if not is_legacy:
                            failed += 1
                            failed_by_bot[lbl] += 1
                    elif is_legacy and kind == "unreachable":
                        pass
                    else:
                        failed += 1
                        failed_by_bot[lbl] += 1
                        if kind == "unreachable" and entry["username"]:
                            blocked_updates.append((uid, entry["username"], "blocked"))
                finally:
                    done += 1

        try:
            await asyncio.gather(*[_run_bucket(btok, items) for btok, items in buckets.items() if items])
        finally:
            stop_evt.set()
            try:
                await upd_task
            except Exception:
                pass

        if hinted_pairs:
            await premium_sync.record_start_hint_sent_batch(hinted_pairs)
        newly_blocked = await premium_sync.mark_user_bot_status_batch(blocked_updates) if blocked_updates else 0
        if legacy_uids:
            await premium_sync.mark_legacy_users_probed_batch(list(legacy_uids))
        unique_deactivated = list(dict.fromkeys(deactivated))
        if unique_deactivated:
            await premium_sync.delete_shared_users_batch(unique_deactivated)

        elapsed = _time.monotonic() - t_start
        logger.info(
            "✅ [ManualStartHint] DONE sent=%d unique=%d failed=%d pre_skipped=%d newly_blocked=%d removed=%d elapsed=%.2fs",
            sent, len(reached_uids), failed, pre_skipped, newly_blocked, len(unique_deactivated), elapsed,
        )

        bot_summary = "\n".join(
            f"  • {html.escape(lbl)}: <code>{sent_by_bot[lbl]:,}</code> sent / <code>{failed_by_bot[lbl]:,}</code> failed"
            for lbl in queue_counts
        )
        done_text = (
            "✅ <b>'/start' HINT BROADCAST COMPLETE!</b>\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            f"📬 <b>Sent:</b> <code>{sent:,}</code> (unique users: <code>{len(reached_uids):,}</code>)\n"
            f"⏭️ <b>Pre-Skipped Blocked:</b> <code>{pre_skipped:,}</code> | 🚫 <b>Newly Blocked:</b> <code>{newly_blocked:,}</code>\n"
            f"❌ <b>Failed:</b> <code>{failed:,}</code> | 🔕 <b>Deactivated Removed:</b> <code>{len(unique_deactivated):,}</code>\n"
            f"⚡ <b>Rate Limit:</b> <code>{BROADCAST_RATE_PER_SEC} users/sec per bot</code> | ⏱️ <code>{elapsed:.1f}s</code>\n\n"
            f"🤖 <b>Per-Bot Results:</b>\n{bot_summary}"
        )
        kb = InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Main Menu", callback_data="bc_menu")]])
        if admin_bot is not None:
            try:
                if status_msg is not None:
                    await admin_bot.edit_message_text(
                        chat_id=ADMIN_USER_ID, message_id=status_msg.message_id,
                        text=done_text, parse_mode="HTML", reply_markup=kb,
                    )
                else:
                    await admin_bot.send_message(
                        chat_id=ADMIN_USER_ID, text=done_text, parse_mode="HTML", reply_markup=kb
                    )
            except Exception:
                pass
        return {"sent": sent, "unique": len(reached_uids), "failed": failed, "newly_blocked": newly_blocked}
    finally:
        _manual_hint_running = False


async def send_start_hint_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Admin-only /sendstart (or /starthint) — send compact '/start' Watch Videos hint anytime."""
    user = update.effective_user
    if not user or not _is_admin(user.id):
        await _deny_non_admin(update)
        return
    if _manual_hint_running:
        if update.callback_query:
            await update.callback_query.answer("⏳ A '/start' hint broadcast is already running!", show_alert=True)
        elif update.effective_message:
            await update.effective_message.reply_text("⏳ A '/start' hint broadcast is already running.")
        return
    if update.callback_query:
        await update.callback_query.answer("🎬 Starting '/start' hint broadcast...")
    asyncio.create_task(_run_manual_start_hint(context.bot))


async def check_users_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Admin-only /checkusers — silently verify deliverable vs blocked users before broadcasting."""
    user = update.effective_user
    if not user or not _is_admin(user.id):
        await _deny_non_admin(update)
        return
    if _check_users_running:
        if update.callback_query:
            await update.callback_query.answer("⏳ A user status check is already running!", show_alert=True)
        elif update.effective_message:
            await update.effective_message.reply_text("⏳ A user status check is already running.")
        return
    if update.callback_query:
        await update.callback_query.answer("🔍 Starting silent user status check...")
    asyncio.create_task(_run_user_status_check(context.bot))


async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Admin-only /start — show broadcast control dashboard."""
    user = update.effective_user
    if not user or not _is_admin(user.id):
        await _deny_non_admin(update)
        return

    if update.callback_query:
        await update.callback_query.answer()

    video_bots = await _bot_pool.get_active_video_bots()
    jobs = await list_active_jobs(limit=20)
    sched_cnt = sum(1 for j in jobs if j["status"] == "scheduled")
    live_cnt = sum(1 for j in jobs if j["status"] == "live")

    bot_names = [b["username"] for b in video_bots if b["username"]]
    status_map = await premium_sync.get_bot_delivery_status_summary(bot_names) if bot_names else {}
    total_active = sum(v["active"] for v in status_map.values())
    total_blocked = sum(v["blocked"] for v in status_map.values())

    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("📅 Schedule Broadcast (Select Slot)", callback_data="bc_schedule_start")],
        [InlineKeyboardButton("🚀 Send Broadcast Now", callback_data="bc_send_now_start")],
        [InlineKeyboardButton("🎬 Send '/start' Hint Now", callback_data="bc_send_start_hint")],
        [InlineKeyboardButton("🔍 Check & Clean User Status (Silent)", callback_data="bc_check_users")],
        [InlineKeyboardButton(f"📋 Scheduled ({sched_cnt}) & Live ({live_cnt})", callback_data="bc_list_jobs")],
        [InlineKeyboardButton(f"🤖 Target Video Bots ({len(video_bots)})", callback_data="bc_list_bots")],
    ])
    text = (
        "📣 <b>ADMIN BROADCAST CONTROL PANEL</b>\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        f"🤖 <b>Active Video Bots:</b> <code>{len(video_bots)}</code>\n"
        f"✅ <b>Deliverable Users:</b> <code>{total_active:,}</code> | 🚫 <b>Blocked (auto-skipped):</b> <code>{total_blocked:,}</code>\n"
        f"📅 <b>Scheduled Jobs:</b> <code>{sched_cnt}</code> | 🚀 <b>Live (24h):</b> <code>{live_cnt}</code>\n"
        f"⚡ <b>Send Speed:</b> <code>{BROADCAST_RATE_PER_SEC} users/sec per bot</code>\n"
        f"🧹 <b>Auto-Delete:</b> After <b>{BROADCAST_TTL_HOURS} hours</b> automatically from all bots\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "<b>Commands:</b>\n"
        "  • /schedule — Select slot &amp; schedule broadcast\n"
        "  • /now — Send broadcast immediately\n"
        "  • /sendstart — Send compact '/start' Watch Videos hint anytime\n"
        "  • /checkusers — Silently check &amp; clean blocked/dead users\n"
        "  • /jobs — View, cancel, or early-delete broadcasts\n"
        "  • /bots — Check active video bots &amp; active/blocked counts"
    )
    await _reply_or_edit(update, text, reply_markup=kb)


async def bots_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Admin-only /bots — list active video bots discovered from .env + active/blocked user counts."""
    user = update.effective_user
    if not user or not _is_admin(user.id):
        await _deny_non_admin(update)
        return
    if update.callback_query:
        await update.callback_query.answer()

    video_bots = await _bot_pool.get_active_video_bots()
    if not video_bots:
        await _reply_or_edit(
            update,
            "⚠️ No active video bots found in <code>.env</code>.",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Main Menu", callback_data="bc_menu")]]),
        )
        return

    status_map = await premium_sync.get_bot_delivery_status_summary([b["username"] for b in video_bots if b["username"]])
    lines = ["🤖 <b>ACTIVE TARGET VIDEO BOTS</b>\n"]
    total_active = 0
    total_blocked = 0
    for b in video_bots:
        uname = b["username"] or "(unknown)"
        st = status_map.get(f"@{uname.lower()}", {"active": 0, "blocked": 0})
        a_cnt = int(st["active"])
        b_cnt = int(st["blocked"])
        total_active += a_cnt
        total_blocked += b_cnt
        lines.append(
            f"  • <b>#{b['slot']}</b> @{html.escape(uname)} — ✅ <code>{a_cnt:,}</code> active | 🚫 <code>{b_cnt:,}</code> blocked"
        )
    lines.append(
        f"\n📬 <b>Deliverable Reach:</b> <code>{total_active:,}</code> active "
        f"(<code>{total_blocked:,}</code> blocked skipped)"
    )

    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("🔍 Check & Clean User Status", callback_data="bc_check_users")],
        [InlineKeyboardButton("📅 Schedule Broadcast", callback_data="bc_schedule_start")],
        [InlineKeyboardButton("⬅️ Main Menu", callback_data="bc_menu")],
    ])
    await _reply_or_edit(update, "\n".join(lines), reply_markup=kb)


async def jobs_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Admin-only /jobs — view scheduled/live broadcasts with Cancel & Early-Delete buttons."""
    user = update.effective_user
    if not user or not _is_admin(user.id):
        await _deny_non_admin(update)
        return
    if update.callback_query:
        await update.callback_query.answer()

    jobs = await list_active_jobs(limit=15)
    if not jobs:
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("📅 Schedule Broadcast", callback_data="bc_schedule_start")],
            [InlineKeyboardButton("⬅️ Main Menu", callback_data="bc_menu")],
        ])
        await _reply_or_edit(update, "📭 No scheduled or live broadcasts right now.", reply_markup=kb)
        return

    status_map = {
        "scheduled": "⏰ SCHEDULED",
        "sending": "📡 SENDING LIVE",
        "live": "🚀 LIVE (24h)",
    }
    lines = ["📋 <b>SCHEDULED &amp; LIVE BROADCASTS</b>\n"]
    kb_rows: list[list[InlineKeyboardButton]] = []
    for j in jobs:
        jid = j["job_id"]
        st = status_map.get(j["status"], j["status"].upper())
        start_s = format_ist(j["start_dt"])
        end_s = format_ist(j["delete_dt"] or j["end_dt"])
        extra = ""
        if j["status"] == "live":
            extra = f"\n   📬 Sent: <code>{j['sent_count']:,}</code> (unique: <code>{j['unique_users']:,}</code>) | 🗑️ Auto-del: <b>{html.escape(end_s)}</b>"
            kb_rows.append([InlineKeyboardButton(f"🗑️ Delete {jid} Early", callback_data=f"bc_del_job_{jid}")])
        elif j["status"] == "scheduled":
            extra = f"\n   🗑️ Auto-del after 24h: {html.escape(end_s)}"
            kb_rows.append([InlineKeyboardButton(f"❌ Cancel {jid} ({j['label']})", callback_data=f"bc_cancel_job_{jid}")])
        lines.append(f"🆔 <code>{html.escape(jid)}</code> — <b>{st}</b>\n   📅 Slot: <b>{html.escape(start_s)}</b>{extra}")

    kb_rows.append([
        InlineKeyboardButton("🔄 Refresh", callback_data="bc_list_jobs"),
        InlineKeyboardButton("⬅️ Main Menu", callback_data="bc_menu"),
    ])
    await _reply_or_edit(update, "\n\n".join(lines), reply_markup=InlineKeyboardMarkup(kb_rows))


async def job_action_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Admin-only callback: cancel a scheduled job or early-delete a live broadcast."""
    query = update.callback_query
    if not query:
        return
    if not _is_admin(query.from_user.id):
        await _deny_non_admin(update)
        return

    data = query.data or ""
    if data.startswith("bc_cancel_job_"):
        jid = data.replace("bc_cancel_job_", "", 1)
        ok, msg = await cancel_scheduled_job(jid)
        await query.answer(msg, show_alert=not ok)
        if ok:
            logger.info("❌ [ScheduledBC %s] Cancelled by admin", jid)
        await jobs_command(update, context)
        return

    if data.startswith("bc_del_job_"):
        jid = data.replace("bc_del_job_", "", 1)
        rec = await claim_job_for_early_delete(jid)
        if not rec:
            await query.answer("⚠️ Broadcast already deleted or not live.", show_alert=True)
            return
        await query.answer("🗑️ Deleting broadcast across all bots...")
        asyncio.create_task(
            _execute_job_deletion(
                rec,
                context.bot,
                reason_tag="EarlyDelete",
                status_message_id=query.message.message_id if query.message else None,
            )
        )


async def _render_slot_date_picker(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Render occupied slots + earliest free slot + date buttons for Admin."""
    now_utc = _now_utc()
    earliest_ist, active_jobs = await get_earliest_free_slot_ist(now_utc=now_utc, duration_hours=SLOT_DURATION_HOURS)

    booked_lines: list[str] = []
    for j in active_jobs[:5]:
        s_dt = j.get("start_dt")
        e_dt = j.get("delete_dt") or j.get("end_dt")
        if s_dt and e_dt:
            booked_lines.append(
                f"  🔒 <code>{html.escape(j['job_id'])}</code>: {html.escape(format_ist(s_dt))} → {html.escape(format_ist(e_dt))}"
            )
    booked_block = (
        "⛔ <b>Occupied 24h Slot(s):</b>\n" + "\n".join(booked_lines) + "\n\n"
        if booked_lines
        else "🟢 <b>No broadcasts scheduled right now — all slots free!</b>\n\n"
    )

    today_ist = now_utc.astimezone(_IST).date()
    date_btns: list[InlineKeyboardButton] = []
    scan_date = earliest_ist.date()
    for offset in range(14):
        d = scan_date + timedelta(days=offset)
        avail = await get_available_times_for_date_ist(d, now_utc=now_utc, duration_hours=SLOT_DURATION_HOURS)
        if not avail:
            continue
        tag = " (Today)" if d == today_ist else (" (Tomorrow)" if d == today_ist + timedelta(days=1) else "")
        date_btns.append(InlineKeyboardButton(f"📅 {d.strftime('%d %b')}{tag}", callback_data=f"bc_date_{d.isoformat()}"))
        if len(date_btns) >= 6:
            break

    earliest_utc = earliest_ist.astimezone(timezone.utc)
    rows: list[list[InlineKeyboardButton]] = [
        [InlineKeyboardButton(f"⚡ Earliest Free: {format_ist(earliest_utc)}", callback_data=f"bc_ts_{int(earliest_utc.timestamp())}")],
        [InlineKeyboardButton("🚀 Send Right Now (Immediate)", callback_data="bc_ts_now")],
    ]
    for i in range(0, len(date_btns), 2):
        rows.append(date_btns[i:i + 2])
    rows.append([InlineKeyboardButton("❌ Cancel", callback_data="bc_wizard_cancel")])

    text = (
        "📅 <b>Step 1/2: Select Broadcast Slot (IST)</b>\n\n"
        f"{booked_block}"
        f"✅ <b>Next Free Slot:</b> <b>{html.escape(format_ist(earliest_utc))}</b> onwards\n"
        f"⏰ Auto-deletes from all bots after <b>{BROADCAST_TTL_HOURS} hours</b>.\n\n"
        "Tap a slot below or type any custom IST date &amp; time\n"
        "<i>(Example: <code>21 Dec 12:30 PM</code> or <code>today 6 PM</code>)</i>:"
    )
    await _reply_or_edit(update, text, reply_markup=InlineKeyboardMarkup(rows))
    return _STATE_CHOOSE_DATE


async def schedule_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Admin entry point: /schedule, /broadcast, or 'Schedule Broadcast' button."""
    user = update.effective_user
    if not user or not _is_admin(user.id):
        await _deny_non_admin(update)
        return ConversationHandler.END

    if update.callback_query:
        await update.callback_query.answer()

    context.user_data["bc_draft"] = {}
    return await _render_slot_date_picker(update, context)


async def send_now_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Admin shortcut: /now or 'Send Broadcast Now' button -> skip slot picker and send immediately."""
    user = update.effective_user
    if not user or not _is_admin(user.id):
        await _deny_non_admin(update)
        return ConversationHandler.END

    if update.callback_query:
        await update.callback_query.answer()

    now_utc = _now_utc()
    context.user_data["bc_draft"] = {
        "scheduled_start_utc": now_utc.isoformat(),
        "immediate": True,
    }
    return await _prompt_for_post(update, context)


async def _prompt_for_post(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    draft = context.user_data.get("bc_draft") or {}
    start_dt = datetime.fromisoformat(draft["scheduled_start_utc"])
    end_dt = start_dt + timedelta(hours=BROADCAST_TTL_HOURS)
    immediate = bool(draft.get("immediate"))

    slot_line = (
        f"🚀 <b>Mode:</b> Immediate Broadcast (starts right away)"
        if immediate
        else f"📅 <b>Scheduled Time:</b> <b>{html.escape(format_ist(start_dt))}</b>"
    )
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("⬅️ Change Slot", callback_data="bc_back_dates")],
        [InlineKeyboardButton("❌ Cancel", callback_data="bc_wizard_cancel")],
    ])
    text = (
        "📝 <b>Step 2/2: Send Your Broadcast Post</b>\n\n"
        f"{slot_line}\n"
        f"🗑️ <b>Auto-Delete ({BROADCAST_TTL_HOURS}h):</b> {html.escape(format_ist(end_dt))}\n"
        f"⚡ <b>Speed:</b> {BROADCAST_RATE_PER_SEC} users/sec per bot (with live status updates)\n\n"
        "Send the exact post to broadcast to <b>ALL active video bots</b> now 👇\n"
        "✅ Supported: <b>Text, Photo, Video (≤ 20 MB), GIF, Document, Audio, Voice, Sticker</b>\n"
        "<i>Send /cancel to abort.</i>"
    )
    await _reply_or_edit(update, text, reply_markup=kb)
    return _STATE_SEND_POST


async def schedule_choose_date(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    if not query or not _is_admin(query.from_user.id):
        await _deny_non_admin(update)
        return ConversationHandler.END
    await query.answer()

    data = query.data or ""
    if data == "bc_back_dates":
        return await _render_slot_date_picker(update, context)

    try:
        chosen_date = datetime.strptime(data.replace("bc_date_", "", 1), "%Y-%m-%d").date()
    except Exception:
        return await _render_slot_date_picker(update, context)

    now_utc = _now_utc()
    avail_times = await get_available_times_for_date_ist(chosen_date, now_utc=now_utc, duration_hours=SLOT_DURATION_HOURS)
    if not avail_times:
        await query.answer("⚠️ All slots on that date are occupied. Pick another date!", show_alert=True)
        return await _render_slot_date_picker(update, context)

    active_jobs = await get_active_slot_jobs(now_utc=now_utc)
    booked_note = ""
    for j in active_jobs:
        end_dt = j.get("delete_dt") or j.get("end_dt")
        if end_dt:
            end_ist = end_dt.astimezone(_IST)
            if end_ist.date() == chosen_date:
                booked_note = (
                    f"🔒 Earlier slots on <b>{chosen_date.strftime('%d %b')}</b> are occupied till "
                    f"<b>{end_ist.strftime('%I:%M %p IST')}</b> — showing free slots from "
                    f"<b>{end_ist.strftime('%I:%M %p IST')}</b> onwards:\n\n"
                )
                break

    btns = [
        InlineKeyboardButton(dt_ist.strftime("%I:%M %p"), callback_data=f"bc_ts_{int(dt_ist.astimezone(timezone.utc).timestamp())}")
        for dt_ist in avail_times
    ]
    rows: list[list[InlineKeyboardButton]] = [btns[i:i + 3] for i in range(0, len(btns), 3)]
    rows.append([
        InlineKeyboardButton("⬅️ Back to Dates", callback_data="bc_back_dates"),
        InlineKeyboardButton("❌ Cancel", callback_data="bc_wizard_cancel"),
    ])
    text = (
        f"🕒 <b>Select Start Time — {chosen_date.strftime('%d %b %Y')} (IST)</b>\n\n"
        f"{booked_note}"
        "Tap an available time below or type a custom IST time\n"
        f"<i>(Example: <code>{chosen_date.strftime('%d %b')} 12:30 PM</code>)</i>:"
    )
    await _reply_or_edit(update, text, reply_markup=InlineKeyboardMarkup(rows))
    return _STATE_CHOOSE_TIME


async def schedule_choose_time(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    if not query or not _is_admin(query.from_user.id):
        await _deny_non_admin(update)
        return ConversationHandler.END
    await query.answer()

    data = query.data or ""
    draft = context.user_data.setdefault("bc_draft", {})

    if data == "bc_ts_now":
        draft["scheduled_start_utc"] = _now_utc().isoformat()
        draft["immediate"] = True
        return await _prompt_for_post(update, context)

    force_overlap = data.startswith("bc_force_ts_")
    ts_str = data.replace("bc_force_ts_", "", 1) if force_overlap else data.replace("bc_ts_", "", 1)
    try:
        start_utc = datetime.fromtimestamp(int(ts_str), tz=timezone.utc)
    except Exception:
        return await _render_slot_date_picker(update, context)

    if not force_overlap:
        free, conflict = await is_slot_free(start_utc)
        if not free and conflict:
            c_end = format_ist(conflict.get("delete_dt") or conflict.get("end_dt"))
            kb = InlineKeyboardMarkup([
                [InlineKeyboardButton("⚠️ Schedule Anyway (Overlap)", callback_data=f"bc_force_ts_{int(start_utc.timestamp())}")],
                [InlineKeyboardButton("⬅️ Pick Another Slot", callback_data="bc_back_dates")],
            ])
            await _reply_or_edit(
                update,
                f"⚠️ <b>Slot Overlaps Existing Job <code>{html.escape(conflict['job_id'])}</code>!</b>\n\n"
                f"🔒 Occupied till: <b>{html.escape(c_end)}</b>\n"
                "Choose a free slot after that time, or tap below to override.",
                reply_markup=kb,
            )
            return _STATE_CHOOSE_DATE

    draft["scheduled_start_utc"] = start_utc.isoformat()
    draft["immediate"] = start_utc <= _now_utc()
    return await _prompt_for_post(update, context)


async def schedule_custom_datetime(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    user = update.effective_user
    if not user or not _is_admin(user.id):
        await _deny_non_admin(update)
        return ConversationHandler.END

    msg = update.message
    if not msg:
        return _STATE_CHOOSE_DATE

    parsed_ist = parse_custom_ist_datetime(msg.text or "")
    if parsed_ist is None:
        await msg.reply_text(
            "⚠️ Could not understand that date/time.\n"
            "Tap a button above or type in IST like:\n"
            "• <code>21 Dec 12:00 PM</code>\n"
            "• <code>today 6:30 PM</code>\n"
            "• <code>tomorrow 12 PM</code>",
            parse_mode="HTML",
        )
        return _STATE_CHOOSE_DATE

    start_utc = parsed_ist.astimezone(timezone.utc)
    if start_utc < _now_utc() - timedelta(minutes=1):
        await msg.reply_text(
            "⚠️ That time is in the past. Please enter a future IST time or tap <b>🚀 Send Right Now</b>.",
            parse_mode="HTML",
        )
        return _STATE_CHOOSE_DATE

    free, conflict = await is_slot_free(start_utc)
    if not free and conflict:
        c_end = format_ist(conflict.get("delete_dt") or conflict.get("end_dt"))
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("⚠️ Schedule Anyway (Overlap)", callback_data=f"bc_force_ts_{int(start_utc.timestamp())}")],
            [InlineKeyboardButton("⬅️ Pick Free Slot", callback_data="bc_back_dates")],
        ])
        await msg.reply_text(
            f"⚠️ <b>{html.escape(format_ist(start_utc))}</b> overlaps existing job "
            f"<code>{html.escape(conflict['job_id'])}</code> (occupied till <b>{html.escape(c_end)}</b>).\n\n"
            f"Recommended: pick a time from <b>{html.escape(c_end)}</b> onwards, or override below.",
            parse_mode="HTML",
            reply_markup=kb,
        )
        return _STATE_CHOOSE_DATE

    draft = context.user_data.setdefault("bc_draft", {})
    draft["scheduled_start_utc"] = start_utc.isoformat()
    draft["immediate"] = start_utc <= _now_utc()
    return await _prompt_for_post(update, context)


async def schedule_receive_post(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Capture Admin's broadcast post, save job to DB, and trigger immediately if due."""
    user = update.effective_user
    if not user or not _is_admin(user.id):
        await _deny_non_admin(update)
        return ConversationHandler.END

    msg = update.message
    if not msg:
        return _STATE_SEND_POST

    draft = context.user_data.get("bc_draft")
    if not draft or not draft.get("scheduled_start_utc"):
        return await schedule_start(update, context)

    payload = _CrossBotPayload(msg, context.bot, BROADCAST_BOT_TOKEN)
    if payload.file_obj is not None:
        fsize = int(getattr(payload.file_obj, "file_size", None) or 0)
        if fsize > _TELEGRAM_MAX_DOWNLOAD_BYTES:
            await msg.reply_text(
                "⚠️ This media exceeds Telegram's <b>20 MB</b> Bot API download limit for cross-bot sending.\n"
                "Please compress it under 20 MB and send it again.",
                parse_mode="HTML",
            )
            return _STATE_SEND_POST

    if payload.text is None and payload.media_kind is None:
        await msg.reply_text(
            "⚠️ Unsupported message type. Please send text, photo, video (≤ 20 MB), GIF, document, audio, voice, or sticker."
        )
        return _STATE_SEND_POST

    start_utc = datetime.fromisoformat(draft["scheduled_start_utc"])
    immediate = bool(draft.get("immediate")) or start_utc <= _now_utc()

    job = await create_scheduled_broadcast(
        scheduled_start_utc=start_utc,
        payload_dict=payload.to_dict(),
        source_chat_id=msg.chat_id,
        source_message_id=msg.message_id,
        duration_hours=SLOT_DURATION_HOURS,
    )
    context.user_data.pop("bc_draft", None)

    jid = job["job_id"]
    video_bots = await _bot_pool.get_active_video_bots()
    bots_disp = ", ".join(f"@{b['username']}" for b in video_bots if b["username"]) or "Active video bots"

    logger.info(
        "📅 [ScheduledBC %s] CREATED start='%s' immediate=%s bots=%d",
        jid, format_ist(job["start_dt"]), immediate, len(video_bots),
    )

    if immediate:
        await msg.reply_text(
            f"🚀 <b>Starting Broadcast <code>{html.escape(jid)}</code> Now!</b>\n"
            f"🤖 <b>Target Bots ({len(video_bots)}):</b> <code>{html.escape(bots_disp)}</code>\n"
            "📡 Live sending status will appear in the next message…",
            parse_mode="HTML",
        )
        asyncio.create_task(process_scheduler_tick(admin_bot=context.bot))
    else:
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton(f"❌ Cancel {jid}", callback_data=f"bc_cancel_job_{jid}")],
            [InlineKeyboardButton("📋 View All Jobs", callback_data="bc_list_jobs")],
        ])
        await msg.reply_text(
            "✅ <b>Broadcast Scheduled Successfully!</b>\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            f"🆔 <b>Job ID:</b> <code>{html.escape(jid)}</code>\n"
            f"📅 <b>Will Send At:</b> <b>{html.escape(format_ist(job['start_dt']))}</b>\n"
            f"🗑️ <b>Auto-Delete ({BROADCAST_TTL_HOURS}h):</b> <b>{html.escape(format_ist(job['end_dt']))}</b>\n"
            f"🤖 <b>Target Bots ({len(video_bots)}):</b> <code>{html.escape(bots_disp)}</code>\n"
            f"⚡ <b>Speed:</b> {BROADCAST_RATE_PER_SEC} users/sec per bot\n\n"
            "📡 When the scheduled time arrives, it will automatically broadcast to all video bots "
            "and send you <b>live progress updates</b> right here!",
            parse_mode="HTML",
            reply_markup=kb,
        )

    return ConversationHandler.END


async def schedule_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    user = update.effective_user
    if not user or not _is_admin(user.id):
        await _deny_non_admin(update)
        return ConversationHandler.END
    if update.callback_query:
        await update.callback_query.answer("Cancelled.")
    context.user_data.pop("bc_draft", None)
    await _reply_or_edit(
        update,
        "❌ Broadcast scheduling cancelled.",
        reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Main Menu", callback_data="bc_menu")]]),
    )
    return ConversationHandler.END


async def fallback_non_admin_or_unknown(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    if not user or not _is_admin(user.id):
        await _deny_non_admin(update)


# ══════════════════════════════════════════════════════════════════════════════
#  APPLICATION SETUP & STANDALONE MAIN LOOP
# ══════════════════════════════════════════════════════════════════════════════

def build_application(token: str) -> Application:
    """Build the standalone Broadcast Bot Application with all admin-only handlers."""
    app = Application.builder().token(token).request(_build_http_request()).build()

    conv = ConversationHandler(
        entry_points=[
            CommandHandler("schedule", schedule_start),
            CommandHandler("broadcast", schedule_start),
            CommandHandler("now", send_now_start),
            CallbackQueryHandler(schedule_start, pattern=r"^bc_schedule_start$"),
            CallbackQueryHandler(send_now_start, pattern=r"^bc_send_now_start$"),
        ],
        states={
            _STATE_CHOOSE_DATE: [
                CallbackQueryHandler(schedule_choose_date, pattern=r"^bc_date_\d{4}-\d{2}-\d{2}$"),
                CallbackQueryHandler(schedule_choose_date, pattern=r"^bc_back_dates$"),
                CallbackQueryHandler(schedule_choose_time, pattern=r"^bc_(?:force_)?ts_(?:\d+|now)$"),
                MessageHandler(filters.TEXT & ~filters.COMMAND, schedule_custom_datetime),
            ],
            _STATE_CHOOSE_TIME: [
                CallbackQueryHandler(schedule_choose_time, pattern=r"^bc_(?:force_)?ts_(?:\d+|now)$"),
                CallbackQueryHandler(schedule_choose_date, pattern=r"^bc_back_dates$"),
                MessageHandler(filters.TEXT & ~filters.COMMAND, schedule_custom_datetime),
            ],
            _STATE_SEND_POST: [
                CallbackQueryHandler(schedule_choose_date, pattern=r"^bc_back_dates$"),
                MessageHandler(filters.ALL & ~filters.COMMAND, schedule_receive_post),
            ],
        },
        fallbacks=[
            CommandHandler("cancel", schedule_cancel),
            CallbackQueryHandler(schedule_cancel, pattern=r"^bc_wizard_cancel$"),
        ],
        per_user=True,
        allow_reentry=True,
    )
    app.add_handler(conv, group=-1)

    app.add_handler(CommandHandler(["start", "menu", "help"], start_command))
    app.add_handler(CommandHandler(["jobs", "list"], jobs_command))
    app.add_handler(CommandHandler("bots", bots_command))
    app.add_handler(CommandHandler("checkusers", check_users_command))
    app.add_handler(CommandHandler(["sendstart", "starthint"], send_start_hint_command))

    app.add_handler(CallbackQueryHandler(start_command, pattern=r"^bc_menu$"))
    app.add_handler(CallbackQueryHandler(jobs_command, pattern=r"^bc_list_jobs$"))
    app.add_handler(CallbackQueryHandler(bots_command, pattern=r"^bc_list_bots$"))
    app.add_handler(CallbackQueryHandler(check_users_command, pattern=r"^bc_check_users$"))
    app.add_handler(CallbackQueryHandler(send_start_hint_command, pattern=r"^bc_send_start_hint$"))
    app.add_handler(CallbackQueryHandler(job_action_callback, pattern=r"^bc_(cancel|del)_job_"))

    # Block any non-admin messages/callbacks explicitly
    app.add_handler(MessageHandler(filters.ALL, fallback_non_admin_or_unknown))
    app.add_handler(CallbackQueryHandler(fallback_non_admin_or_unknown))
    return app


async def _async_main() -> None:
    global _broadcast_app, _scheduler_task

    if not BROADCAST_BOT_TOKEN:
        logger.error("❌ BROADCAST_BOT_TOKEN is not set in %s! Add BROADCAST_BOT_TOKEN=<token> to .env", _ENV_FILE)
        print("❌ BROADCAST_BOT_TOKEN is missing in .env! Please set BROADCAST_BOT_TOKEN=<token> and restart.", flush=True)
        return

    await premium_sync.init_premium_sync()
    await init_broadcast_db()

    app = build_application(BROADCAST_BOT_TOKEN)
    _broadcast_app = app

    await app.initialize()
    me = await app.bot.get_me()
    logger.info("=" * 60)
    logger.info("📣 BROADCAST BOT ONLINE: @%s (ID: %s)", me.username, me.id)
    logger.info("   Admin IDs: %s | Rate: %d/s/bot | Auto-Delete: %dh", sorted(ADMIN_USER_IDS), BROADCAST_RATE_PER_SEC, BROADCAST_TTL_HOURS)
    logger.info("   Shared DB: %s | Log: %s", _get_db_path(), _LOG_FILE)
    logger.info("=" * 60)

    # Pre-warm outbound video bot clients from .env
    active_vbots = await _bot_pool.get_active_video_bots()
    logger.info("🤖 Discovered %d active video bot(s) from .env", len(active_vbots))

    _scheduler_task = asyncio.create_task(_scheduler_loop(), name="broadcast_scheduler_loop")

    await app.start()
    await app.updater.start_polling(
        allowed_updates=Update.ALL_TYPES,
        poll_interval=1.0,
        timeout=30,
        drop_pending_updates=False,
    )
    print(f"📣 BROADCAST BOT READY: @{me.username} (Admin-only | {len(active_vbots)} video bots loaded)", flush=True)

    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig_name in ("SIGINT", "SIGTERM"):
        sig = getattr(signal, sig_name, None)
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
        logger.info("🛑 Shutting down broadcast_bot.py...")
        if _scheduler_task and not _scheduler_task.done():
            _scheduler_task.cancel()
            try:
                await _scheduler_task
            except asyncio.CancelledError:
                pass
        try:
            await app.updater.stop()
            await app.stop()
            await app.shutdown()
        except Exception:
            pass
        await _bot_pool.shutdown_all()
        logger.info("✅ broadcast_bot.py shutdown complete.")


def main() -> None:
    try:
        asyncio.run(_async_main())
    except KeyboardInterrupt:
        logger.info("🛑 Stopped by KeyboardInterrupt")
    except Exception:
        logger.error("FATAL: broadcast_bot.py crashed:\n%s", traceback.format_exc())
        sys.exit(1)


if __name__ == "__main__":
    main()
