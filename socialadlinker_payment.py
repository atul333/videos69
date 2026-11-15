"""
socialadlinker_payment.py — Multi-Plan SocialAdLinker Payment + Auto Premium
----------------------------------------------------------------------------
Flow:
  1. Video limit hit or /buy → message shows plan buttons (or direct link)
  2. User taps plan → bot generates unique deep-link token & creates a paid
     short link via SocialAdLinker GET API (&price=<whole_rupees>)
  3. User pays on SocialAdLinker → redirected back to https://t.me/<bot>?start=<token>
     (or taps "Already Paid? Verify & Activate")
  4. Bot verifies DB record + SocialAdLinker /api/v1/payments → marks paid atomically →
     grants premium (premium_shared.db) → cleans up prompt messages →
     broadcasts confirmation across all bots → notifies admin
"""

import asyncio
import hashlib
import hmac
import html
import logging
import os
from datetime import datetime, timedelta, timezone
from typing import Optional
from urllib.parse import quote, urlparse

import aiohttp
import aiosqlite
from dotenv import load_dotenv

load_dotenv()  # Ensure .env is loaded if imported before main bot calls load_dotenv()

# ── SocialAdLinker & Default Plan Config ─────────────────────────────────────
DEFAULT_SOCIALADLINKER_API_TOKEN = "sal_sk_e89bf241e57adfe52769c0754e022cff25fa80167e6133fc"
SOCIALADLINKER_API_TOKEN = os.getenv("SOCIALADLINKER_API_TOKEN", DEFAULT_SOCIALADLINKER_API_TOKEN).strip()
SOCIALADLINKER_API_URL = os.getenv("SOCIALADLINKER_API_URL", "https://socialadlinker.com/api").strip()
SOCIALADLINKER_PAYMENTS_URL = os.getenv(
    "SOCIALADLINKER_PAYMENTS_URL",
    "https://socialadlinker.com/api/v1/payments",
).strip()
TELEGRAM_API_BASE = "https://api.telegram.org"

# Fallback single-plan config for /buy command (supports legacy RZP_PREMIUM_* env vars)
SAL_AMOUNT = int(os.getenv("SAL_PREMIUM_AMOUNT", os.getenv("RZP_PREMIUM_AMOUNT", "4900")))
SAL_HOURS = int(os.getenv("SAL_PREMIUM_HOURS", os.getenv("RZP_PREMIUM_HOURS", "720")))

logger = logging.getLogger("socialadlinker")


def _get_payments_db_path() -> str:
    """Resolve the shared SQLite path consistently with premium_sync."""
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


SHARED_DB_PATH = _get_payments_db_path()

# ── Plans catalogue ──────────────────────────────────────────────────────────
# Unicode U+0336 = COMBINING LONG STROKE OVERLAY (strikethrough on prev char)
# key -> (button_label, hours, amount_paise, plan_name, description)
PLANS: dict[str, tuple] = {
    "lifetime":         ("🚨💎 Lifetime — ₹4̶9̶5̶ ₹99 — 80% OFF 🔥", 87600, 9900, "Lifetime Premium", "Videos Bot — Lifetime Unlimited"),
    "1d":               ("⚡🎬 1 Day — ₹5",  24,   500,  "1 Day Premium",    "Videos Bot — 1 Day Unlimited"),
    "5d":               ("🔥⭐ 5 Days — ₹2̶5̶ ₹12 — 52% OFF", 120,  1200,  "5 Day Premium",    "Videos Bot — 5 Days Unlimited"),
    "15d":              ("💥💰 15 Days — ₹7̶5̶ ₹25 — 67% OFF", 360, 2500, "15 Day Premium", "Videos Bot — 15 Days Unlimited"),
    "30d":              ("🏆👑 30 Days — ₹1̶5̶0̶ ₹39 — 74% OFF", 720, 3900, "30 Day Premium", "Videos Bot — 30 Days Unlimited"),
    # Hidden loyalty plan — ₹49 for returning/expired buyers via upsell button only
    "lifetime_loyalty": ("🚨💎 Lifetime — ₹4̶9̶5̶ ₹49 [90% OFF — Special Offer]", 87600, 4900, "Lifetime Premium", "Videos Bot — Lifetime Unlimited"),
}

# Runtime references registered during bot post_init
_tg_app = None
_admin_uid: int = 0
_bot_username: str = ""
_token_locks: dict[str, asyncio.Lock] = {}
_MAX_TOKEN_LOCKS = 2048


# ── Helpers ──────────────────────────────────────────────────────────────────
def _norm_token(tok: Optional[str]) -> str:
    if not tok:
        return ""
    t = str(tok).strip()
    if t.startswith("bot"):
        t = t[3:]
    return t


def _get_current_bot_token() -> str:
    if _tg_app and hasattr(_tg_app, "bot") and _tg_app.bot:
        return _tg_app.bot.token or ""
    return os.getenv("BOT_TOKEN", "")


def _get_current_bot_username() -> str:
    if _bot_username:
        return _bot_username.lstrip("@")
    if _tg_app and hasattr(_tg_app, "bot") and getattr(_tg_app.bot, "username", None):
        return str(_tg_app.bot.username).lstrip("@")
    return os.getenv("BOT_USERNAME", "").lstrip("@")


def _get_api_token() -> str:
    return (os.getenv("SOCIALADLINKER_API_TOKEN", "") or SOCIALADLINKER_API_TOKEN).strip()


def _get_secret_key() -> str:
    return os.getenv("SECRET_KEY", "change-this-in-your-dotenv-file")


def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


def _get_token_lock(token: str) -> asyncio.Lock:
    if len(_token_locks) > _MAX_TOKEN_LOCKS:
        # Prune unlocked entries only so active locks stay intact
        stale = [k for k, lk in _token_locks.items() if not lk.locked()]
        for k in stale[: len(_token_locks) // 2]:
            _token_locks.pop(k, None)
    lock = _token_locks.get(token)
    if lock is None:
        lock = asyncio.Lock()
        _token_locks[token] = lock
    return lock


def _generate_sal_token(user_id: int) -> str:
    """Create a compact signed Telegram start token (<= 45 chars, [A-Za-z0-9_])."""
    ts_hex = f"{int(_now_utc().timestamp()):x}"
    nonce = os.urandom(3).hex()
    payload = f"{user_id}:{ts_hex}:{nonce}"
    sig = hmac.new(_get_secret_key().encode(), payload.encode(), hashlib.sha256).hexdigest()[:8]
    return f"sal_{user_id}_{ts_hex}_{nonce}_{sig}"


def _verify_sal_token_signature(token: str, user_id: int) -> bool:
    """Verify format, user ownership, and HMAC signature on a sal_ token."""
    parts = str(token or "").split("_")
    if len(parts) != 5 or parts[0] != "sal":
        return False
    _, uid_str, ts_hex, nonce, sig = parts
    try:
        if int(uid_str) != int(user_id):
            return False
    except ValueError:
        return False
    expected = hmac.new(
        _get_secret_key().encode(),
        f"{uid_str}:{ts_hex}:{nonce}".encode(),
        hashlib.sha256,
    ).hexdigest()[:8]
    return hmac.compare_digest(sig, expected)


def _make_sal_alias(token: str) -> str:
    """Generate a deterministic short alphanumeric alias (12 chars) for SocialAdLinker."""
    return "v69" + hashlib.sha256(token.encode()).hexdigest()[:9]


# ── DB schema & persistence (shares rzp_payments in premium_shared.db) ──────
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

_NEW_COLS = [
    ("chat_id",          "INTEGER"),
    ("qr_message_id",    "INTEGER"),
    ("limit_message_id", "INTEGER"),
    ("plan_key",         "TEXT NOT NULL DEFAULT '?'"),
    ("plan_name",        "TEXT NOT NULL DEFAULT 'Premium'"),
    ("bot_token",        "TEXT"),
    ("admin_id",         "INTEGER"),
    ("provider",         "TEXT NOT NULL DEFAULT 'razorpay'"),
    ("sal_alias",        "TEXT"),
    ("sal_short_url",    "TEXT"),
]


async def _ensure_payments_table():
    """Create or safely migrate the shared payments table in premium_shared.db."""
    db_path = _get_payments_db_path()
    try:
        async with aiosqlite.connect(db_path) as db:
            await db.execute("PRAGMA journal_mode=WAL")
            for stmt in _DDL.split(";"):
                s = stmt.strip()
                if s:
                    await db.execute(s)
            for col, defn in _NEW_COLS:
                try:
                    await db.execute(f"ALTER TABLE rzp_payments ADD COLUMN {col} {defn}")
                except Exception:
                    pass  # Column already exists
            for idx_sql in (
                "CREATE INDEX IF NOT EXISTS idx_rzp_bot_token ON rzp_payments(bot_token)",
                "CREATE INDEX IF NOT EXISTS idx_rzp_link_id ON rzp_payments(payment_link_id)",
                "CREATE INDEX IF NOT EXISTS idx_rzp_sal_alias ON rzp_payments(sal_alias)",
            ):
                try:
                    await db.execute(idx_sql)
                except Exception:
                    pass
            await db.commit()
        logger.info("[SAL] payments table ready (%s)", db_path)
    except Exception as e:
        logger.warning("[SAL] payments table init error: %s", e)


async def init_socialadlinker_payments(tg_application, admin_user_id: int, bot_username: str) -> None:
    """Register runtime bot references and initialize shared payments schema."""
    global _tg_app, _admin_uid, _bot_username
    _tg_app = tg_application
    _admin_uid = admin_user_id
    _bot_username = (bot_username or "").lstrip("@")

    try:
        from premium_sync import init_premium_sync
        await init_premium_sync()
    except Exception as e:
        logger.warning("[SAL] init_premium_sync warning: %s", e)

    await _ensure_payments_table()
    tok = _get_api_token()
    logger.info(
        "[SAL] Initialized | api_token=%s | db=%s",
        f"{tok[:10]}..." if tok else "MISSING",
        _get_payments_db_path(),
    )


async def _record_created(
    user_id: int,
    chat_id: int,
    token: str,
    plan_key: str,
    plan_name: str,
    amount_paise: int,
    hours: int,
    sal_alias: str,
    sal_short_url: str,
    bot_token: Optional[str] = None,
    admin_id: Optional[int] = None,
) -> bool:
    db_path = _get_payments_db_path()
    norm_tk = _norm_token(bot_token or _get_current_bot_token())
    eff_admin = admin_id or _admin_uid or int(os.getenv("ADMIN_USER_ID", "0"))
    try:
        async with aiosqlite.connect(db_path) as db:
            await db.execute("PRAGMA journal_mode=WAL")
            await db.execute(
                "INSERT INTO rzp_payments "
                "(user_id,chat_id,payment_link_id,plan_key,plan_name,amount_paise,"
                "premium_hours,status,bot_token,admin_id,provider,sal_alias,sal_short_url) "
                "VALUES (?,?,?,?,?,?,?,'created',?,?,'socialadlinker',?,?)",
                (
                    user_id,
                    chat_id,
                    token,
                    plan_key,
                    plan_name,
                    amount_paise,
                    hours,
                    norm_tk,
                    eff_admin,
                    sal_alias,
                    sal_short_url,
                ),
            )
            await db.commit()
        return True
    except Exception as e:
        logger.error("[SAL] record_created error: %s", e)
        return False


async def _update_message_id_col(token: str, column: str, msg_id: int) -> None:
    if column not in ("qr_message_id", "limit_message_id"):
        return
    db_path = _get_payments_db_path()
    try:
        async with aiosqlite.connect(db_path) as db:
            await db.execute("PRAGMA journal_mode=WAL")
            await db.execute(
                f"UPDATE rzp_payments SET {column}=? WHERE payment_link_id=?",
                (msg_id, token),
            )
            await db.commit()
    except Exception as e:
        logger.warning("[SAL] update %s error: %s", column, e)


async def store_pay_message_id(token: str, pay_msg_id: int) -> None:
    """Store the sent payment message_id so it is deleted upon activation."""
    await _update_message_id_col(token, "qr_message_id", pay_msg_id)


async def store_limit_message_id(token: str, limit_msg_id: int) -> None:
    """Store the plan-selection / limit message_id so it is deleted upon activation."""
    await _update_message_id_col(token, "limit_message_id", limit_msg_id)


async def _get_record_by_token(token: str, bot_token: Optional[str] = None) -> Optional[dict]:
    """Fetch a payment record strictly scoped to this bot's token."""
    clean_tok = str(token or "").strip()
    if not clean_tok:
        return None
    db_path = _get_payments_db_path()
    norm_tk = _norm_token(bot_token or _get_current_bot_token())
    try:
        async with aiosqlite.connect(db_path) as db:
            db.row_factory = aiosqlite.Row
            base_cols = (
                "id,user_id,chat_id,qr_message_id,limit_message_id,plan_key,plan_name,"
                "payment_link_id,payment_id,amount_paise,premium_hours,status,"
                "bot_token,admin_id,provider,sal_alias,sal_short_url"
            )
            if norm_tk:
                query = (
                    f"SELECT {base_cols} FROM rzp_payments "
                    "WHERE payment_link_id=? AND (bot_token=? OR bot_token=?) LIMIT 1"
                )
                params = (clean_tok, norm_tk, f"bot{norm_tk}")
            else:
                query = f"SELECT {base_cols} FROM rzp_payments WHERE payment_link_id=? LIMIT 1"
                params = (clean_tok,)
            async with db.execute(query, params) as cur:
                row = await cur.fetchone()
                return dict(row) if row else None
    except Exception as e:
        logger.error("[SAL] _get_record_by_token error: %s", e)
        return None


async def _claim_record_paid(token: str, user_id: int, payment_id: str) -> bool:
    """Atomically transition status created -> paid. Returns True only for the winning caller."""
    db_path = _get_payments_db_path()
    try:
        async with aiosqlite.connect(db_path) as db:
            await db.execute("PRAGMA journal_mode=WAL")
            cur = await db.execute(
                "UPDATE rzp_payments "
                "SET status='paid', payment_id=?, paid_at=datetime('now') "
                "WHERE payment_link_id=? AND user_id=? AND status='created'",
                (payment_id, token, user_id),
            )
            await db.commit()
            return cur.rowcount == 1
    except Exception as e:
        logger.error("[SAL] _claim_record_paid error: %s", e)
        return False


# ── SocialAdLinker HTTP API ──────────────────────────────────────────────────
async def _shorten_via_socialadlinker(
    dest_url: str,
    price_rupees: int,
    alias: Optional[str],
    session: aiohttp.ClientSession,
) -> tuple[Optional[str], Optional[str]]:
    """Call SocialAdLinker GET shortener API with price=<whole_rupees>.

    Retries once without custom alias if SocialAdLinker reports an alias conflict.
    Returns (short_url, actual_alias) or (None, None).
    """
    api_token = _get_api_token()
    if not api_token:
        logger.error("[SAL] SOCIALADLINKER_API_TOKEN is missing")
        return None, None

    encoded_url = quote(dest_url, safe="")
    # SocialAdLinker accepts whole rupees in [1, 5000]
    whole_price = max(1, min(5000, int(price_rupees)))

    candidates = [alias, None] if alias else [None]
    for cand_alias in candidates:
        req_url = (
            f"{SOCIALADLINKER_API_URL}?api={quote(api_token, safe='')}"
            f"&url={encoded_url}&price={whole_price}"
        )
        if cand_alias:
            req_url += f"&alias={quote(cand_alias, safe='')}"
        try:
            async with session.get(req_url, timeout=aiohttp.ClientTimeout(total=15)) as resp:
                data = await resp.json(content_type=None)
                if resp.status == 200 and isinstance(data, dict) and data.get("status") == "success":
                    short_url = str(data.get("shortenedUrl") or "").strip()
                    if short_url:
                        actual_alias = urlparse(short_url).path.strip("/") or (cand_alias or "")
                        return short_url, actual_alias
                msg = data.get("message", "") if isinstance(data, dict) else f"HTTP {resp.status}"
                logger.warning("[SAL] Shorten failed (alias=%s): %s", cand_alias, msg)
                if cand_alias and "alias" in str(msg).lower():
                    continue  # retry without custom alias
                return None, None
        except Exception as e:
            logger.error("[SAL] Shorten request error: %s", e)
            return None, None
    return None, None


async def verify_sal_payment_via_api(
    alias: str,
    expected_inr: int,
    session: aiohttp.ClientSession,
) -> tuple[str, Optional[str], Optional[int], Optional[str]]:
    """Query SocialAdLinker /api/v1/payments?alias=<alias> to verify Razorpay settlement.

    Returns (state, payment_id, paid_inr, error_message) where state is one of:
      'paid' | 'unpaid' | 'amount_mismatch' | 'api_error'
    """
    clean_alias = str(alias or "").strip("/")
    api_token = _get_api_token()
    if not clean_alias or not api_token:
        return "api_error", None, None, "Missing alias or API token"

    headers = {
        "Authorization": f"Bearer {api_token}",
        "User-Agent": "Videos69Bot/1.0",
    }
    url = f"{SOCIALADLINKER_PAYMENTS_URL}?alias={quote(clean_alias, safe='')}"
    try:
        async with session.get(url, headers=headers, timeout=aiohttp.ClientTimeout(total=15)) as resp:
            if resp.status != 200:
                body = await resp.text()
                logger.warning("[SAL] /api/v1/payments HTTP %s: %s", resp.status, body[:200])
                return "api_error", None, None, f"HTTP {resp.status}"
            data = await resp.json(content_type=None)
    except Exception as e:
        logger.warning("[SAL] /api/v1/payments request error: %s", e)
        return "api_error", None, None, str(e)

    payments = data.get("payments") if isinstance(data, dict) else None
    if not isinstance(payments, list) or not payments:
        return "unpaid", None, None, None

    matched_below_min = None
    for p in payments:
        if not isinstance(p, dict):
            continue
        p_alias = str(p.get("alias") or "").strip("/")
        if p_alias and p_alias != clean_alias:
            continue
        p_status = p.get("status")
        if p_status and str(p_status).lower() not in ("paid", "captured", "authorized", "success"):
            continue
        paid_inr = int(p.get("amount_rupees") or 0)
        pay_id = str(
            p.get("razorpay_payment_id")
            or p.get("payment_id")
            or f"sal_{clean_alias}"
        ).strip()
        if paid_inr < expected_inr:
            matched_below_min = (pay_id, paid_inr)
            continue
        return "paid", pay_id, paid_inr, None

    if matched_below_min:
        return "amount_mismatch", matched_below_min[0], matched_below_min[1], "Paid less than plan price"
    return "unpaid", None, None, None


# ── Public Checkout Creation ─────────────────────────────────────────────────
async def _resolve_bot_username() -> str:
    uname = _get_current_bot_username()
    if uname:
        return uname
    if _tg_app and hasattr(_tg_app, "bot") and _tg_app.bot:
        try:
            me = await _tg_app.bot.get_me()
            if me and me.username:
                return me.username.lstrip("@")
        except Exception:
            pass
    return ""


async def _create_sal_checkout(
    user_id: int,
    chat_id: int,
    plan_key: str,
    plan_name: str,
    hours: int,
    amount_paise: int,
    session: aiohttp.ClientSession,
    bot_username: Optional[str] = None,
    bot_token: Optional[str] = None,
) -> tuple[Optional[str], Optional[str], Optional[str]]:
    """Generate token, create SocialAdLinker paid link, and persist to DB."""
    uname = (bot_username or await _resolve_bot_username()).lstrip("@")
    if not uname:
        logger.error("[SAL] BOT_USERNAME is unavailable — cannot build redirect deep-link")
        return None, None, None

    token = _generate_sal_token(user_id)
    dest_url = f"https://t.me/{uname}?start={token}"
    alias = _make_sal_alias(token)
    price_inr = max(1, int(round(amount_paise / 100)))

    short_url, actual_alias = await _shorten_via_socialadlinker(
        dest_url=dest_url,
        price_rupees=price_inr,
        alias=alias,
        session=session,
    )
    if not short_url or not actual_alias:
        return None, None, None

    saved = await _record_created(
        user_id=user_id,
        chat_id=chat_id,
        token=token,
        plan_key=plan_key,
        plan_name=plan_name,
        amount_paise=price_inr * 100,
        hours=hours,
        sal_alias=actual_alias,
        sal_short_url=short_url,
        bot_token=bot_token,
    )
    if not saved:
        return None, None, None

    logger.info(
        "[SAL] Created paid link uid=%s plan=%s ₹%s -> %s (alias=%s)",
        user_id,
        plan_key,
        price_inr,
        short_url,
        actual_alias,
    )
    return short_url, token, actual_alias


async def create_payment_link_for_plan(
    user_id: int,
    chat_id: int,
    first_name: str,
    plan_key: str,
    session: aiohttp.ClientSession,
    bot_username: Optional[str] = None,
    bot_token: Optional[str] = None,
) -> tuple[Optional[str], Optional[str], Optional[str]]:
    """Create a SocialAdLinker payment link for a plan in PLANS.

    Returns (short_url, token, alias) or (None, None, None).
    """
    plan = PLANS.get(plan_key)
    if not plan:
        logger.error("[SAL] Unknown plan_key=%s", plan_key)
        return None, None, None
    _, hours, amount_paise, plan_name, _ = plan
    return await _create_sal_checkout(
        user_id=user_id,
        chat_id=chat_id,
        plan_key=plan_key,
        plan_name=plan_name,
        hours=hours,
        amount_paise=amount_paise,
        session=session,
        bot_username=bot_username,
        bot_token=bot_token,
    )


async def create_payment_link(
    user_id: int,
    chat_id: int,
    first_name: str,
    session: aiohttp.ClientSession,
    bot_username: Optional[str] = None,
    bot_token: Optional[str] = None,
) -> tuple[Optional[str], Optional[str], Optional[str]]:
    """Create a default SocialAdLinker payment link for /buy (SAL_HOURS / SAL_AMOUNT)."""
    days = max(1, SAL_HOURS // 24)
    return await _create_sal_checkout(
        user_id=user_id,
        chat_id=chat_id,
        plan_key="buy_default",
        plan_name=f"{days}-Day Premium",
        hours=SAL_HOURS,
        amount_paise=SAL_AMOUNT,
        session=session,
        bot_username=bot_username,
        bot_token=bot_token,
    )


# ── Activation & Cross-Bot Notifications ─────────────────────────────────────
def _sync_local_user_state(user_id: int, premium_until: datetime) -> None:
    """Update running bot's in-memory user_states and flush to local SQLite."""
    try:
        import sys
        main_mod = sys.modules.get("__main__")
        for bot_mod in filter(None, [main_mod, sys.modules.get("video69_bot")]):
            if hasattr(bot_mod, "user_states"):
                ustates = bot_mod.user_states
                if user_id not in ustates and hasattr(bot_mod, "init_user_state"):
                    bot_mod.init_user_state(user_id)
                if user_id in ustates:
                    ustates[user_id]["premium_until"] = premium_until
                if hasattr(bot_mod, "_membership_cache"):
                    bot_mod._membership_cache.pop(user_id, None)
        from user_state_storage import save_user_states
        if main_mod and hasattr(main_mod, "user_states"):
            save_user_states(main_mod.user_states, _hint_uid=user_id)
        logger.info("[SAL] Local user_state updated uid=%s until=%s", user_id, premium_until.isoformat())
    except Exception as e:
        logger.warning("[SAL] Local user_states update warning: %s", e)


async def _delete_prompt_messages(
    session: aiohttp.ClientSession,
    bot_token: str,
    chat_id: int,
    pay_msg_id: Optional[int],
    limit_msg_id: Optional[int],
) -> None:
    for label, mid in (("pay_msg", pay_msg_id), ("limit_msg", limit_msg_id)):
        if not mid or not chat_id:
            continue
        try:
            await session.post(
                f"{TELEGRAM_API_BASE}/bot{bot_token}/deleteMessage",
                json={"chat_id": chat_id, "message_id": mid},
            )
        except Exception as e:
            logger.debug("[SAL] Delete %s (%s) failed: %s", label, mid, e)


async def _broadcast_activation_and_notify_admin(
    session: aiohttp.ClientSession,
    actual_token: str,
    target_admin_id: int,
    user_id: int,
    chat_id: int,
    plan_name: str,
    hours: int,
    amt_inr: float,
    payment_id: str,
    alias: str,
    premium_until: datetime,
) -> bool:
    """Broadcast activation confirmation across all bots and notify admin."""
    is_life = hours >= 87600
    days = None if is_life else max(1, hours // 24)
    dur_str = "Lifetime" if is_life else f"{days} day{'s' if days != 1 else ''}"
    ist_off = timedelta(hours=5, minutes=30)
    expiry_str = (premium_until + ist_off).strftime("%d %b %Y, %I:%M %p IST")

    user_text = (
        "🎉 *Premium Activated!*\n\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        f"📦 Plan        : {plan_name}\n"
        f"⏰ Duration    : {dur_str}\n"
        f"💰 Amount Paid : ₹{amt_inr:.0f}\n"
        f"📅 Valid Till  : {expiry_str}\n\n"
        f"🆔 Payment ID  : `{payment_id}`\n"
        "━━━━━━━━━━━━━━━━━━━━\n\n"
        "🎟 You now have unlimited access!"
    )

    tokens_to_notify = set()
    if actual_token:
        tokens_to_notify.add(_norm_token(actual_token))
    curr_tok = _norm_token(_get_current_bot_token())
    if curr_tok:
        tokens_to_notify.add(curr_tok)

    try:
        from premium_sync import get_all_bot_tokens
        for t in await get_all_bot_tokens():
            nt = _norm_token(t)
            if nt:
                tokens_to_notify.add(nt)
    except Exception as e:
        logger.debug("[SAL] get_all_bot_tokens warning: %s", e)

    current_bot_sent = False
    norm_actual = _norm_token(actual_token)
    for tok in tokens_to_notify:
        try:
            async with session.post(
                f"{TELEGRAM_API_BASE}/bot{tok}/sendMessage",
                json={
                    "chat_id": chat_id,
                    "text": user_text,
                    "parse_mode": "Markdown",
                    "reply_markup": {
                        "inline_keyboard": [[{"text": "🎟 Get Video", "callback_data": "next_video"}]]
                    },
                },
            ) as resp:
                if resp.status == 200 and tok in (curr_tok, norm_actual):
                    current_bot_sent = True
        except Exception as e:
            logger.debug("[SAL] Broadcast via %s... failed: %s", tok[:10], e)

    admin_id = target_admin_id or _admin_uid or int(os.getenv("ADMIN_USER_ID", "0"))
    if admin_id and actual_token:
        try:
            await session.post(
                f"{TELEGRAM_API_BASE}/bot{actual_token}/sendMessage",
                json={
                    "chat_id": admin_id,
                    "text": (
                        "<b>💰 Payment Received via SocialAdLinker!</b>\n\n"
                        f"👤 User: <code>{user_id}</code>\n"
                        f"⚡️ Plan: {html.escape(str(plan_name))}\n"
                        f"💰 Amount: ₹{amt_inr:.0f}\n"
                        f"🔗 Link Alias: <code>/{html.escape(alias)}</code>\n"
                        f"🆔 Payment ID: <code>{html.escape(payment_id)}</code>\n\n"
                        "<b>✅ PREMIUM AUTO-GRANTED</b>\n"
                        f"Valid till: {html.escape(expiry_str)}"
                    ),
                    "parse_mode": "HTML",
                },
            )
        except Exception as e:
            logger.error("[SAL] Admin notify failed: %s", e)

    return current_bot_sent


async def verify_and_activate_sal_token(
    token: str,
    user_id: int,
    chat_id: int,
    first_name: str,
    session: aiohttp.ClientSession,
    retry_on_unpaid: bool = True,
) -> dict:
    """Verify a SocialAdLinker payment token, confirm settlement via API, and activate premium.

    Returns a dict containing at least {'status': <outcome>, ...} where outcome is one of:
      'activated' | 'already_paid' | 'wrong_user' | 'not_found' | 'invalid_token' |
      'unpaid' | 'amount_mismatch' | 'api_error' | 'grant_failed'
    """
    if not _verify_sal_token_signature(token, user_id):
        # Differentiate wrong-user from completely forged/malformed tokens if record exists
        rec_any = await _get_record_by_token(token)
        if rec_any and int(rec_any.get("user_id", 0)) != int(user_id):
            return {"status": "wrong_user"}
        return {"status": "invalid_token"}

    async with _get_token_lock(token):
        record = await _get_record_by_token(token)
        if not record:
            return {"status": "not_found"}
        if int(record.get("user_id", 0)) != int(user_id):
            return {"status": "wrong_user"}
        if record.get("status") == "paid":
            return {"status": "already_paid", "payment_id": record.get("payment_id")}

        alias = (record.get("sal_alias") or "").strip("/")
        if not alias and record.get("sal_short_url"):
            alias = urlparse(record["sal_short_url"]).path.strip("/")

        expected_inr = max(1, int(round((record.get("amount_paise") or 100) / 100)))
        api_state, pay_id, paid_inr, err_msg = await verify_sal_payment_via_api(
            alias=alias,
            expected_inr=expected_inr,
            session=session,
        )
        if api_state == "unpaid" and retry_on_unpaid:
            await asyncio.sleep(1.0)
            api_state, pay_id, paid_inr, err_msg = await verify_sal_payment_via_api(
                alias=alias,
                expected_inr=expected_inr,
                session=session,
            )

        if api_state != "paid":
            if api_state == "amount_mismatch":
                logger.warning(
                    "[SAL] Amount mismatch uid=%s token=%s expected=₹%s got=₹%s",
                    user_id,
                    token,
                    expected_inr,
                    paid_inr,
                )
            return {
                "status": api_state,
                "error": err_msg,
                "expected_inr": expected_inr,
                "paid_inr": paid_inr,
            }

        claimed = await _claim_record_paid(token, user_id, pay_id)
        if not claimed:
            refetch = await _get_record_by_token(token)
            if refetch and refetch.get("status") == "paid":
                return {"status": "already_paid", "payment_id": refetch.get("payment_id")}
            return {"status": "grant_failed"}

        # Strict verification: confirm paid row exists in premium_shared.db for THIS bot
        verified_record = await _get_record_by_token(token)
        if not verified_record or verified_record.get("status") != "paid":
            logger.error("[SAL] Refusing activation: token=%s not verified paid in DB", token)
            return {"status": "grant_failed"}

        plan_key = verified_record.get("plan_key") or "?"
        plan_name = verified_record.get("plan_name") or "Premium"
        hours = verified_record.get("premium_hours") or PLANS.get(plan_key, ("", 24))[1]
        rec_chat_id = verified_record.get("chat_id") or chat_id or user_id
        pay_msg_id = verified_record.get("qr_message_id")
        limit_msg_id = verified_record.get("limit_message_id")
        amt_paise = verified_record.get("amount_paise") or (expected_inr * 100)
        amt_inr = (paid_inr if paid_inr and paid_inr >= expected_inr else amt_paise / 100)
        actual_token = (
            verified_record.get("bot_token")
            or _norm_token(_get_current_bot_token())
        )
        target_admin_id = verified_record.get("admin_id") or _admin_uid

        try:
            from premium_sync import grant_premium_synced, is_premium_synced
            premium_until = await grant_premium_synced(user_id, hours=hours, bot_token=actual_token)
            if not premium_until or not await is_premium_synced(user_id, bot_token=actual_token):
                logger.error("[SAL] Premium verification FAILED after grant for uid=%s", user_id)
                return {"status": "grant_failed"}
        except Exception as e:
            logger.error("[SAL] grant_premium_synced error uid=%s: %s", user_id, e)
            return {"status": "grant_failed"}

        _sync_local_user_state(user_id, premium_until)
        await _delete_prompt_messages(session, actual_token, rec_chat_id, pay_msg_id, limit_msg_id)
        notified_here = await _broadcast_activation_and_notify_admin(
            session=session,
            actual_token=actual_token,
            target_admin_id=target_admin_id,
            user_id=user_id,
            chat_id=rec_chat_id,
            plan_name=plan_name,
            hours=hours,
            amt_inr=float(amt_inr),
            payment_id=pay_id,
            alias=alias,
            premium_until=premium_until,
        )
        return {
            "status": "activated",
            "payment_id": pay_id,
            "plan_name": plan_name,
            "hours": hours,
            "amount_inr": float(amt_inr),
            "premium_until": premium_until,
            "notified_here": notified_here,
        }


async def get_recent_payments(limit: int = 10) -> list[dict]:
    """Return recent payment records scoped to this bot from premium_shared.db."""
    results = []
    db_path = _get_payments_db_path()
    norm_tk = _norm_token(_get_current_bot_token())
    try:
        async with aiosqlite.connect(db_path) as db:
            db.row_factory = aiosqlite.Row
            if norm_tk:
                query = (
                    "SELECT user_id,plan_name,payment_id,amount_paise,status,premium_hours,paid_at,provider "
                    "FROM rzp_payments WHERE (bot_token=? OR bot_token=?) ORDER BY id DESC LIMIT ?"
                )
                params = (norm_tk, f"bot{norm_tk}", limit)
            else:
                query = (
                    "SELECT user_id,plan_name,payment_id,amount_paise,status,premium_hours,paid_at,provider "
                    "FROM rzp_payments ORDER BY id DESC LIMIT ?"
                )
                params = (limit,)
            async with db.execute(query, params) as cur:
                async for row in cur:
                    results.append(dict(row))
    except Exception as e:
        logger.error("[SAL] get_recent_payments error: %s", e)
    return results
