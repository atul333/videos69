"""
ad_booking_db.py — Persistent Broadcast Auto-Delete (24h) & Ad Slot Booking Store
----------------------------------------------------------------------------------
Stores all broadcast deliveries (for restart-safe 24-hour auto-deletion across
all fleet bots) and self-serve advertisement slot bookings (with PhonePe Gift
Card payment review, non-overlapping 24-hour slot scheduling, and admin approval)
inside the shared SQLite database (premium_shared.db).
"""

import asyncio
import json
import os
import random
import re
from datetime import date, datetime, timedelta, timezone
from typing import Any, Optional

import aiosqlite

import premium_sync as _premium_sync

_IST = timezone(timedelta(hours=5, minutes=30))
_IST_OFFSET = timedelta(hours=5, minutes=30)

BROADCAST_TTL_HOURS = max(1, int(os.getenv("BROADCAST_TTL_HOURS", "24")))
AD_SLOT_DURATION_HOURS = max(1, int(os.getenv("AD_SLOT_DURATION_HOURS", "24")))

ACTIVE_SLOT_STATUSES = ("pending_approval", "approved", "broadcasting", "live")

_write_lock = asyncio.Lock()
_db_ready = False
_db_path_override: Optional[str] = None


def _get_db_path() -> str:
    return _db_path_override or _premium_sync.SHARED_DB_PATH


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


def _norm_bot_set(bot_usernames: list[str]) -> set[str]:
    return {
        f"@{str(b).strip().lstrip('@').lower()}"
        for b in (bot_usernames or [])
        if str(b or "").strip().lstrip("@")
    }


async def _open_db() -> aiosqlite.Connection:
    db = await aiosqlite.connect(_get_db_path(), timeout=15)
    await db.execute("PRAGMA journal_mode=WAL")
    await db.execute("PRAGMA synchronous=NORMAL")
    await db.execute("PRAGMA busy_timeout=5000")
    return db


_DDL = """
CREATE TABLE IF NOT EXISTS broadcast_records (
    bc_id            TEXT PRIMARY KEY,
    label            TEXT NOT NULL,
    mode             TEXT NOT NULL DEFAULT 'all',
    scope_label      TEXT NOT NULL DEFAULT 'All Bots',
    source_bot_token TEXT NOT NULL DEFAULT '',
    booking_id       TEXT,
    sent_count       INTEGER NOT NULL DEFAULT 0,
    created_at       TEXT NOT NULL,
    delete_at        TEXT NOT NULL,
    status           TEXT NOT NULL DEFAULT 'sent',
    deleted_at       TEXT
);
CREATE INDEX IF NOT EXISTS idx_bc_rec_status_delete
    ON broadcast_records(status, delete_at);

CREATE TABLE IF NOT EXISTS broadcast_deliveries (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    bc_id      TEXT NOT NULL,
    bot_token  TEXT NOT NULL,
    chat_id    INTEGER NOT NULL,
    message_id INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_bc_deliv_bc_id
    ON broadcast_deliveries(bc_id);

CREATE TABLE IF NOT EXISTS ad_bookings (
    booking_id           TEXT PRIMARY KEY,
    user_id              INTEGER NOT NULL,
    username             TEXT,
    first_name           TEXT NOT NULL DEFAULT '',
    package_type         TEXT NOT NULL DEFAULT 'combo',
    target_bots_json     TEXT NOT NULL DEFAULT '[]',
    total_users_snapshot INTEGER NOT NULL DEFAULT 0,
    amount_inr           INTEGER NOT NULL DEFAULT 0,
    scheduled_start_utc  TEXT NOT NULL,
    scheduled_end_utc    TEXT NOT NULL,
    source_bot_token     TEXT NOT NULL DEFAULT '',
    ad_chat_id           INTEGER NOT NULL DEFAULT 0,
    ad_message_id        INTEGER NOT NULL DEFAULT 0,
    ad_payload_json      TEXT NOT NULL DEFAULT '{}',
    gift_card_number     TEXT NOT NULL DEFAULT '',
    gift_card_pin        TEXT NOT NULL DEFAULT '',
    status               TEXT NOT NULL DEFAULT 'pending_approval',
    bc_id                TEXT,
    admin_chat_id        INTEGER,
    admin_message_id     INTEGER,
    created_at           TEXT NOT NULL,
    approved_at          TEXT,
    sent_at              TEXT,
    completed_at         TEXT,
    error_msg            TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_ad_bookings_status_start
    ON ad_bookings(status, scheduled_start_utc);
CREATE INDEX IF NOT EXISTS idx_ad_bookings_user
    ON ad_bookings(user_id, created_at);
"""


async def init_ad_booking_db(db_path: Optional[str] = None) -> None:
    """Create broadcast auto-delete and ad booking tables in premium_shared.db."""
    global _db_ready, _db_path_override
    if db_path is not None:
        _db_path_override = db_path
        _db_ready = False
    async with _write_lock:
        db = await _open_db()
        try:
            await db.executescript(_DDL)
            # Recover any deletion jobs interrupted by a sudden restart
            await db.execute("UPDATE broadcast_records SET status = 'sent' WHERE status = 'deleting'")
            await db.commit()
            _db_ready = True
        finally:
            await db.close()


async def _ensure_ready() -> None:
    if not _db_ready:
        await init_ad_booking_db()


# ══════════════════════════════════════════════════════════════════════════════
#  PERSISTENT BROADCAST RECORDS & 24-HOUR AUTO-DELETE
# ══════════════════════════════════════════════════════════════════════════════

async def save_broadcast_record(
    bc_id: str,
    label: str,
    mode: str,
    scope_label: str,
    source_bot_token: str,
    deliveries: list[tuple[str, int, int]],
    ttl_hours: float = BROADCAST_TTL_HOURS,
    booking_id: Optional[str] = None,
    created_at_utc: Optional[datetime] = None,
) -> datetime:
    """Persist a broadcast and all (bot_token, chat_id, message_id) deliveries for 24h auto-delete."""
    await _ensure_ready()
    created = created_at_utc or _now_utc()
    delete_at = created + timedelta(hours=float(ttl_hours))
    status = "sent" if deliveries else "deleted"
    deleted_iso = _to_iso(created) if not deliveries else None

    async with _write_lock:
        db = await _open_db()
        try:
            await db.execute(
                """
                INSERT OR REPLACE INTO broadcast_records
                    (bc_id, label, mode, scope_label, source_bot_token, booking_id,
                     sent_count, created_at, delete_at, status, deleted_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    bc_id,
                    label,
                    mode,
                    scope_label,
                    source_bot_token or "",
                    booking_id,
                    len(deliveries),
                    _to_iso(created),
                    _to_iso(delete_at),
                    status,
                    deleted_iso,
                ),
            )
            await db.execute("DELETE FROM broadcast_deliveries WHERE bc_id = ?", (bc_id,))
            if deliveries:
                await db.executemany(
                    "INSERT INTO broadcast_deliveries (bc_id, bot_token, chat_id, message_id) VALUES (?, ?, ?, ?)",
                    [(bc_id, str(tok), int(uid), int(mid)) for tok, uid, mid in deliveries],
                )
            await db.commit()
        finally:
            await db.close()
    return delete_at


async def get_active_broadcast_records(limit: int = 20) -> list[dict[str, Any]]:
    """Return active (not yet deleted) broadcasts ordered newest first."""
    await _ensure_ready()
    db = await _open_db()
    try:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            """
            SELECT bc_id, label, mode, scope_label, source_bot_token, booking_id,
                   sent_count, created_at, delete_at, status
            FROM broadcast_records
            WHERE status = 'sent'
            ORDER BY created_at DESC
            LIMIT ?
            """,
            (int(limit),),
        ) as cur:
            return [dict(r) for r in await cur.fetchall()]
    finally:
        await db.close()


async def get_broadcast_record_with_deliveries(bc_id: str) -> Optional[dict[str, Any]]:
    """Load one broadcast record together with its list of (bot_token, chat_id, message_id)."""
    await _ensure_ready()
    db = await _open_db()
    try:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT * FROM broadcast_records WHERE bc_id = ?",
            (bc_id,),
        ) as cur:
            row = await cur.fetchone()
            if not row:
                return None
            rec = dict(row)
        async with db.execute(
            "SELECT bot_token, chat_id, message_id FROM broadcast_deliveries WHERE bc_id = ?",
            (bc_id,),
        ) as cur:
            rec["deliveries"] = [(str(r[0]), int(r[1]), int(r[2])) for r in await cur.fetchall()]
        return rec
    finally:
        await db.close()


async def claim_due_broadcast_deletions(now_utc: Optional[datetime] = None) -> list[dict[str, Any]]:
    """Atomically claim all broadcasts whose delete_at <= now_utc for 24h auto-deletion."""
    await _ensure_ready()
    now_iso = _to_iso(now_utc or _now_utc())
    claimed: list[dict[str, Any]] = []
    async with _write_lock:
        db = await _open_db()
        try:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                """
                SELECT * FROM broadcast_records
                WHERE status = 'sent' AND delete_at <= ?
                ORDER BY delete_at ASC
                """,
                (now_iso,),
            ) as cur:
                rows = [dict(r) for r in await cur.fetchall()]

            for rec in rows:
                bc_id = rec["bc_id"]
                await db.execute(
                    "UPDATE broadcast_records SET status = 'deleting' WHERE bc_id = ? AND status = 'sent'",
                    (bc_id,),
                )
                async with db.execute(
                    "SELECT bot_token, chat_id, message_id FROM broadcast_deliveries WHERE bc_id = ?",
                    (bc_id,),
                ) as dcur:
                    rec["deliveries"] = [(str(r[0]), int(r[1]), int(r[2])) for r in await dcur.fetchall()]
                claimed.append(rec)
            if rows:
                await db.commit()
        finally:
            await db.close()
    return claimed


async def mark_broadcast_deleted(bc_id: str) -> None:
    """Mark a broadcast as deleted and purge its per-chat delivery rows."""
    await _ensure_ready()
    now_iso = _to_iso(_now_utc())
    async with _write_lock:
        db = await _open_db()
        try:
            await db.execute(
                "UPDATE broadcast_records SET status = 'deleted', deleted_at = ? WHERE bc_id = ?",
                (now_iso, bc_id),
            )
            await db.execute("DELETE FROM broadcast_deliveries WHERE bc_id = ?", (bc_id,))
            await db.commit()
        finally:
            await db.close()


# ══════════════════════════════════════════════════════════════════════════════
#  AD SLOT SCHEDULING, CONFLICT DETECTION & BOOKINGS
# ══════════════════════════════════════════════════════════════════════════════

def _decode_booking_row(row: dict[str, Any]) -> dict[str, Any]:
    out = dict(row)
    try:
        out["target_bots"] = json.loads(out.get("target_bots_json") or "[]")
    except Exception:
        out["target_bots"] = []
    try:
        out["ad_payload"] = json.loads(out.get("ad_payload_json") or "{}")
    except Exception:
        out["ad_payload"] = {}
    out["start_dt"] = _from_iso(out.get("scheduled_start_utc"))
    out["end_dt"] = _from_iso(out.get("scheduled_end_utc"))
    return out


async def _fetch_conflicting_intervals_unlocked(
    db: aiosqlite.Connection,
    target_bots: list[str],
    now_utc: datetime,
    exclude_booking_id: Optional[str] = None,
) -> list[tuple[datetime, datetime, dict[str, Any]]]:
    """Return sorted [(start_utc, end_utc, booking_dict)] overlapping target_bots with end > now_utc."""
    wanted = _norm_bot_set(target_bots)
    placeholders = ",".join("?" for _ in ACTIVE_SLOT_STATUSES)
    params: list[Any] = list(ACTIVE_SLOT_STATUSES) + [_to_iso(now_utc)]
    sql = f"""
        SELECT * FROM ad_bookings
        WHERE status IN ({placeholders}) AND scheduled_end_utc > ?
        ORDER BY scheduled_start_utc ASC
    """
    db.row_factory = aiosqlite.Row
    intervals: list[tuple[datetime, datetime, dict[str, Any]]] = []
    async with db.execute(sql, params) as cur:
        for r in await cur.fetchall():
            b = _decode_booking_row(dict(r))
            if exclude_booking_id and b["booking_id"] == exclude_booking_id:
                continue
            b_bots = _norm_bot_set(b["target_bots"])
            if wanted and b_bots and not (wanted & b_bots):
                continue
            if b["start_dt"] and b["end_dt"]:
                intervals.append((b["start_dt"], b["end_dt"], b))
    intervals.sort(key=lambda x: x[0])
    return intervals


async def get_active_slot_bookings(
    target_bots: list[str],
    now_utc: Optional[datetime] = None,
) -> list[dict[str, Any]]:
    """Return active bookings overlapping target_bots whose window ends in the future."""
    await _ensure_ready()
    ref_now = now_utc or _now_utc()
    db = await _open_db()
    try:
        intervals = await _fetch_conflicting_intervals_unlocked(db, target_bots, ref_now)
        return [item[2] for item in intervals]
    finally:
        await db.close()


def _intervals_overlap_window(
    intervals: list[tuple[datetime, datetime, Any]],
    start_utc: datetime,
    duration_hours: int = AD_SLOT_DURATION_HOURS,
) -> Optional[tuple[datetime, datetime, Any]]:
    end_utc = start_utc + timedelta(hours=duration_hours)
    for b_start, b_end, rec in intervals:
        if start_utc < b_end and end_utc > b_start:
            return (b_start, b_end, rec)
    return None


def _next_clean_hour_ist(now_utc: datetime, min_lead_minutes: int = 10) -> datetime:
    """Return next whole hour in IST that is at least min_lead_minutes after now_utc."""
    target = (now_utc + timedelta(minutes=min_lead_minutes)).astimezone(_IST)
    floored = target.replace(minute=0, second=0, microsecond=0)
    if target > floored:
        floored += timedelta(hours=1)
    return floored


async def is_slot_available(
    target_bots: list[str],
    start_utc: datetime,
    duration_hours: int = AD_SLOT_DURATION_HOURS,
    now_utc: Optional[datetime] = None,
    exclude_booking_id: Optional[str] = None,
) -> tuple[bool, Optional[dict[str, Any]]]:
    """Check if [start_utc, start_utc + duration_hours) is free for all target_bots."""
    await _ensure_ready()
    ref_now = now_utc or _now_utc()
    db = await _open_db()
    try:
        intervals = await _fetch_conflicting_intervals_unlocked(
            db, target_bots, ref_now, exclude_booking_id=exclude_booking_id
        )
        hit = _intervals_overlap_window(intervals, start_utc, duration_hours=duration_hours)
        return (hit is None, hit[2] if hit else None)
    finally:
        await db.close()


async def get_earliest_available_start_ist(
    target_bots: list[str],
    now_utc: Optional[datetime] = None,
    duration_hours: int = AD_SLOT_DURATION_HOURS,
) -> tuple[datetime, list[dict[str, Any]]]:
    """Compute the earliest available start time (IST) for a full 24-hour ad slot.

    Example: if an active booking occupies up to 21 Dec 12:00 PM IST, this returns
    21 Dec 12:00 PM IST (and the list of active bookings for display).
    """
    await _ensure_ready()
    ref_now = now_utc or _now_utc()
    base_ist = _next_clean_hour_ist(ref_now, min_lead_minutes=10)
    cand_utc = base_ist.astimezone(timezone.utc)

    db = await _open_db()
    try:
        intervals = await _fetch_conflicting_intervals_unlocked(db, target_bots, ref_now)
    finally:
        await db.close()

    for b_start, b_end, _ in intervals:
        if b_end <= cand_utc:
            continue
        cand_end = cand_utc + timedelta(hours=duration_hours)
        if cand_end <= b_start:
            break
        cand_utc = b_end

    return cand_utc.astimezone(_IST), [item[2] for item in intervals]


async def get_available_times_for_date_ist(
    target_bots: list[str],
    target_date_ist: date,
    now_utc: Optional[datetime] = None,
    duration_hours: int = AD_SLOT_DURATION_HOURS,
) -> list[datetime]:
    """Return sorted available start datetimes (IST) on target_date_ist (hourly + exact booking ends)."""
    await _ensure_ready()
    ref_now = now_utc or _now_utc()
    min_start_utc = ref_now + timedelta(minutes=5)

    db = await _open_db()
    try:
        intervals = await _fetch_conflicting_intervals_unlocked(db, target_bots, ref_now)
    finally:
        await db.close()

    candidates_ist: set[datetime] = set()
    for hr in range(24):
        candidates_ist.add(
            datetime(target_date_ist.year, target_date_ist.month, target_date_ist.day, hr, 0, tzinfo=_IST)
        )
    # Also include exact end times of existing bookings falling on this date (e.g. 12:30 PM)
    for _, b_end, _ in intervals:
        b_end_ist = b_end.astimezone(_IST).replace(second=0, microsecond=0)
        if b_end_ist.date() == target_date_ist:
            candidates_ist.add(b_end_ist)

    available: list[datetime] = []
    for cand_ist in sorted(candidates_ist):
        cand_utc = cand_ist.astimezone(timezone.utc)
        if cand_utc < min_start_utc:
            continue
        if _intervals_overlap_window(intervals, cand_utc, duration_hours=duration_hours) is None:
            available.append(cand_ist)
    return available


def parse_custom_ist_datetime(raw_text: str, now_utc: Optional[datetime] = None) -> Optional[datetime]:
    """Parse flexible IST date/time inputs such as '21 Dec 12:00 PM', '21/12 14:30', 'today 6 PM'."""
    s = re.sub(r"\s+", " ", str(raw_text or "").strip())
    if not s:
        return None
    s_clean = re.sub(r"\bist\b", "", s, flags=re.IGNORECASE).strip()
    now_ist = (now_utc or _now_utc()).astimezone(_IST)

    # Support 'today ...' / 'tomorrow ...'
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

    # Normalize compact AM/PM (e.g. '12PM' -> '12 PM')
    s_norm = re.sub(r"(\d)(am|pm)\b", r"\1 \2", s_clean, flags=re.IGNORECASE)
    s_norm = s_norm.replace(",", " ")
    s_norm = re.sub(r"\s+", " ", s_norm).strip()

    formats_with_year = (
        "%d %b %Y %I:%M %p",
        "%d %b %Y %I %p",
        "%d %B %Y %I:%M %p",
        "%d %B %Y %I %p",
        "%d %b %Y %H:%M",
        "%d-%m-%Y %I:%M %p",
        "%d-%m-%Y %I %p",
        "%d-%m-%Y %H:%M",
        "%d/%m/%Y %I:%M %p",
        "%d/%m/%Y %I %p",
        "%d/%m/%Y %H:%M",
        "%Y-%m-%d %H:%M",
        "%Y-%m-%d %I:%M %p",
    )
    for fmt in formats_with_year:
        try:
            dt = datetime.strptime(s_norm, fmt)
            return dt.replace(tzinfo=_IST)
        except ValueError:
            continue

    formats_no_year = (
        "%d %b %I:%M %p",
        "%d %b %I %p",
        "%d %B %I:%M %p",
        "%d %B %I %p",
        "%d %b %H:%M",
        "%d-%m %I:%M %p",
        "%d-%m %I %p",
        "%d-%m %H:%M",
        "%d/%m %I:%M %p",
        "%d/%m %I %p",
        "%d/%m %H:%M",
    )
    for fmt in formats_no_year:
        try:
            dt = datetime.strptime(s_norm, fmt)
            candidate = dt.replace(year=now_ist.year, tzinfo=_IST)
            # If user wrote e.g. '02 Jan 12 PM' in late December, roll to next year
            if candidate < now_ist - timedelta(days=30):
                candidate = candidate.replace(year=now_ist.year + 1)
            return candidate
        except ValueError:
            continue
    return None


def parse_phonepe_gift_card(raw_text: str) -> tuple[Optional[str], Optional[str]]:
    """Extract (card_number, pin) from user text if present.

    Supports formats like:
      - '1234567890123456 123456'
      - 'Card: 1234-5678-9012-3456\\nPIN: 123456'
      - Single 16-digit card number alone (returns (card, None))
      - Single 4-8 digit PIN alone (returns (None, pin))
    """
    text = str(raw_text or "").strip()
    if not text:
        return None, None

    # Check labelled patterns first
    m_card = re.search(r"(?:card(?:\s*no|\s*number)?|number|voucher)\s*[:=\-#]?\s*([0-9][0-9\s\-]{10,24}[0-9])", text, re.I)
    m_pin = re.search(r"(?:pin|code|otp)\s*[:=\-#]?\s*([0-9]{4,8})", text, re.I)
    if m_card and m_pin:
        card_digits = re.sub(r"\D", "", m_card.group(1))
        pin_digits = re.sub(r"\D", "", m_pin.group(1))
        if len(card_digits) >= 12 and 4 <= len(pin_digits) <= 8:
            return card_digits, pin_digits

    # Split by lines and strip spaces/dashes within each token group
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if len(lines) >= 2:
        l1_digits = re.sub(r"\D", "", lines[0])
        l2_digits = re.sub(r"\D", "", lines[1])
        if len(l1_digits) >= 12 and 4 <= len(l2_digits) <= 8:
            return l1_digits, l2_digits

    # Look for digit groups separated by whitespace/punctuation
    compact_groups = [re.sub(r"[\-\s]", "", g) for g in re.findall(r"[0-9][0-9\-]{2,}", text)]
    # Check if 4 groups of 4 digits (e.g. '1234 5678 9012 3456') + optional 6-digit PIN
    if len(compact_groups) == 5 and all(len(g) == 4 for g in compact_groups[:4]) and 4 <= len(compact_groups[4]) <= 8:
        return "".join(compact_groups[:4]), compact_groups[4]
    if len(compact_groups) == 4 and all(len(g) == 4 for g in compact_groups):
        return "".join(compact_groups), None

    # Check two digit clusters: long card (>=12) + short pin (4-8)
    long_nums = [g for g in compact_groups if len(g) >= 12]
    short_nums = [g for g in compact_groups if 4 <= len(g) <= 8]
    if long_nums and short_nums:
        return long_nums[0], short_nums[0]
    if long_nums:
        return long_nums[0], None

    all_digits = re.sub(r"\D", "", text)
    if len(all_digits) >= 12:
        return all_digits, None
    if 4 <= len(all_digits) <= 8:
        return None, all_digits
    return None, None


async def create_ad_booking(
    *,
    user_id: int,
    username: Optional[str],
    first_name: str,
    package_type: str,
    target_bots: list[str],
    total_users_snapshot: int,
    amount_inr: int,
    scheduled_start_utc: datetime,
    source_bot_token: str,
    ad_chat_id: int,
    ad_message_id: int,
    ad_payload: dict[str, Any],
    gift_card_number: str,
    gift_card_pin: str,
    duration_hours: int = AD_SLOT_DURATION_HOURS,
    now_utc: Optional[datetime] = None,
) -> tuple[bool, str, Optional[dict[str, Any]]]:
    """Atomically validate slot availability and persist a new pending ad booking."""
    await _ensure_ready()
    ref_now = now_utc or _now_utc()
    start_utc = scheduled_start_utc.astimezone(timezone.utc)
    end_utc = start_utc + timedelta(hours=int(duration_hours))

    async with _write_lock:
        db = await _open_db()
        try:
            intervals = await _fetch_conflicting_intervals_unlocked(db, target_bots, ref_now)
            hit = _intervals_overlap_window(intervals, start_utc, duration_hours=duration_hours)
            if hit is not None:
                b_start, b_end, _ = hit
                return (
                    False,
                    f"Slot overlaps an existing booking ({format_ist(b_start)} → {format_ist(b_end)}). "
                    f"Please choose a time from {format_ist(b_end)} onwards.",
                    None,
                )

            ist_now = ref_now.astimezone(_IST)
            booking_id = f"AD{ist_now.strftime('%d%m')}_{random.randint(1000, 9999)}"
            clean_uname = f"@{str(username).strip().lstrip('@')}" if username and str(username).strip() else None

            await db.execute(
                """
                INSERT INTO ad_bookings (
                    booking_id, user_id, username, first_name, package_type,
                    target_bots_json, total_users_snapshot, amount_inr,
                    scheduled_start_utc, scheduled_end_utc, source_bot_token,
                    ad_chat_id, ad_message_id, ad_payload_json,
                    gift_card_number, gift_card_pin, status, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending_approval', ?)
                """,
                (
                    booking_id,
                    int(user_id),
                    clean_uname,
                    str(first_name or ""),
                    str(package_type or "combo"),
                    json.dumps(list(target_bots)),
                    int(total_users_snapshot),
                    int(amount_inr),
                    _to_iso(start_utc),
                    _to_iso(end_utc),
                    str(source_bot_token or ""),
                    int(ad_chat_id),
                    int(ad_message_id),
                    json.dumps(ad_payload or {}, ensure_ascii=False),
                    str(gift_card_number).strip(),
                    str(gift_card_pin).strip(),
                    _to_iso(ref_now),
                ),
            )
            await db.commit()
            db.row_factory = aiosqlite.Row
            async with db.execute("SELECT * FROM ad_bookings WHERE booking_id = ?", (booking_id,)) as cur:
                row = await cur.fetchone()
            return True, "Booking created", _decode_booking_row(dict(row))
        finally:
            await db.close()


async def get_ad_booking(booking_id: str) -> Optional[dict[str, Any]]:
    await _ensure_ready()
    db = await _open_db()
    try:
        db.row_factory = aiosqlite.Row
        async with db.execute("SELECT * FROM ad_bookings WHERE booking_id = ?", (booking_id,)) as cur:
            row = await cur.fetchone()
            return _decode_booking_row(dict(row)) if row else None
    finally:
        await db.close()


async def get_user_ad_bookings(user_id: int, limit: int = 10) -> list[dict[str, Any]]:
    await _ensure_ready()
    db = await _open_db()
    try:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT * FROM ad_bookings WHERE user_id = ? ORDER BY created_at DESC LIMIT ?",
            (int(user_id), int(limit)),
        ) as cur:
            return [_decode_booking_row(dict(r)) for r in await cur.fetchall()]
    finally:
        await db.close()


async def get_pending_and_upcoming_bookings(limit: int = 20) -> list[dict[str, Any]]:
    await _ensure_ready()
    placeholders = ",".join("?" for _ in ACTIVE_SLOT_STATUSES)
    db = await _open_db()
    try:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            f"""
            SELECT * FROM ad_bookings
            WHERE status IN ({placeholders})
            ORDER BY
                CASE status
                    WHEN 'pending_approval' THEN 0
                    WHEN 'approved' THEN 1
                    WHEN 'broadcasting' THEN 2
                    WHEN 'live' THEN 3
                    ELSE 4
                END,
                scheduled_start_utc ASC
            LIMIT ?
            """,
            (*ACTIVE_SLOT_STATUSES, int(limit)),
        ) as cur:
            return [_decode_booking_row(dict(r)) for r in await cur.fetchall()]
    finally:
        await db.close()


async def set_ad_booking_admin_message(booking_id: str, admin_chat_id: int, admin_message_id: int) -> None:
    await _ensure_ready()
    async with _write_lock:
        db = await _open_db()
        try:
            await db.execute(
                "UPDATE ad_bookings SET admin_chat_id = ?, admin_message_id = ? WHERE booking_id = ?",
                (int(admin_chat_id), int(admin_message_id), booking_id),
            )
            await db.commit()
        finally:
            await db.close()


async def approve_ad_booking(
    booking_id: str,
    now_utc: Optional[datetime] = None,
) -> tuple[bool, str, Optional[dict[str, Any]]]:
    """Atomically approve a pending booking so the scheduler sends it at its scheduled time."""
    await _ensure_ready()
    ref_now = now_utc or _now_utc()
    async with _write_lock:
        db = await _open_db()
        try:
            db.row_factory = aiosqlite.Row
            async with db.execute("SELECT * FROM ad_bookings WHERE booking_id = ?", (booking_id,)) as cur:
                row = await cur.fetchone()
            if not row:
                return False, "Booking not found.", None
            rec = _decode_booking_row(dict(row))
            if rec["status"] != "pending_approval":
                return False, f"Booking is already '{rec['status']}'.", rec

            await db.execute(
                "UPDATE ad_bookings SET status = 'approved', approved_at = ? WHERE booking_id = ? AND status = 'pending_approval'",
                (_to_iso(ref_now), booking_id),
            )
            await db.commit()
            rec["status"] = "approved"
            rec["approved_at"] = _to_iso(ref_now)
            return True, "Approved", rec
        finally:
            await db.close()


async def reject_ad_booking(
    booking_id: str,
    reason: str = "",
) -> tuple[bool, str, Optional[dict[str, Any]]]:
    """Atomically reject a pending booking, immediately freeing its time slot."""
    await _ensure_ready()
    async with _write_lock:
        db = await _open_db()
        try:
            db.row_factory = aiosqlite.Row
            async with db.execute("SELECT * FROM ad_bookings WHERE booking_id = ?", (booking_id,)) as cur:
                row = await cur.fetchone()
            if not row:
                return False, "Booking not found.", None
            rec = _decode_booking_row(dict(row))
            if rec["status"] != "pending_approval":
                return False, f"Booking is already '{rec['status']}'.", rec

            await db.execute(
                "UPDATE ad_bookings SET status = 'rejected', error_msg = ? WHERE booking_id = ? AND status = 'pending_approval'",
                (str(reason or "Rejected by admin")[:300], booking_id),
            )
            await db.commit()
            rec["status"] = "rejected"
            return True, "Rejected", rec
        finally:
            await db.close()


async def claim_due_approved_bookings(now_utc: Optional[datetime] = None) -> list[dict[str, Any]]:
    """Atomically claim all approved bookings whose scheduled_start_utc <= now_utc."""
    await _ensure_ready()
    now_iso = _to_iso(now_utc or _now_utc())
    claimed: list[dict[str, Any]] = []
    async with _write_lock:
        db = await _open_db()
        try:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                """
                SELECT * FROM ad_bookings
                WHERE status = 'approved' AND scheduled_start_utc <= ?
                ORDER BY scheduled_start_utc ASC
                """,
                (now_iso,),
            ) as cur:
                rows = [dict(r) for r in await cur.fetchall()]
            for r in rows:
                bid = r["booking_id"]
                await db.execute(
                    "UPDATE ad_bookings SET status = 'broadcasting' WHERE booking_id = ? AND status = 'approved'",
                    (bid,),
                )
                rec = _decode_booking_row(r)
                rec["status"] = "broadcasting"
                claimed.append(rec)
            if rows:
                await db.commit()
        finally:
            await db.close()
    return claimed


async def mark_ad_booking_live(
    booking_id: str,
    bc_id: str,
    delete_at_utc: datetime,
    sent_at_utc: Optional[datetime] = None,
) -> None:
    await _ensure_ready()
    sent = sent_at_utc or _now_utc()
    async with _write_lock:
        db = await _open_db()
        try:
            await db.execute(
                """
                UPDATE ad_bookings
                SET status = 'live', bc_id = ?, sent_at = ?, scheduled_end_utc = ?
                WHERE booking_id = ?
                """,
                (bc_id, _to_iso(sent), _to_iso(delete_at_utc), booking_id),
            )
            await db.commit()
        finally:
            await db.close()


async def mark_ad_booking_completed(booking_id: str) -> None:
    await _ensure_ready()
    async with _write_lock:
        db = await _open_db()
        try:
            await db.execute(
                "UPDATE ad_bookings SET status = 'completed', completed_at = ? WHERE booking_id = ?",
                (_to_iso(_now_utc()), booking_id),
            )
            await db.commit()
        finally:
            await db.close()


async def mark_ad_booking_failed(booking_id: str, error_msg: str) -> None:
    await _ensure_ready()
    async with _write_lock:
        db = await _open_db()
        try:
            await db.execute(
                "UPDATE ad_bookings SET status = 'failed', error_msg = ? WHERE booking_id = ?",
                (str(error_msg or "")[:500], booking_id),
            )
            await db.commit()
        finally:
            await db.close()
