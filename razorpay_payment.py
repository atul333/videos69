"""
razorpay_payment.py — Multi-Plan Razorpay Payment + Auto Premium
-----------------------------------------------------------------
Flow:
  1. Video limit hit → message shows plan buttons
  2. User taps plan → bot creates Razorpay payment link → sends QR photo
  3. User pays → Razorpay fires webhook
  4. Webhook: verify sig → delete QR → grant premium (shared DB) →
              send user "Premium Activated!" → send admin notification
"""

import os, json, hmac, hashlib, base64, aiosqlite
import logging
from datetime import datetime, timezone, timedelta
from urllib.parse import quote
from typing import Optional

import aiohttp
from aiohttp import web

from dotenv import load_dotenv
load_dotenv()  # MUST be here: this module is imported before main bot calls load_dotenv()

# ── Config from .env ──────────────────────────────────────────────────────────
RZP_KEY_ID         = os.getenv("RAZORPAY_KEY_ID", "")
RZP_KEY_SECRET     = os.getenv("RAZORPAY_KEY_SECRET", "")
RZP_WEBHOOK_SECRET = os.getenv("RAZORPAY_WEBHOOK_SECRET", "")
WEBHOOK_PORT       = int(os.getenv("WEBHOOK_PORT", "8080"))
def _get_payments_db_path() -> str:
    path = os.getenv("PAYMENTS_DB", "")
    if path:
        return path
    try:
        from premium_sync import SHARED_DB_PATH
        if SHARED_DB_PATH:
            return SHARED_DB_PATH
    except Exception:
        pass
    shared = os.getenv("SHARED_PREMIUM_DB", "")
    if shared:
        parent = os.path.dirname(shared)
        if not parent or os.path.exists(parent):
            return shared
    if os.path.exists("/home/ubuntu"):
        return "/home/ubuntu/premium_shared.db"
    return os.path.join(os.getcwd(), "premium_shared.db")

SHARED_DB_PATH     = _get_payments_db_path()

logger = logging.getLogger("razorpay")
logger.info("[RZP] KEY_ID=%s  SECRET=%s",
            'SET' if RZP_KEY_ID else 'MISSING',
            'SET' if RZP_KEY_SECRET else 'MISSING')

# In-memory dedup: prevents duplicate notifications when Razorpay fires
# multiple webhook events (payment.authorized + qr_code.credited, etc.) simultaneously
_processed_payments: set = set()

# Legacy single-plan env vars kept for /buy command fallback
RZP_AMOUNT = int(os.getenv("RZP_PREMIUM_AMOUNT", "4900"))
RZP_HOURS  = int(os.getenv("RZP_PREMIUM_HOURS",  "720"))

# ── Plans catalogue ───────────────────────────────────────────────────────────
# Unicode U+0336 = COMBINING LONG STROKE OVERLAY (strikethrough on prev char)
# key → (button_label, hours, amount_paise, plan_name, rzp_description)
PLANS: dict[str, tuple] = {
    "lifetime":         ("🚨💎 Lifetime — ₹4̶9̶5̶ ₹99 — 80% OFF 🔥", 87600, 9900, "Lifetime Premium", "Videos Bot — Lifetime Unlimited"),
    "1d":               ("⚡🎬 1 Day — ₹5",  24,   500,  "1 Day Premium",    "Videos Bot — 1 Day Unlimited"),
    "5d":               ("🔥⭐ 5 Days — ₹2̶5̶ ₹12 — 52% OFF", 120,  1200,  "5 Day Premium",    "Videos Bot — 5 Days Unlimited"),
    "15d":              ("💥💰 15 Days — ₹7̶5̶ ₹25 — 67% OFF", 360, 2500, "15 Day Premium", "Videos Bot — 15 Days Unlimited"),
    "30d":              ("🏆👑 30 Days — ₹1̶5̶0̶ ₹39 — 74% OFF", 720, 3900, "30 Day Premium", "Videos Bot — 30 Days Unlimited"),
    # ── Hidden loyalty plan — ₹49 for returning buyers via upsell button only ──
    # NOT shown in normal plan keyboards. Only reachable via the upsell button.
    "lifetime_loyalty": ("🚨💎 Lifetime — ₹4̶9̶5̶ ₹49 [90% OFF — Special Offer]", 87600, 4900, "Lifetime Premium", "Videos Bot — Lifetime Unlimited"),
}




RZP_PL_URL    = "https://api.razorpay.com/v1/payment_links"
RZP_QR_URL    = "https://api.razorpay.com/v1/payments/qr_codes"  # NOTE: underscore, not hyphen!

# ── Helpers ───────────────────────────────────────────────────────────────────
def _norm_token(tok: Optional[str]) -> str:
    if not tok:
        return ""
    t = str(tok).strip()
    if t.startswith("bot"):
        t = t[3:]
    return t

def _get_current_bot_token() -> str:
    if _tg_app and hasattr(_tg_app, 'bot') and _tg_app.bot:
        return _tg_app.bot.token or ""
    return os.getenv("BOT_TOKEN", "")

def _get_current_bot_username() -> str:
    if _bot_username:
        return _bot_username
    return os.getenv("BOT_USERNAME", "")

def _get_webhook_port() -> int:
    try:
        return int(os.getenv("WEBHOOK_PORT", str(WEBHOOK_PORT)))
    except Exception:
        return WEBHOOK_PORT

def _rzp_auth() -> str:
    return "Basic " + base64.b64encode(f"{RZP_KEY_ID}:{RZP_KEY_SECRET}".encode()).decode()

def _now_utc() -> datetime:
    return datetime.now(timezone.utc)

# ── DB schema ─────────────────────────────────────────────────────────────────
_DDL = """
CREATE TABLE IF NOT EXISTS rzp_payments (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id         INTEGER NOT NULL,
    chat_id         INTEGER,
    qr_message_id   INTEGER,
    payment_link_id TEXT    NOT NULL UNIQUE,
    payment_id      TEXT,
    plan_key        TEXT    NOT NULL DEFAULT '?',
    plan_name       TEXT    NOT NULL DEFAULT 'Premium',
    amount_paise    INTEGER NOT NULL,
    premium_hours   INTEGER NOT NULL,
    status          TEXT    NOT NULL DEFAULT 'created',
    created_at      TEXT    NOT NULL DEFAULT (datetime('now')),
    paid_at         TEXT
);
CREATE INDEX IF NOT EXISTS idx_rzp_user ON rzp_payments(user_id);
"""
# New columns added after initial release — migrated safely
_NEW_COLS = [
    ("chat_id",          "INTEGER"),
    ("qr_message_id",    "INTEGER"),
    ("limit_message_id", "INTEGER"),
    ("plan_key",         "TEXT NOT NULL DEFAULT '?'"),
    ("plan_name",        "TEXT NOT NULL DEFAULT 'Premium'"),
    ("bot_token",        "TEXT"),
    ("admin_id",         "INTEGER"),
]

async def _ensure_payments_table():
    db_path = _get_payments_db_path()
    try:
        db = await aiosqlite.connect(db_path)
        await db.execute("PRAGMA journal_mode=WAL")
        for stmt in _DDL.split(";"):
            s = stmt.strip()
            if s:
                await db.execute(s)
        for col, defn in _NEW_COLS:
            try:
                await db.execute(f"ALTER TABLE rzp_payments ADD COLUMN {col} {defn}")
            except Exception:
                pass  # already exists
        try:
            await db.execute("CREATE INDEX IF NOT EXISTS idx_rzp_bot_token ON rzp_payments(bot_token)")
            await db.execute("CREATE INDEX IF NOT EXISTS idx_rzp_link_id ON rzp_payments(payment_link_id)")
        except Exception:
            pass
        await db.commit()
        await db.close()
        print(f"✅ [RZP] payments table ready ({db_path})")
    except Exception as e:
        print(f"⚠️ [RZP] payments table init error: {e}")

async def _record_created(user_id, chat_id, pl_id, plan_key, plan_name, amount_paise, hours, bot_token=None, admin_id=None):
    db_path = _get_payments_db_path()
    norm_tk = _norm_token(bot_token or _get_current_bot_token())
    try:
        db = await aiosqlite.connect(db_path)
        await db.execute("PRAGMA journal_mode=WAL")
        await db.execute(
            "INSERT OR IGNORE INTO rzp_payments "
            "(user_id,chat_id,payment_link_id,plan_key,plan_name,amount_paise,premium_hours,status,bot_token,admin_id) "
            "VALUES (?,?,?,?,?,?,?,'created',?,?)",
            (user_id, chat_id, pl_id, plan_key, plan_name, amount_paise, hours, norm_tk, admin_id)
        )
        await db.commit()
        await db.close()
    except Exception as e:
        print(f"⚠️ [RZP] record_created: {e}")

async def store_qr_message_id(pl_id: str, qr_msg_id: int):
    """Call after sending the QR photo to store the message_id for later deletion."""
    db_path = _get_payments_db_path()
    try:
        db = await aiosqlite.connect(db_path)
        await db.execute("PRAGMA journal_mode=WAL")
        await db.execute(
            "UPDATE rzp_payments SET qr_message_id=? WHERE payment_link_id=?",
            (qr_msg_id, pl_id)
        )
        await db.commit()
        await db.close()
    except Exception as e:
        print(f"⚠️ [RZP] store_qr_msg_id: {e}")

async def store_limit_message_id(pl_id: str, limit_msg_id: int):
    """Store the 'Video Limit Reached!' message_id so it can be deleted after payment."""
    db_path = _get_payments_db_path()
    try:
        db = await aiosqlite.connect(db_path)
        await db.execute("PRAGMA journal_mode=WAL")
        await db.execute(
            "UPDATE rzp_payments SET limit_message_id=? WHERE payment_link_id=?",
            (limit_msg_id, pl_id)
        )
        await db.commit()
        await db.close()
    except Exception as e:
        print(f"⚠️ [RZP] store_limit_msg_id: {e}")

async def _get_record(pl_id: str = None, payment_id: str = None, bot_token: str = None) -> Optional[dict]:
    """Get payment record strictly filtered by this bot's token to guarantee isolation.
    CRITICAL: Never matches on empty strings ('') to prevent cross-bot false positives."""
    clean_pl = str(pl_id).strip() if pl_id and str(pl_id).strip() not in ("", "None", "null") else None
    clean_pay = str(payment_id).strip() if payment_id and str(payment_id).strip() not in ("", "None", "null") else None

    # If neither identifier is provided, abort lookup immediately
    if not clean_pl and not clean_pay:
        return None

    db_path = _get_payments_db_path()
    norm_tk = _norm_token(bot_token or _get_current_bot_token())
    try:
        db = await aiosqlite.connect(db_path)
        db.row_factory = aiosqlite.Row

        conditions = []
        params = []

        if clean_pl and clean_pay:
            conditions.append("(payment_link_id=? OR payment_id=?)")
            params.extend([clean_pl, clean_pay])
        elif clean_pl:
            conditions.append("payment_link_id=?")
            params.append(clean_pl)
        elif clean_pay:
            conditions.append("payment_id=?")
            params.append(clean_pay)

        if norm_tk:
            conditions.append("(bot_token=? OR bot_token=?)")
            params.extend([norm_tk, f"bot{norm_tk}"])

        where_sql = " AND ".join(conditions)
        query = (
            f"SELECT user_id,chat_id,qr_message_id,limit_message_id,plan_key,plan_name,"
            f"payment_link_id,amount_paise,premium_hours,status,bot_token,admin_id "
            f"FROM rzp_payments WHERE {where_sql} ORDER BY id DESC LIMIT 1"
        )

        async with db.execute(query, tuple(params)) as cur:
            row = await cur.fetchone()
        await db.close()
        return dict(row) if row else None
    except Exception as e:
        logger.error(f"[RZP] get_record error: {e}")
        return None

import asyncio

async def _poll_qr_payment(qr_id: str, user_id_s: str, plan_key: str, plan_name: str, amount_paise: int, session: aiohttp.ClientSession, bot_token: str = None, admin_id: int = None):
    """Poll Razorpay API every 5 seconds for up to 5 minutes to detect payment instantly."""
    key_id = os.getenv("RAZORPAY_KEY_ID", "") or RZP_KEY_ID
    key_secret = os.getenv("RAZORPAY_KEY_SECRET", "") or RZP_KEY_SECRET
    if not key_id or not key_secret:
        return
        
    auth_header = "Basic " + base64.b64encode(f"{key_id}:{key_secret}".encode()).decode()
    url = f"https://api.razorpay.com/v1/payments/qr_codes/{qr_id}/payments"
    
    # Poll for 5 minutes (60 iterations * 5 seconds)
    for _ in range(60):
        await asyncio.sleep(5)
        try:
            async with session.get(
                url, 
                headers={"Authorization": auth_header},
                timeout=aiohttp.ClientTimeout(total=10)
            ) as resp:
                if resp.status == 200:
                    data = await resp.json()
                    if data.get("count", 0) > 0:
                        items = data.get("items", [])
                        for pay_entity in items:
                            if pay_entity.get("status") in ("authorized", "captured"):
                                payment_id = pay_entity.get("id", "")
                                contact = pay_entity.get("contact")
                                email_ = pay_entity.get("email")
                                ts = pay_entity.get("created_at")
                                paid_at_str = _ts_to_str(ts)
                                logger.info(f"[RZP] Polling detected payment {payment_id} for QR {qr_id}!")
                                await _handle_success(
                                    qr_id, payment_id, user_id_s, "poll.detected", 
                                    amount_paise, contact, email_, paid_at_str, plan_key, plan_name, bot_token, admin_id
                                )
                                return # Stop polling once handled!
        except asyncio.CancelledError:
            break
        except Exception as e:
            pass

async def _record_paid(pl_id: str, payment_id: str, bot_token: str = None):
    clean_pl = str(pl_id).strip() if pl_id and str(pl_id).strip() not in ("", "None", "null") else None
    clean_pay = str(payment_id).strip() if payment_id and str(payment_id).strip() not in ("", "None", "null") else None
    if not clean_pl and not clean_pay:
        return

    db_path = _get_payments_db_path()
    norm_tk = _norm_token(bot_token or _get_current_bot_token())
    try:
        db = await aiosqlite.connect(db_path)
        await db.execute("PRAGMA journal_mode=WAL")
        if clean_pl:
            if norm_tk:
                await db.execute(
                    "UPDATE rzp_payments SET status='paid',payment_id=?,paid_at=datetime('now') "
                    "WHERE payment_link_id=? AND (bot_token=? OR bot_token=?)",
                    (clean_pay or "", clean_pl, norm_tk, f"bot{norm_tk}")
                )
            else:
                await db.execute(
                    "UPDATE rzp_payments SET status='paid',payment_id=?,paid_at=datetime('now') "
                    "WHERE payment_link_id=?", (clean_pay or "", clean_pl)
                )
        elif clean_pay:
            if norm_tk:
                await db.execute(
                    "UPDATE rzp_payments SET status='paid',paid_at=datetime('now') "
                    "WHERE payment_id=? AND (bot_token=? OR bot_token=?)",
                    (clean_pay, norm_tk, f"bot{norm_tk}")
                )
            else:
                await db.execute(
                    "UPDATE rzp_payments SET status='paid',paid_at=datetime('now') "
                    "WHERE payment_id=?", (clean_pay,)
                )
        await db.commit()
        await db.close()
    except Exception as e:
        logger.error(f"[RZP] record_paid error: {e}")

# ── Create payment link ───────────────────────────────────────────────────────
async def create_qr_code_for_plan(
    user_id: int, chat_id: int, first_name: str,
    plan_key: str, session: aiohttp.ClientSession,
) -> tuple[Optional[str], Optional[str], Optional[str]]:
    """
    Create a Razorpay QR Code for the given plan using /v1/payments/qr-codes.
    Returns (qr_image_url, qr_id, pl_id_for_db) or (None, None, None) on error.
    The qr_image_url is served directly by Razorpay — no external image service needed.
    """
    # Read keys at call-time (not import-time) — ensures load_dotenv() has already run
    key_id     = os.getenv("RAZORPAY_KEY_ID", "") or RZP_KEY_ID
    key_secret = os.getenv("RAZORPAY_KEY_SECRET", "") or RZP_KEY_SECRET
    if not key_id or not key_secret:
        logger.error("[RZP] API keys not set! Check RAZORPAY_KEY_ID and RAZORPAY_KEY_SECRET in .env")
        return None, None, None
    plan = PLANS.get(plan_key)
    if not plan:
        return None, None, None
    _, hours, amount_paise, plan_name, description = plan
    import time as _t
    close_by = int(_t.time()) + 86400  # QR expires in 24 hours (required field for single_use)
    logger.info(f"[RZP] Calling QR API: POST {RZP_QR_URL} | plan={plan_key} amount={amount_paise}p uid={user_id}")
    try:
        curr_token = _get_current_bot_token()
        curr_username = _get_current_bot_username()
        curr_port = str(_get_webhook_port())
        curr_admin_id = str(os.getenv("ADMIN_USER_ID", "0"))

        qr_name = f"VideosBot [{curr_port}] — {plan_name}"
        qr_desc = f"{description} [{curr_port}]"

        async with session.post(
            RZP_QR_URL,   # https://api.razorpay.com/v1/payments/qr-codes
            json={
                "type":           "upi_qr",
                "name":           qr_name,
                "usage":          "single_use",
                "fixed_amount":   True,             # bool True (Razorpay accepts both True/1)
                "payment_amount": amount_paise,
                "description":    qr_desc,
                "close_by":       close_by,          # Required for single_use
                "notes": {
                    "user_id":      str(user_id),
                    "chat_id":      str(chat_id),
                    "first_name":   str(first_name or ""),
                    "plan_key":     str(plan_key),
                    "plan_name":    str(plan_name),
                    "bot_token":    curr_token,
                    "bot_id":       curr_token.split(":")[0] if ":" in curr_token else "",
                    "bot_username": curr_username,
                    "webhook_port": curr_port,
                    "bot_name":     "Videos69",
                    "admin_id":     curr_admin_id,
                },
            },
            headers={"Authorization": "Basic " + base64.b64encode(f"{key_id}:{key_secret}".encode()).decode(),
                     "Content-Type": "application/json"},
            timeout=aiohttp.ClientTimeout(total=20),
        ) as resp:
            data = await resp.json(content_type=None)
        if resp.status not in (200, 201):
            logger.error(
                f"[RZP] QR code creation FAILED — HTTP {resp.status}\n"
                f"  Request: plan={plan_key} uid={user_id} amount={amount_paise}p\n"
                f"  Razorpay response: {json.dumps(data, ensure_ascii=False)}"
            )
            return None, None, None
        qr_id     = data.get("id", "")
        image_url = data.get("image_url", "")
        if not qr_id or not image_url:
            logger.error(f"[RZP] Missing id/image_url in QR response: {data}")
            return None, None, None
        
        admin_id = int(curr_admin_id) if curr_admin_id.isdigit() else 0
        await _record_created(user_id, chat_id, qr_id, plan_key, plan_name, amount_paise, hours, curr_token, admin_id)
        logger.info(f"[RZP] QR code created uid={user_id} plan={plan_name} id={qr_id} port={curr_port}")
        
        # Start background polling to grant premium instantly
        asyncio.create_task(_poll_qr_payment(qr_id, str(user_id), plan_key, plan_name, amount_paise, session, curr_token, admin_id))
        
        # Download the QR image from Razorpay CDN
        try:
            async with session.get(image_url, timeout=aiohttp.ClientTimeout(total=10)) as img_resp:
                if img_resp.status == 200:
                    img_bytes = await img_resp.read()
                    # Crop tightly to show only the QR code (remove Razorpay branding/merchant name)
                    try:
                        from PIL import Image as PILImage
                        import io as _io
                        img = PILImage.open(_io.BytesIO(img_bytes))
                        w, h = img.size
                        # QR code is centered, ~78% width, starts ~32% from top
                        qr_size = int(w * 0.78)
                        left    = (w - qr_size) // 2
                        top     = int(h * 0.32)
                        pad     = int(w * 0.04)
                        box     = (max(0, left - pad), max(0, top - pad),
                                   min(w, left + qr_size + pad), min(h, top + qr_size + pad))
                        cropped = img.crop(box)
                        out     = _io.BytesIO()
                        cropped.save(out, format="PNG")
                        img_bytes = out.getvalue()
                        logger.info(f"[RZP] QR cropped to {box}")
                    except Exception as crop_err:
                        logger.warning(f"[RZP] Crop failed (using original): {crop_err}")
                    return img_bytes, qr_id, qr_id
                else:
                    logger.warning(f"[RZP] Image download failed HTTP {img_resp.status} — using URL")
                    return image_url, qr_id, qr_id
        except Exception as dl_err:
            logger.warning(f"[RZP] Image download error ({dl_err}) — using URL")
            return image_url, qr_id, qr_id
    except Exception as e:
        logger.exception(f"[RZP] create_qr_code exception for uid={user_id} plan={plan_key}: {e}")
        return None, None, None


# Legacy wrapper kept for /buy command
async def create_payment_link_for_plan(
    user_id: int, chat_id: int, first_name: str,
    plan_key: str, session: aiohttp.ClientSession,
) -> tuple[Optional[str], Optional[str], Optional[str]]:
    """Delegates to create_qr_code_for_plan (Razorpay QR Codes API)."""
    image_url, qr_id, pl_id = await create_qr_code_for_plan(
        user_id, chat_id, first_name, plan_key, session
    )
    return image_url, image_url, pl_id   # (payment_url=image, qr_url=image, pl_id)


async def create_payment_link(user_id, first_name, session):
    """Legacy /buy — creates 1-day QR."""
    url, _, _ = await create_qr_code_for_plan(user_id, user_id, first_name, "1d", session)
    return url, url


# ── Webhook signature ──────────────────────────────────────────────────────────
def _verify_sig(body: bytes, sig: str) -> bool:
    secret = os.getenv("RAZORPAY_WEBHOOK_SECRET", "") or RZP_WEBHOOK_SECRET
    if not secret or secret == "your_webhook_secret_here":
        logger.warning("[RZP] Webhook secret not set \u2014 skipping sig check")
        return True
    expected = hmac.new(secret.encode(), body, __import__('hashlib').sha256).hexdigest()
    if not hmac.compare_digest(expected, sig):
        logger.error(f"[RZP] Signature mismatch. Expected: {expected}, Got: {sig}")
        return False
    return True

# ── Globals injected at startup ───────────────────────────────────────────────
_tg_app       = None
_admin_uid: Optional[int] = None
_bot_username: str = "bot"

# ── Routing Filter (Strict Bot Isolation) ────────────────────────────────────
async def _is_event_for_this_bot(
    notes: dict,
    pl_id: str,
    payment_id: str = None,
    session: aiohttp.ClientSession = None,
    description: str = "",
    event_name: str = "",
    entity_name: str = ""
) -> bool:
    """
    Determine if an incoming webhook event belongs to THIS bot instance.
    Since Bot 1 and Bot 2 share the same Razorpay account credentials, Razorpay broadcasts
    every webhook event to all webhook endpoints configured in the dashboard.

    This function strictly validates ownership:
    0. Checks explicit port / bot tags embedded in QR entity name or description (e.g. 'VideosBot [8080]' vs '[5000]').
    1. Checks explicit bot identification in payload notes (bot_token, bot_id, bot_username, webhook_port).
       - If ANY identifier belongs to ANOTHER bot -> Returns False immediately.
       - If ANY identifier belongs to THIS bot -> Returns True immediately.
    2. Checks payment description: All Videos69 bot plans start with 'Videos Bot'.
       - If description belongs to a different product (e.g. 'Private Channel Access') -> Returns False immediately.
    3. Checks if pl_id or payment_id exists in THIS bot's payment database under THIS bot's token.
       - If found -> Returns True.
    4. If notes were empty in the webhook payload, queries Razorpay API directly for payment_id
       to check if its notes or qr_code_id belong to this bot.
    5. DEFAULT: False (deny by default).
    """
    my_token = _norm_token(_get_current_bot_token())
    my_bot_id = my_token.split(":")[0] if ":" in my_token else ""
    my_username = _get_current_bot_username().strip().lower().lstrip('@')
    my_port = str(_get_webhook_port()).strip()

    # 0. Check explicit port tag in entity name or description
    combined_tag = f"{entity_name} {description}".lower()
    if "5000" in combined_tag or "channel access" in combined_tag:
        logger.debug(f"[RZP] Webhook ignored: tagged for port 5000 ('{entity_name}' '{description}')")
        return False
    if "8080" in combined_tag and my_port == "8080":
        logger.info(f"[RZP] Webhook matched: explicitly tagged for port 8080 ('{entity_name}')")
        return True

    clean_notes = {str(k).strip().lower(): str(v).strip() for k, v in (notes or {}).items()}

    target_token = _norm_token(clean_notes.get("bot_token") or clean_notes.get("token"))
    target_bot_id = str(clean_notes.get("bot_id") or "").strip()
    target_username = str(clean_notes.get("bot_username") or clean_notes.get("username") or "").strip().lower().lstrip('@')
    target_port = str(clean_notes.get("webhook_port") or clean_notes.get("port") or "").strip()

    # 1. Check explicit bot identifiers in payload notes
    if target_token and my_token:
        if target_token != my_token:
            logger.debug(f"[RZP] Webhook ignored: bot_token mismatch (target={target_token[:10]}... vs current={my_token[:10]}...)")
            return False
        return True

    if target_bot_id and my_bot_id:
        if target_bot_id != my_bot_id:
            logger.debug(f"[RZP] Webhook ignored: bot_id mismatch (target={target_bot_id} vs current={my_bot_id})")
            return False
        return True

    if target_username and my_username:
        if target_username != my_username:
            logger.debug(f"[RZP] Webhook ignored: bot_username mismatch (target=@{target_username} vs current=@{my_username})")
            return False
        return True

    if target_port and my_port:
        if target_port != my_port:
            logger.debug(f"[RZP] Webhook ignored: webhook_port mismatch (target={target_port} vs current={my_port})")
            return False
        return True

    # 2. Check payment description (e.g. 'Videos Bot — 1 Day Unlimited')
    # If the payment was created by another bot with a different description, reject immediately!
    desc_clean = (description or "").strip().lower()
    if desc_clean:
        if not desc_clean.startswith("videos bot"):
            logger.debug(f"[RZP] Webhook ignored: description '{description}' does not belong to Videos Bot")
            return False

    # 3. Check database record created by this bot
    clean_pl = str(pl_id).strip() if pl_id and str(pl_id).strip() not in ("", "None", "null") else None
    clean_pay = str(payment_id).strip() if payment_id and str(payment_id).strip() not in ("", "None", "null") else None

    if clean_pl or clean_pay:
        record = await _get_record(clean_pl, clean_pay, bot_token=my_token)
        if record:
            db_token = _norm_token(record.get("bot_token"))
            if db_token and my_token and db_token != my_token:
                logger.debug(f"[RZP] Webhook ignored: DB record bot_token mismatch")
                return False
            logger.info(f"[RZP] Webhook matched: DB record found created by this bot (pl_id={clean_pl})")
            return True

    # 4. If notes were empty in payload (common in UPI QR payments), query Razorpay API for payment details
    key_id = os.getenv("RAZORPAY_KEY_ID", "") or RZP_KEY_ID
    key_secret = os.getenv("RAZORPAY_KEY_SECRET", "") or RZP_KEY_SECRET
    if clean_pay and key_id and key_secret and session:
        try:
            auth_header = "Basic " + base64.b64encode(f"{key_id}:{key_secret}".encode()).decode()
            url = f"https://api.razorpay.com/v1/payments/{clean_pay}"
            async with session.get(url, headers={"Authorization": auth_header}, timeout=aiohttp.ClientTimeout(total=5)) as resp:
                if resp.status == 200:
                    pay_data = await resp.json()
                    f_desc = (pay_data.get("description") or "").strip().lower()
                    if f_desc and not f_desc.startswith("videos bot"):
                        logger.debug(f"[RZP] Webhook ignored via API check: description '{f_desc}' is not Videos Bot")
                        return False

                    f_notes = {str(k).strip().lower(): str(v).strip() for k, v in (pay_data.get("notes") or {}).items()}
                    f_qr_id = pay_data.get("qr_code_id") or ""

                    f_tok = _norm_token(f_notes.get("bot_token") or f_notes.get("token"))
                    f_bid = str(f_notes.get("bot_id") or "").strip()
                    f_uname = str(f_notes.get("bot_username") or f_notes.get("username") or "").strip().lower().lstrip('@')
                    f_prt = str(f_notes.get("webhook_port") or f_notes.get("port") or "").strip()

                    if f_tok and my_token:
                        return f_tok == my_token
                    if f_bid and my_bot_id:
                        return f_bid == my_bot_id
                    if f_uname and my_username:
                        return f_uname == my_username
                    if f_prt and my_port:
                        return f_prt == my_port

                    if f_qr_id:
                        rec = await _get_record(f_qr_id, None, bot_token=my_token)
                        if rec:
                            logger.info(f"[RZP] Webhook matched via API check: qr_code_id {f_qr_id} in this bot's DB")
                            return True
        except Exception as e:
            logger.warning(f"[RZP] API payment verification check failed: {e}")

    # 5. DENY BY DEFAULT
    logger.debug(
        f"[RZP] Webhook ignored (deny by default): payment pl_id={clean_pl} pay_id={clean_pay} "
        f"does NOT belong to this bot (@{my_username})"
    )
    return False

# ── Webhook handler ────────────────────────────────────────────────────────────
async def _webhook_handler(request: web.Request) -> web.Response:
    body = await request.read()
    sig_header = request.headers.get("X-Razorpay-Signature", "")
    if not sig_header:
        logger.error("[RZP] Missing X-Razorpay-Signature header")
        return web.Response(status=400, text="Missing signature")
        
    if not _verify_sig(body, sig_header):
        return web.Response(status=400, text="Bad signature")
        
    try:
        event = json.loads(body)
    except Exception as e:
        logger.error(f"[RZP] Invalid JSON body: {e}")
        return web.Response(status=400, text="Invalid JSON")

    ev = event.get("event", "")

    # Extract all possible entities from the payload
    pl_entity  = event.get("payload", {}).get("payment_link", {}).get("entity", {})
    pay_entity = event.get("payload", {}).get("payment", {}).get("entity", {})
    qr_entity  = event.get("payload", {}).get("qr_code", {}).get("entity", {})

    description = pay_entity.get("description") or qr_entity.get("description") or pl_entity.get("description") or ""
    entity_name = qr_entity.get("name") or pl_entity.get("name") or pay_entity.get("name") or ""

    # Merge notes (qr_entity takes precedence, then pl_entity, then pay_entity)
    notes = {}
    if isinstance(pay_entity.get("notes"), dict):
        notes.update(pay_entity["notes"])
    if isinstance(pl_entity.get("notes"), dict):
        notes.update(pl_entity["notes"])
    if isinstance(qr_entity.get("notes"), dict):
        notes.update(qr_entity["notes"])

    pl_id = (
        qr_entity.get("id") or
        pl_entity.get("id") or
        pay_entity.get("qr_code_id") or
        notes.get("pl_id") or
        ""
    )
    payment_id = pay_entity.get("id", "")
    amount_paid = pay_entity.get("amount", 0)
    contact     = pay_entity.get("contact")
    email_      = pay_entity.get("email")
    ts          = pay_entity.get("created_at")
    paid_at_str = _ts_to_str(ts)

    if ev in ("payment_link.paid", "payment.authorized", "payment.captured", "qr_code.credited"):
        async with aiohttp.ClientSession() as session:
            is_for_me = await _is_event_for_this_bot(notes, pl_id, payment_id, session, description, ev, entity_name)

        if not is_for_me:
            # Silently drop requests meant for other bots without printing to console
            return web.Response(status=200, text="ignored: event for another bot")

        # Verified: this webhook belongs to THIS bot!
        print(f"📩 [RZP] Webhook received for THIS bot (@{_get_current_bot_username()}): {ev}")

        # Look up record strictly in premium_shared.db for this bot
        my_curr_token = _get_current_bot_token()
        rec = await _get_record(pl_id, payment_id, bot_token=my_curr_token) if (pl_id or payment_id) else None
        if not rec:
            logger.info(
                f"[RZP] Webhook ignored: payment (pl_id={pl_id}, pay_id={payment_id}) "
                f"NOT in premium_shared.db for this bot."
            )
            return web.Response(status=200, text="ignored: not found in premium_shared.db")

        user_id_s = str(rec.get("user_id") or notes.get("user_id") or "")
        plan_key = rec.get("plan_key") or notes.get("plan_key") or "1d"
        plan_name = rec.get("plan_name") or notes.get("plan_name") or "Premium"
        target_bot_token = rec.get("bot_token") or notes.get("bot_token") or my_curr_token
        target_admin_id = rec.get("admin_id") or (int(notes["admin_id"]) if notes.get("admin_id") and str(notes["admin_id"]).isdigit() else None)

        if not user_id_s:
            logger.warning(f"[RZP] Could not resolve user_id for event {ev} (pl_id={pl_id}, pay_id={payment_id})")
            return web.Response(status=200, text="ignored: no user_id found")

        await _handle_success(
            pl_id, payment_id, user_id_s, ev,
            amount_paid, contact, email_, paid_at_str, plan_key, plan_name,
            target_bot_token, target_admin_id
        )

    return web.Response(status=200, text="ok")

def _ts_to_str(ts) -> str:
    if ts:
        try:
            return datetime.fromtimestamp(int(ts), tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
        except Exception:
            pass
    return "Unknown"


async def _handle_success(pl_id, payment_id, user_id_s, event_name,
                           amount_paid, contact, email_, paid_at_str, plan_key, plan_name,
                           target_bot_token=None, target_admin_id=None):
    global _processed_payments
    # Fast in-memory dedup — catches simultaneous duplicate webhook events before DB hit
    dedup_key = payment_id or pl_id
    if dedup_key and dedup_key in _processed_payments:
        logger.info(f"[RZP] In-memory dedup skip: {dedup_key}")
        return
    if dedup_key:
        _processed_payments.add(dedup_key)

    if not user_id_s:
        logger.warning(f"[RZP] No user_id in notes pl_id={pl_id}")
        return
    try:
        user_id = int(user_id_s)
    except ValueError:
        return

    # Look up record in premium_shared.db strictly for THIS bot
    my_token_for_lookup = _norm_token(_get_current_bot_token())
    record = await _get_record(pl_id, payment_id, bot_token=my_token_for_lookup) if (pl_id or payment_id) else None

    # STRICT REQUIREMENT: If order was NOT created by this bot (not in premium_shared.db), ABORT!
    if not record:
        logger.warning(
            f"[RZP] Aborting handle_success: payment (pl_id={pl_id}, pay_id={payment_id}) "
            f"NOT found in premium_shared.db for this bot ({my_token_for_lookup[:10]}...). "
            f"No subscription activated."
        )
        return

    # DB dedup — catches duplicates across bot restarts
    clean_pay = str(payment_id or "").strip()
    if record.get("status") == "paid" and (not clean_pay or record.get("payment_id") == clean_pay):
        logger.info(f"[RZP] DB dedup skip pl_id={pl_id} already marked paid")
        return

    # STEP 1: Store payment_id into premium_shared.db database
    actual_pl_id = record.get("payment_link_id") or pl_id
    await _record_paid(actual_pl_id, clean_pay, bot_token=my_token_for_lookup)

    # STEP 2: BEFORE activating subscription, check whether payment_id is present in premium_shared.db database!
    verified_record = None
    if clean_pay:
        verified_record = await _get_record(payment_id=clean_pay, bot_token=my_token_for_lookup)
    if not verified_record and actual_pl_id:
        verified_record = await _get_record(pl_id=actual_pl_id, bot_token=my_token_for_lookup)

    if not verified_record or verified_record.get("status") != "paid":
        logger.error(
            f"[RZP] Refusing activation: payment_id '{clean_pay}' could not be verified in premium_shared.db! "
            f"Aborting without activating subscription."
        )
        return

    # STEP 3: ONLY IF verified in premium_shared.db, then activate premium subscription for this bot!
    plan_key      = verified_record.get("plan_key")      or plan_key
    plan_name     = verified_record.get("plan_name")     or plan_name
    hours         = verified_record.get("premium_hours") or PLANS.get(plan_key, ("",24))[1]
    chat_id       = verified_record.get("chat_id")       or user_id
    qr_msg_id     = verified_record.get("qr_message_id")
    limit_msg_id  = verified_record.get("limit_message_id")
    amt_paise     = verified_record.get("amount_paise")  or amount_paid
    target_bot_token = verified_record.get("bot_token")  or target_bot_token
    target_admin_id  = verified_record.get("admin_id")   or target_admin_id

    amt_inr  = amt_paise / 100
    is_life  = (hours >= 87600)
    days     = None if is_life else (hours // 24)
    dur_str  = "Lifetime" if is_life else f"{days} day{'s' if days != 1 else ''}"

    actual_token = target_bot_token or (_tg_app.bot.token if _tg_app else None) or _get_current_bot_token()
    if _norm_token(actual_token) != my_token_for_lookup:
        logger.warning(f"[RZP] Skipping handle_success: actual_token does not match this bot")
        return

    # Grant premium scoped strictly to THIS bot in premium_shared.db
    premium_until = None
    try:
        from premium_sync import grant_premium_synced
        premium_until = await grant_premium_synced(user_id, hours=hours, bot_token=actual_token)
        logger.info(f"[RZP] Premium granted uid={user_id} {plan_name} until {premium_until.isoformat()} (bot={_norm_token(actual_token)[:10]}...)")
    except Exception as e:
        logger.error(f"[RZP] grant_premium_synced failed: {e}")
        return

    if not premium_until:
        logger.error(f"[RZP] Failed to calculate premium expiry for uid={user_id}. Aborting without sending message.")
        return

    # STRICT CHECK: If premium is NOT actively verified in premium_shared.db, DO NOT send message to user!
    from premium_sync import is_premium_synced
    is_active = await is_premium_synced(user_id, bot_token=actual_token)
    if not is_active:
        logger.error(
            f"[RZP] Premium verification FAILED for uid={user_id} on bot {actual_token[:10]}... "
            f"Subscription is NOT active. REFUSING to send confirmation message to user!"
        )
        return

    # Directly update THIS bot's local user_states memory & DB
    try:
        import video69_bot as _main_bot
        from user_state_storage import save_user_states
        if hasattr(_main_bot, 'user_states'):
            ustates = _main_bot.user_states
            if user_id not in ustates:
                _main_bot.init_user_state(user_id)
            ustates[user_id]['premium_until'] = premium_until
            save_user_states(ustates, _hint_uid=user_id)
            if hasattr(_main_bot, '_membership_cache'):
                _main_bot._membership_cache.pop(user_id, None)
            logger.info(f"[RZP] Local user_state updated for uid={user_id} (premium_until={premium_until.isoformat()})")
    except Exception as e:
        logger.warning(f"[RZP] Direct local user_states update error: {e}")

    if not actual_token:
        logger.warning("[RZP] No bot token available to send confirmation message.")
        return

    async with aiohttp.ClientSession() as session:
        # Delete QR and Limit messages from the specific bot where it was initiated
        if actual_token:
            if qr_msg_id and chat_id:
                try:
                    await session.post(
                        f"https://api.telegram.org/bot{actual_token}/deleteMessage",
                        json={"chat_id": chat_id, "message_id": qr_msg_id}
                    )
                    logger.info(f"[RZP] Deleted QR msg {qr_msg_id} via API")
                except Exception as e:
                    logger.warning(f"[RZP] Delete QR msg: {e}")

            if limit_msg_id and chat_id:
                try:
                    await session.post(
                        f"https://api.telegram.org/bot{actual_token}/deleteMessage",
                        json={"chat_id": chat_id, "message_id": limit_msg_id}
                    )
                    logger.info(f"[RZP] Deleted limit msg {limit_msg_id} via API")
                except Exception as e:
                    logger.warning(f"[RZP] Delete limit msg: {e}")

        # Format expiry
        ist_off    = timedelta(hours=5, minutes=30)
        expiry_ist = premium_until + ist_off
        expiry_str = expiry_ist.strftime("%d %b %Y, %I:%M %p IST")

        # \u2500\u2500 User message \u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500
        user_text = (
            f"\U0001f389 *Premium Activated!*\n\n"
            f"\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\n"
            f"\U0001f4e6 Plan        : {plan_name}\n"
            f"\u23f0 Duration    : {dur_str}\n"
            f"\U0001f4b0 Amount Paid : \u20b9{amt_inr:.0f}\n"
            f"\U0001f4c5 Valid Till  : {expiry_str}\n\n"
            f"\U0001f194 Payment ID  : `{payment_id}`\n"
            f"\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\n\n"
            f"\U0001f3ab You now have unlimited access!"
        )

        # Send only via actual_token — the bot that created the QR
        try:
            await session.post(
                f"https://api.telegram.org/bot{actual_token}/sendMessage",
                json={
                    "chat_id": chat_id,
                    "text": user_text,
                    "parse_mode": "Markdown",
                    "reply_markup": {
                        "inline_keyboard": [[{"text": "\U0001f3ab Get Video", "callback_data": "next_video"}]]
                    }
                }
            )
        except Exception as e:
            logger.error(f"[RZP] User notify failed for token {actual_token[:10]}...: {e}")

        # ── Admin message ──────────────────────────────────────────────────────────────────────────────────────
        admin_id = target_admin_id or _admin_uid or int(os.getenv("ADMIN_USER_ID", "0"))
        logger.info(f"[RZP] Admin notify → admin_id={admin_id} _admin_uid={_admin_uid}")
        if admin_id and actual_token:
            try:
                days_val = days if days is not None else "\u221e"
                await session.post(
                    f"https://api.telegram.org/bot{actual_token}/sendMessage",
                    json={
                        "chat_id": admin_id,
                        "text": (
                            f"<b>\U0001f4b0 Payment Received via Razorpay!</b>\n\n"
                            f"\U0001f464 User: <code>{user_id}</code>\n"
                            f"\u26a1\ufe0f Plan: {plan_name}\n"
                            f"\U0001f4b0 Amount: \u20b9{amt_inr:.0f}\n"
                            f"\U0001f194 Payment ID: <code>{payment_id}</code>\n"
                            f"\U0001f4de Contact: {contact or 'None'}\n"
                            f"\U0001f4e7 Email: {email_ or 'None'}\n"
                            f"\U0001f4c5 Paid: {paid_at_str}\n"
                            f"\U0001f514 Event: <code>{event_name}</code>\n\n"
                            f"<b>\u2705 PREMIUM AUTO-GRANTED</b>\n"
                            f"Valid till: {expiry_str}"
                        ),
                        "parse_mode": "HTML"
                    }
                )
                logger.info(f"[RZP] Admin notified uid={user_id} plan={plan_name}")
            except Exception as e:
                logger.error(f"[RZP] Admin notify FAILED: {e}")


# ── Webhook server ─────────────────────────────────────────────────────────────
_webhook_runner: Optional[web.AppRunner] = None


async def start_webhook_server(tg_application, admin_user_id: int, bot_username: str) -> bool:
    global _tg_app, _webhook_runner, _admin_uid, _bot_username
    _tg_app       = tg_application
    _admin_uid    = admin_user_id
    _bot_username = bot_username

    await _ensure_payments_table()
    try:
        from premium_sync import init_premium_sync
        await init_premium_sync()
    except Exception as e:
        logger.warning(f"[RZP] init_premium_sync in start_webhook_server: {e}")

    if not RZP_KEY_ID or not RZP_KEY_SECRET:
        print("⚠️ [RZP] API keys not set — webhook NOT started")
        return False

    app = web.Application()
    app.router.add_post("/razorpay-webhook", _webhook_handler)
    app.router.add_get("/health", lambda r: web.Response(text="ok"))
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", WEBHOOK_PORT)
    try:
        await site.start()
        _webhook_runner = runner
        print(f"✅ [RZP] Webhook on :{WEBHOOK_PORT}  →  register: http://<server>:{WEBHOOK_PORT}/razorpay-webhook")
        return True
    except Exception as e:
        print(f"❌ [RZP] Webhook start failed: {e}")
        return False


async def stop_webhook_server():
    global _webhook_runner
    if _webhook_runner:
        try:
            await _webhook_runner.cleanup()
        except Exception:
            pass
        _webhook_runner = None
        print("✅ [RZP] Webhook stopped")


async def get_recent_payments(limit: int = 10) -> list[dict]:
    results = []
    db_path = _get_payments_db_path()
    norm_tk = _norm_token(_get_current_bot_token())
    try:
        db = await aiosqlite.connect(db_path)
        db.row_factory = aiosqlite.Row
        if norm_tk:
            query = (
                "SELECT user_id,plan_name,payment_id,amount_paise,status,premium_hours,paid_at "
                "FROM rzp_payments WHERE (bot_token=? OR bot_token=?) ORDER BY id DESC LIMIT ?"
            )
            params = (norm_tk, f"bot{norm_tk}", limit)
        else:
            query = (
                "SELECT user_id,plan_name,payment_id,amount_paise,status,premium_hours,paid_at "
                "FROM rzp_payments ORDER BY id DESC LIMIT ?"
            )
            params = (limit,)
        async with db.execute(query, params) as cur:
            async for row in cur:
                results.append(dict(row))
        await db.close()
    except Exception as e:
        logger.error(f"[RZP] get_recent_payments error: {e}")
    return results
