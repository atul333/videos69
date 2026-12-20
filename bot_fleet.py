"""
bot_fleet.py — Multi-Bot Fleet Manager, Health Monitor & Admin Bot Alerts
--------------------------------------------------------------------------
Runs up to 10+ Telegram bots of the same Videos69 type in a single asyncio
process, monitors every bot continuously, isolates failures so healthy bots
keep running, alerts the admin via @videos69Admin_Bot (ADMIN_BOT_TOKEN) when
any bot is dead / expired / banned, and auto-removes banned bots from
working_bots.json.
"""

import asyncio
import html
import json
import logging
import os
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Awaitable, Callable, Optional

import aiohttp
import aiosqlite
from telegram.error import Conflict, Forbidden, InvalidToken, NetworkError, TimedOut

logger = logging.getLogger("bot_fleet")

DEFAULT_ADMIN_BOT_TOKEN = "8655582748:AAEyQ7ircQeVJGOmBxiWKDkwZDfqNAUA25g"
DEFAULT_ADMIN_USER_ID = 7708376300
TELEGRAM_API_BASE = "https://api.telegram.org"

HEALTH_CHECK_INTERVAL = int(os.getenv("BOT_HEALTH_INTERVAL", "60"))
HEALTH_MAX_FAILS = max(1, int(os.getenv("BOT_HEALTH_MAX_FAILS", "3")))
_IST_OFFSET = timedelta(hours=5, minutes=30)

WORKING_BOTS_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "working_bots.json")

DEFAULT_BROADCAST_ONLY_BOTS = ("videos69_broadcast_bot",)


def get_broadcast_only_bot_keys() -> set[str]:
    """Return normalized lowercase usernames (without '@') of broadcast-only bots."""
    raw = str(os.getenv("BROADCAST_ONLY_BOTS", "") or "").strip()
    items = [
        x.strip().lstrip("@").lower()
        for x in re.split(r"[,;\s]+", raw)
        if x.strip()
    ]
    if not items:
        items = list(DEFAULT_BROADCAST_ONLY_BOTS)
    b_uname = str(os.getenv("BROADCAST_BOT_USERNAME", "") or "").strip().lstrip("@").lower()
    if b_uname:
        items.append(b_uname)
    return set(items)


def is_broadcast_only_bot_username(username: Optional[str]) -> bool:
    """Return True if username belongs to a broadcast-only bot (e.g. @Videos69_Broadcast_bot)."""
    clean = str(username or "").strip().lstrip("@").lower()
    return bool(clean) and clean in get_broadcast_only_bot_keys()


def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


def mask_token(token: str) -> str:
    """Return a non-sensitive masked preview of a Telegram bot token."""
    t = str(token or "").strip()
    if ":" not in t:
        return f"{t[:4]}..." if len(t) > 4 else "***"
    bot_id, secret = t.split(":", 1)
    if len(secret) <= 8:
        return f"{bot_id}:***"
    return f"{bot_id}:{secret[:4]}...{secret[-3:]}"


def _norm_token(tok: Optional[str]) -> str:
    if not tok:
        return ""
    t = str(tok).strip()
    return t[3:] if t.startswith("bot") else t


def _admin_bot_token() -> str:
    return (os.getenv("ADMIN_BOT_TOKEN", "") or DEFAULT_ADMIN_BOT_TOKEN).strip()


def _admin_user_id() -> int:
    try:
        return int(os.getenv("ADMIN_USER_ID", str(DEFAULT_ADMIN_USER_ID)))
    except ValueError:
        return DEFAULT_ADMIN_USER_ID


def _parse_int_opt(val: object, default: Optional[int] = None) -> Optional[int]:
    """Parse an integer env value safely, returning default when empty or invalid."""
    if val is None:
        return default
    s = str(val).strip()
    if not s:
        return default
    try:
        return int(s)
    except ValueError:
        return default


def _build_configs_from_map(env_map: dict[str, str]) -> list[dict]:
    """Build per-slot 1..N bot configs (token, username, channel, message range) from an env mapping."""
    list_tokens = _split_bot_tokens(env_map.get("BOT_TOKENS", ""))
    list_usernames = [
        u.strip().lstrip("@")
        for u in re.split(r"[,;\s]+", str(env_map.get("BOT_USERNAMES", "") or "").strip())
        if u.strip()
    ]
    list_channel_ids = [
        c.strip()
        for c in re.split(r"[,;\s]+", str(env_map.get("CHANNEL_IDS", "") or "").strip())
        if c.strip()
    ]
    list_max_ids = [
        m.strip()
        for m in re.split(r"[,;\s]+", str(env_map.get("MAX_MESSAGE_IDS", "") or "").strip())
        if m.strip()
    ]

    slot_tokens: dict[int, str] = {}
    for idx, tok in enumerate(list_tokens, start=1):
        slot_tokens[idx] = tok

    for k, v in env_map.items():
        m = re.fullmatch(r"BOT_TOKEN_(\d+)", str(k).strip())
        if m and v and _norm_token(v):
            slot_tokens[int(m.group(1))] = _norm_token(v)

    if 1 not in slot_tokens:
        single_tok = _norm_token(env_map.get("BOT_TOKEN", ""))
        if single_tok:
            slot_tokens[1] = single_tok

    global_cid = _parse_int_opt(env_map.get("CHANNEL_ID"))
    global_cuname = str(env_map.get("CHANNEL_USERNAME") or "").strip().lstrip("@")
    global_min = max(1, _parse_int_opt(env_map.get("MIN_MESSAGE_ID"), 1) or 1)
    global_max = max(global_min, _parse_int_opt(env_map.get("MAX_MESSAGE_ID"), 10) or 10)

    configs: list[dict] = []
    seen_tokens: set[str] = set()
    for slot_num in sorted(slot_tokens.keys()):
        tok = slot_tokens[slot_num]
        if not tok or tok in seen_tokens:
            continue
        seen_tokens.add(tok)

        hint_uname = str(env_map.get(f"BOT_USERNAME_{slot_num}", "") or "").strip().lstrip("@")
        if not hint_uname and 0 <= slot_num - 1 < len(list_usernames):
            hint_uname = list_usernames[slot_num - 1]
        if not hint_uname and slot_num == 1:
            hint_uname = str(env_map.get("BOT_USERNAME", "") or "").strip().lstrip("@")

        raw_cid = env_map.get(f"CHANNEL_ID_{slot_num}", "")
        if not str(raw_cid or "").strip() and 0 <= slot_num - 1 < len(list_channel_ids):
            raw_cid = list_channel_ids[slot_num - 1]
        slot_cid = _parse_int_opt(raw_cid)
        slot_cuname = str(env_map.get(f"CHANNEL_USERNAME_{slot_num}", "") or "").strip().lstrip("@")

        if slot_cid is not None:
            ch_id = slot_cid
            ch_uname = slot_cuname
            ch_ident: object = slot_cid
        elif slot_cuname:
            ch_id = None
            ch_uname = slot_cuname
            ch_ident = f"@{slot_cuname}"
        else:
            ch_id = global_cid
            ch_uname = global_cuname
            ch_ident = global_cid if global_cid is not None else (f"@{global_cuname}" if global_cuname else None)

        min_id = max(1, _parse_int_opt(env_map.get(f"MIN_MESSAGE_ID_{slot_num}"), global_min) or global_min)
        raw_max = env_map.get(f"MAX_MESSAGE_ID_{slot_num}", "")
        if not str(raw_max or "").strip() and 0 <= slot_num - 1 < len(list_max_ids):
            raw_max = list_max_ids[slot_num - 1]
        max_id = _parse_int_opt(raw_max, global_max)
        if max_id is None:
            max_id = global_max
        max_id = max(min_id, max_id)

        configs.append({
            "slot": slot_num,
            "token": tok,
            "hint_username": hint_uname,
            "masked": mask_token(tok),
            "channel_id": ch_id,
            "channel_username": ch_uname,
            "channel_identifier": ch_ident,
            "min_message_id": min_id,
            "max_message_id": max_id,
            "broadcast_only": is_broadcast_only_bot_username(hint_uname),
        })

    # Optional dedicated BROADCAST_BOT_TOKEN env var (if not already in BOT_TOKEN_x)
    bc_tok = _norm_token(env_map.get("BROADCAST_BOT_TOKEN", ""))
    if bc_tok and bc_tok not in seen_tokens:
        bc_uname = str(env_map.get("BROADCAST_BOT_USERNAME", "") or "Videos69_Broadcast_bot").strip().lstrip("@")
        next_slot = (max(slot_tokens.keys()) + 1) if slot_tokens else 1
        configs.append({
            "slot": next_slot,
            "token": bc_tok,
            "hint_username": bc_uname,
            "masked": mask_token(bc_tok),
            "channel_id": None,
            "channel_username": "",
            "channel_identifier": None,
            "min_message_id": 1,
            "max_message_id": 1,
            "broadcast_only": True,
        })

    return configs


def load_bot_configs() -> list[dict]:
    """Load 1..N bot configs from environment (.env / os.environ)."""
    return _build_configs_from_map(dict(os.environ))


def classify_bot_error(exc: BaseException, from_get_me: bool = False) -> tuple[str, bool]:
    """Classify a Telegram error into (label, is_banned_or_expired).

    Carefully ignores per-user chat errors like 'bot was blocked by the user'
    so normal user blocks NEVER shut down a healthy bot.
    """
    if isinstance(exc, InvalidToken):
        return "BANNED / INVALID TOKEN", True

    msg = str(exc or "").lower()

    # User-level blocks/deactivations — NEVER treat as bot ban!
    if "bot was blocked by the user" in msg or "chat not found" in msg or "user is deactivated" in msg:
        return "USER_ERROR", False

    # Bot-level fatal errors
    fatal_markers = (
        "unauthorized",
        "invalid token",
        "token is invalid",
        "bot was deactivated",
        "deleted by creator",
        "401",
    )
    if any(marker in msg for marker in fatal_markers):
        return "BANNED / EXPIRED / REVOKED", True

    if isinstance(exc, Forbidden) and ("deactivated" in msg or "deleted" in msg):
        return "BANNED / DEACTIVATED", True

    if from_get_me and ("not found" in msg or "404" in msg):
        return "BANNED / NOT FOUND", True

    if isinstance(exc, Conflict) or "terminated by other getupdates" in msg:
        return "POLLING CONFLICT", False

    if isinstance(exc, (TimedOut, NetworkError, asyncio.TimeoutError, aiohttp.ClientError, OSError)):
        return "DEAD / UNREACHABLE", False

    return "DEAD / ERROR", False


def remove_bot_from_working_list(
    usernames: list[str],
    working_bots_path: Optional[str] = None,
) -> list[str]:
    """Atomically remove matching bot usernames from working_bots.json.

    Returns list of removed @usernames (empty list if none matched).
    """
    path = working_bots_path or WORKING_BOTS_FILE
    candidates = {
        str(u).strip().lstrip("@").lower()
        for u in usernames
        if u and str(u).strip()
    }
    if not candidates or not os.path.exists(path):
        return []

    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception as e:
        logger.warning("[Fleet] Could not read %s: %s", path, e)
        return []

    bots = data.get("bots")
    if not isinstance(bots, list):
        return []

    removed: list[str] = []
    kept = []
    for entry in bots:
        if not isinstance(entry, dict):
            kept.append(entry)
            continue
        uname_clean = str(entry.get("username", "")).strip().lstrip("@").lower()
        if uname_clean in candidates:
            removed.append(str(entry.get("username", "")).strip() or f"@{uname_clean}")
        else:
            kept.append(entry)

    if not removed:
        return []

    data["bots"] = kept
    tmp_path = f"{path}.tmp"
    try:
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        os.replace(tmp_path, path)
        logger.info("[Fleet] Auto-removed banned bot(s) %s from %s", removed, path)
        return removed
    except Exception as e:
        logger.error("[Fleet] Failed updating %s: %s", path, e)
        try:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
        except Exception:
            pass
        return []


async def _lookup_cached_username(token: str, db_path: Optional[str]) -> str:
    """Fallback lookup of bot @username from premium_shared.db bot_tokens table."""
    if not db_path or not os.path.exists(db_path):
        return ""
    norm = _norm_token(token)
    try:
        async with aiosqlite.connect(db_path) as db:
            async with db.execute(
                "SELECT bot_username FROM bot_tokens WHERE token=? OR token=? LIMIT 1",
                (norm, f"bot{norm}"),
            ) as cur:
                row = await cur.fetchone()
                if row and row[0]:
                    return str(row[0]).strip().lstrip("@")
    except Exception as e:
        logger.debug("[Fleet] cached username lookup error: %s", e)
    return ""


async def send_admin_bot_alert(text_html: str, session: Optional[aiohttp.ClientSession] = None) -> bool:
    """Send an HTML alert via @videos69Admin_Bot (ADMIN_BOT_TOKEN) to ADMIN_USER_ID."""
    adm_tok = _admin_bot_token()
    adm_uid = _admin_user_id()
    if not adm_tok or not adm_uid:
        logger.warning("[Fleet] Cannot send admin alert — ADMIN_BOT_TOKEN or ADMIN_USER_ID missing")
        return False

    url = f"{TELEGRAM_API_BASE}/bot{adm_tok}/sendMessage"
    payload = {
        "chat_id": adm_uid,
        "text": text_html,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }

    owns_session = session is None or session.closed
    sess = session if not owns_session else aiohttp.ClientSession()
    try:
        async with sess.post(url, json=payload, timeout=aiohttp.ClientTimeout(total=15)) as resp:
            if resp.status == 200:
                return True
            body = await resp.text()
            logger.error("[Fleet] Admin Bot alert HTTP %s: %s", resp.status, body[:200])
            return False
    except Exception as e:
        logger.error("[Fleet] Admin Bot alert error: %s", e)
        return False
    finally:
        if owns_session:
            await sess.close()


import copy
import re

DEFAULT_ENV_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
COMMAND_POLL_INTERVAL = max(1, int(os.getenv("BOT_COMMAND_POLL_INTERVAL", "3")))
FLEET_HEARTBEAT_STALE_SECONDS = max(60, int(os.getenv("BOT_FLEET_STALE_SECONDS", "90")))
_TOKEN_FORMAT_RE = re.compile(r"^\d+:[A-Za-z0-9_-]{15,}$")
DEFAULT_BOT_EMOJIS = ["🚀", "🎯", "⚡", "🔥", "💎", "👑", "🎬", "📺", "🌟", "🎪", "🎭", "🎨", "🕹️", "🔮", "✨", "🛡️"]


def _split_bot_tokens(raw_value: str) -> list[str]:
    """Split a BOT_TOKENS value on commas, semicolons, or whitespace."""
    if not raw_value:
        return []
    parts = re.split(r"[,;\s]+", str(raw_value).strip())
    return [_norm_token(p) for p in parts if p and _norm_token(p)]


def _read_env_map(env_path: Optional[str] = None) -> dict[str, str]:
    """Read key->value pairs from .env without mutating os.environ."""
    path = env_path or DEFAULT_ENV_FILE
    if not os.path.exists(path):
        return {}
    try:
        from dotenv import dotenv_values
        raw = dotenv_values(path)
        return {str(k): ("" if v is None else str(v)) for k, v in raw.items() if k}
    except Exception:
        result: dict[str, str] = {}
        try:
            with open(path, "r", encoding="utf-8") as f:
                for line in f:
                    s = line.strip()
                    if not s or s.startswith("#") or "=" not in s:
                        continue
                    k, v = s.split("=", 1)
                    k = k.strip()
                    if k.startswith("export "):
                        k = k[7:].strip()
                    v = v.strip()
                    if len(v) >= 2 and v[0] == v[-1] and v[0] in ('"', "'"):
                        v = v[1:-1]
                    if k:
                        result[k] = v
        except Exception as e:
            logger.warning("[Fleet] Could not read %s: %s", path, e)
        return result


def _get_shared_db_path(env_path: Optional[str] = None) -> str:
    """Resolve the central premium_shared.db path across processes."""
    path = (os.getenv("SHARED_PREMIUM_DB", "") or "").strip()
    if not path:
        path = (_read_env_map(env_path).get("SHARED_PREMIUM_DB", "") or "").strip()
    if path:
        parent = os.path.dirname(path)
        if not parent or os.path.exists(parent):
            return path
    if os.path.exists("/home/ubuntu"):
        return "/home/ubuntu/premium_shared.db"
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), "premium_shared.db")


def load_bot_configs_from_env_file(env_path: Optional[str] = None) -> list[dict]:
    """Load slot configs directly from .env on disk (multi-process safe)."""
    env_map = _read_env_map(env_path)
    if not env_map:
        return load_bot_configs()
    return _build_configs_from_map(env_map)


async def validate_bot_token(
    token: str,
    session: Optional[aiohttp.ClientSession] = None,
) -> tuple[bool, Optional[dict], str]:
    """Validate a candidate Telegram bot token via format check and live getMe."""
    norm = _norm_token(token)
    if not _TOKEN_FORMAT_RE.match(norm):
        return False, None, "Invalid Telegram bot token format. Expected <bot_id>:<secret>."

    url = f"{TELEGRAM_API_BASE}/bot{norm}/getMe"
    owns_session = session is None or session.closed
    sess = session if not owns_session else aiohttp.ClientSession()
    try:
        async with sess.get(url, timeout=aiohttp.ClientTimeout(total=12)) as resp:
            try:
                data = await resp.json(content_type=None)
            except Exception:
                data = {}
            if resp.status == 200 and isinstance(data, dict) and data.get("ok") and isinstance(data.get("result"), dict):
                return True, data["result"], ""
            desc = ""
            if isinstance(data, dict):
                desc = str(data.get("description") or "").strip()
            return False, None, f"Telegram rejected token (HTTP {resp.status}{': ' + desc if desc else ''})"
    except Exception as e:
        return False, None, f"Telegram API check failed: {e}"
    finally:
        if owns_session:
            await sess.close()


def _replace_or_append_env_assignments(
    raw_text: str,
    updates: dict[str, str],
) -> str:
    """Update existing .env key assignments (including multiline quoted values) or append new ones."""
    newline = "\r\n" if "\r\n" in raw_text else "\n"
    lines = raw_text.splitlines()
    out_lines: list[str] = []
    written: set[str] = set()

    i = 0
    key_pattern = re.compile(r"^(\s*(?:export\s+)?)([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*)$")
    while i < len(lines):
        line = lines[i]
        m = key_pattern.match(line)
        if not m:
            out_lines.append(line)
            i += 1
            continue

        prefix, key, rhs = m.group(1), m.group(2), m.group(3)
        rhs_stripped = rhs.strip()

        # Advance past continuation lines if value opened a multiline quote
        end_idx = i
        quote_char = ""
        if rhs_stripped and rhs_stripped[0] in ('"', "'"):
            quote_char = rhs_stripped[0]
            # Unclosed if len == 1 or doesn't end with unescaped matching quote
            def _is_closed(s: str, q: str) -> bool:
                cnt = 0
                idx = 1
                while idx < len(s):
                    ch = s[idx]
                    if ch == "\\" and q == '"':
                        idx += 2
                        continue
                    if ch == q:
                        cnt += 1
                        break
                    idx += 1
                return cnt > 0

            if not _is_closed(rhs_stripped, quote_char):
                j = i + 1
                while j < len(lines):
                    end_idx = j
                    # Check closing quote on continuation line
                    pos = 0
                    closed = False
                    ln = lines[j]
                    while pos < len(ln):
                        if ln[pos] == "\\" and quote_char == '"':
                            pos += 2
                            continue
                        if ln[pos] == quote_char:
                            closed = True
                            break
                        pos += 1
                    if closed:
                        break
                    j += 1

        if key in updates:
            val = updates[key]
            if quote_char and "," not in val and " " not in val:
                formatted = f"{quote_char}{val}{quote_char}"
            elif quote_char or any(c in val for c in (" ", "\n", "\t", "#")):
                formatted = f'"{val}"'
            else:
                formatted = val
            out_lines.append(f"{prefix}{key}={formatted}")
            written.add(key)
            i = end_idx + 1
            continue

        out_lines.extend(lines[i : end_idx + 1])
        i = end_idx + 1

    for key, val in updates.items():
        if key not in written:
            formatted = f'"{val}"' if any(c in val for c in (" ", "\n", "\t", "#")) else val
            out_lines.append(f"{key}={formatted}")

    return newline.join(out_lines) + (newline if out_lines else "")


def update_env_bot_token(
    target_slot: int,
    old_token: str,
    new_token: str,
    new_username: str = "",
    env_path: Optional[str] = None,
) -> tuple[bool, str]:
    """Atomically replace a bot token in .env (supporting BOT_TOKEN_<slot>, BOT_TOKENS, and BOT_TOKEN)."""
    path = env_path or DEFAULT_ENV_FILE
    norm_old = _norm_token(old_token)
    norm_new = _norm_token(new_token)
    if not _TOKEN_FORMAT_RE.match(norm_new):
        return False, "Invalid new token format"

    raw_text = ""
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                raw_text = f.read()
        except Exception as e:
            return False, f"Failed reading .env: {e}"

    env_map = _read_env_map(path)
    slot_key = f"BOT_TOKEN_{target_slot}"
    uname_key = f"BOT_USERNAME_{target_slot}"
    updates: dict[str, str] = {}
    updated_keys: list[str] = []

    if slot_key in env_map:
        updates[slot_key] = norm_new
        updated_keys.append(slot_key)
        if uname_key in env_map and new_username:
            updates[uname_key] = new_username.strip().lstrip("@")

    tokens_list = _split_bot_tokens(env_map.get("BOT_TOKENS", ""))
    if tokens_list:
        replaced_in_list = False
        if norm_old:
            for idx, item in enumerate(tokens_list):
                if item == norm_old:
                    tokens_list[idx] = norm_new
                    replaced_in_list = True
        if not replaced_in_list and 0 <= (target_slot - 1) < len(tokens_list):
            tokens_list[target_slot - 1] = norm_new
            replaced_in_list = True
        if replaced_in_list:
            updates["BOT_TOKENS"] = ",".join(tokens_list)
            updated_keys.append("BOT_TOKENS")

    single_tok = _norm_token(env_map.get("BOT_TOKEN", ""))
    if single_tok and (
        (norm_old and single_tok == norm_old)
        or (not updated_keys and target_slot == 1)
    ):
        updates["BOT_TOKEN"] = norm_new
        updated_keys.append("BOT_TOKEN")
        if "BOT_USERNAME" in env_map and new_username:
            updates["BOT_USERNAME"] = new_username.strip().lstrip("@")

    if not updated_keys:
        updates[slot_key] = norm_new
        updated_keys.append(slot_key)
        if new_username:
            updates[uname_key] = new_username.strip().lstrip("@")

    new_content = _replace_or_append_env_assignments(raw_text, updates)
    tmp_path = f"{path}.tmp"
    try:
        parent = os.path.dirname(path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        with open(tmp_path, "w", encoding="utf-8") as f:
            f.write(new_content)
        os.replace(tmp_path, path)
    except Exception as e:
        try:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
        except Exception:
            pass
        return False, f"Failed writing .env: {e}"

    for k, v in updates.items():
        os.environ[k] = v

    return True, f"Updated {', '.join(updated_keys)}"


def add_env_bot_slot(
    token: str,
    new_username: str = "",
    channel_id: Optional[int] = None,
    max_message_id: Optional[int] = None,
    target_slot: Optional[int] = None,
    env_path: Optional[str] = None,
) -> tuple[bool, int, str]:
    """Atomically add a new bot slot to .env, auto-selecting the next free slot if omitted."""
    path = env_path or DEFAULT_ENV_FILE
    norm = _norm_token(token)
    if not _TOKEN_FORMAT_RE.match(norm):
        return False, 0, "Invalid bot token format."

    raw_text = ""
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                raw_text = f.read()
        except Exception as e:
            return False, 0, f"Failed reading .env: {e}"

    existing_cfgs = load_bot_configs_from_env_file(path)
    for cfg in existing_cfgs:
        if _norm_token(cfg.get("token")) == norm:
            return False, int(cfg["slot"]), f"Token already configured in Slot #{cfg['slot']}."

    occupied = {int(c["slot"]) for c in existing_cfgs}
    if target_slot is not None:
        slot_num = int(target_slot)
        if slot_num < 1:
            return False, 0, "Slot number must be >= 1."
        if slot_num in occupied:
            return False, slot_num, f"Slot #{slot_num} is already occupied. Use /replacetoken or pick another slot."
    else:
        slot_num = 1 if 1 not in occupied else 2
        while slot_num in occupied:
            slot_num += 1

    env_map = _read_env_map(path)
    use_base_slot1 = slot_num == 1 and "BOT_TOKEN" in env_map and "BOT_TOKEN_1" not in env_map
    updates: dict[str, str] = {}

    if use_base_slot1:
        updates["BOT_TOKEN"] = norm
        if new_username:
            updates["BOT_USERNAME"] = new_username.strip().lstrip("@")
        if channel_id is not None:
            updates["CHANNEL_ID"] = str(int(channel_id))
        if max_message_id is not None:
            updates["MAX_MESSAGE_ID"] = str(int(max_message_id))
        note = "Added Slot #1 (BOT_TOKEN)"
    else:
        updates[f"BOT_TOKEN_{slot_num}"] = norm
        if new_username:
            updates[f"BOT_USERNAME_{slot_num}"] = new_username.strip().lstrip("@")
        if channel_id is not None:
            updates[f"CHANNEL_ID_{slot_num}"] = str(int(channel_id))
        if max_message_id is not None:
            updates[f"MAX_MESSAGE_ID_{slot_num}"] = str(int(max_message_id))
        note = f"Added Slot #{slot_num} (BOT_TOKEN_{slot_num})"

    new_content = _replace_or_append_env_assignments(raw_text, updates)
    tmp_path = f"{path}.tmp"
    try:
        parent = os.path.dirname(path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        with open(tmp_path, "w", encoding="utf-8") as f:
            f.write(new_content)
        os.replace(tmp_path, path)
    except Exception as e:
        try:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
        except Exception:
            pass
        return False, slot_num, f"Failed writing .env: {e}"

    for k, v in updates.items():
        os.environ[k] = v

    return True, slot_num, note


def remove_env_bot_slot(
    target_slot: int,
    old_token: str = "",
    env_path: Optional[str] = None,
) -> tuple[bool, str]:
    """Atomically clear/remove a bot slot from .env while preserving slot layout."""
    path = env_path or DEFAULT_ENV_FILE
    if not os.path.exists(path):
        return True, "Removed (no .env file present)"

    try:
        with open(path, "r", encoding="utf-8") as f:
            raw_text = f.read()
    except Exception as e:
        return False, f"Failed reading .env: {e}"

    env_map = _read_env_map(path)
    slot_num = int(target_slot)
    norm_old = _norm_token(old_token)
    updates: dict[str, str] = {}
    cleared: list[str] = []

    for prefix in ("BOT_TOKEN", "BOT_USERNAME", "CHANNEL_ID", "CHANNEL_USERNAME", "MAX_MESSAGE_ID", "MIN_MESSAGE_ID"):
        k = f"{prefix}_{slot_num}"
        if k in env_map:
            updates[k] = ""
            if prefix == "BOT_TOKEN":
                cleared.append(k)

    tokens_list = _split_bot_tokens(env_map.get("BOT_TOKENS", ""))
    if tokens_list and (norm_old in tokens_list or (0 <= slot_num - 1 < len(tokens_list) and not cleared)):
        if norm_old and norm_old in tokens_list:
            new_list = [t for t in tokens_list if t != norm_old]
        else:
            new_list = [t for i, t in enumerate(tokens_list) if i != (slot_num - 1)]
        updates["BOT_TOKENS"] = ",".join(new_list)
        cleared.append("BOT_TOKENS")

    single_tok = _norm_token(env_map.get("BOT_TOKEN", ""))
    if single_tok and (
        (norm_old and single_tok == norm_old)
        or (slot_num == 1 and not cleared)
    ):
        updates["BOT_TOKEN"] = ""
        if "BOT_USERNAME" in env_map:
            updates["BOT_USERNAME"] = ""
        cleared.append("BOT_TOKEN")

    if not updates:
        return True, f"Slot #{slot_num} was already empty in .env"

    new_content = _replace_or_append_env_assignments(raw_text, updates)
    tmp_path = f"{path}.tmp"
    try:
        with open(tmp_path, "w", encoding="utf-8") as f:
            f.write(new_content)
        os.replace(tmp_path, path)
    except Exception as e:
        try:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
        except Exception:
            pass
        return False, f"Failed writing .env: {e}"

    for k, v in updates.items():
        if v:
            os.environ[k] = v
        else:
            os.environ.pop(k, None)

    return True, f"Cleared {', '.join(cleared) or f'Slot #{slot_num}'}"


def upsert_bot_in_working_list(
    new_username: str,
    old_username: str = "",
    tag: str = "",
    working_bots_path: Optional[str] = None,
    default_data: Optional[dict] = None,
    emojis_pool: Optional[list[str]] = None,
) -> tuple[str, str]:
    """Atomically replace @old_username with @new_username (or append @new_username) in working_bots.json."""
    path = working_bots_path or WORKING_BOTS_FILE
    new_clean = str(new_username or "").strip().lstrip("@")
    old_clean = str(old_username or "").strip().lstrip("@")
    if old_clean == "(unknown)":
        old_clean = ""
    if not new_clean:
        return "skipped", ""
    if is_broadcast_only_bot_username(new_clean):
        return "skipped", ""

    pool = list(emojis_pool or DEFAULT_BOT_EMOJIS)
    data: dict
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception as e:
            logger.warning("[Fleet] Could not read %s for upsert: %s", path, e)
            return "error", ""
    else:
        data = copy.deepcopy(default_data) if isinstance(default_data, dict) else {
            "header": "🎬 Main Channel & Backup Bots:",
            "bots": [],
            "channel_link": "",
            "footer": "",
            "seen_users": [],
        }

    bots = data.get("bots")
    if not isinstance(bots, list):
        bots = []
        data["bots"] = bots

    new_at = f"@{new_clean}"
    new_idx = None
    old_idx = None
    used_tags: set[str] = set()
    for idx, entry in enumerate(bots):
        if not isinstance(entry, dict):
            continue
        used_tags.add(str(entry.get("tag", "") or ""))
        u = str(entry.get("username", "") or "").strip().lstrip("@").lower()
        if u == new_clean.lower() and new_idx is None:
            new_idx = idx
        elif old_clean and u == old_clean.lower() and old_idx is None:
            old_idx = idx

    chosen_tag = tag.strip() if tag and tag.strip() else ""
    action = "already_present"

    if old_idx is not None:
        old_entry = bots[old_idx]
        inherited_tag = str(old_entry.get("tag", "") or "")
        if not chosen_tag:
            chosen_tag = inherited_tag or next((e for e in pool if e not in used_tags), pool[len(bots) % len(pool)])
        if new_idx is not None:
            # New username already exists elsewhere: remove the banned old entry cleanly
            if tag and tag.strip():
                bots[new_idx]["tag"] = chosen_tag
            else:
                chosen_tag = str(bots[new_idx].get("tag", "") or chosen_tag)
            bots.pop(old_idx)
            action = "replaced"
        else:
            bots[old_idx]["username"] = new_at
            bots[old_idx]["tag"] = chosen_tag
            action = "replaced"
    elif new_idx is not None:
        if chosen_tag:
            if bots[new_idx].get("tag") != chosen_tag:
                bots[new_idx]["tag"] = chosen_tag
                action = "updated"
        else:
            chosen_tag = str(bots[new_idx].get("tag", "") or "")
    else:
        if not chosen_tag:
            chosen_tag = next((e for e in pool if e not in used_tags), pool[len(bots) % len(pool)])
        bots.append({"username": new_at, "tag": chosen_tag})
        action = "added"

    if action == "already_present":
        return action, chosen_tag

    tmp_path = f"{path}.tmp"
    try:
        parent = os.path.dirname(path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        os.replace(tmp_path, path)
        logger.info("[Fleet] working_bots.json %s %s (%s)", action, new_at, chosen_tag)
        return action, chosen_tag
    except Exception as e:
        logger.error("[Fleet] Failed writing %s: %s", path, e)
        try:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
        except Exception:
            pass
        return "error", ""


async def _open_fleet_db(db_path: str) -> aiosqlite.Connection:
    """Open a WAL-mode connection to premium_shared.db with busy timeout."""
    parent = os.path.dirname(db_path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    db = await aiosqlite.connect(db_path, timeout=15.0)
    await db.execute("PRAGMA journal_mode=WAL")
    await db.execute("PRAGMA busy_timeout=10000")
    return db


async def ensure_fleet_tables(db_path: str) -> None:
    """Ensure fleet_status and fleet_commands coordination tables exist."""
    if not db_path:
        return
    db = await _open_fleet_db(db_path)
    try:
        await db.executescript(
            """
            CREATE TABLE IF NOT EXISTS fleet_status (
                slot INTEGER PRIMARY KEY,
                token_masked TEXT NOT NULL,
                username TEXT DEFAULT '',
                status TEXT DEFAULT 'unknown',
                last_error TEXT DEFAULT '',
                started_at TEXT DEFAULT '',
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS fleet_commands (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                cmd_type TEXT NOT NULL,
                slot INTEGER NOT NULL,
                old_token TEXT DEFAULT '',
                old_username TEXT DEFAULT '',
                new_token TEXT NOT NULL,
                new_username TEXT DEFAULT '',
                status TEXT DEFAULT 'pending',
                requested_by INTEGER DEFAULT 0,
                result_msg TEXT DEFAULT '',
                created_at TEXT NOT NULL,
                processed_at TEXT DEFAULT ''
            );

            CREATE INDEX IF NOT EXISTS idx_fleet_commands_status
                ON fleet_commands(status, id);
            """
        )
        async with db.execute("PRAGMA table_info(fleet_commands)") as cur:
            cols = {row[1] for row in await cur.fetchall()}
        if "extra_json" not in cols:
            await db.execute("ALTER TABLE fleet_commands ADD COLUMN extra_json TEXT DEFAULT ''")
        await db.commit()
    finally:
        await db.close()


async def get_fleet_status_rows(db_path: str) -> list[dict]:
    """Read live fleet slot snapshots from premium_shared.db."""
    if not db_path or not os.path.exists(db_path):
        return []
    try:
        db = await _open_fleet_db(db_path)
        try:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='fleet_status'"
            ) as cur:
                if not await cur.fetchone():
                    return []
            async with db.execute(
                "SELECT slot, token_masked, username, status, last_error, started_at, updated_at "
                "FROM fleet_status ORDER BY slot ASC"
            ) as cur:
                rows = await cur.fetchall()
                return [dict(r) for r in rows]
        finally:
            await db.close()
    except Exception as e:
        logger.debug("[Fleet] get_fleet_status_rows error: %s", e)
        return []


async def is_fleet_process_alive(
    db_path: str,
    max_age_seconds: int = FLEET_HEARTBEAT_STALE_SECONDS,
) -> bool:
    """Return True if video69_bot.py updated fleet_status within max_age_seconds."""
    rows = await get_fleet_status_rows(db_path)
    if not rows:
        return False
    now = _now_utc()
    for row in rows:
        raw_ts = str(row.get("updated_at") or "").strip()
        if not raw_ts:
            continue
        try:
            dt = datetime.fromisoformat(raw_ts.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            if (now - dt).total_seconds() <= max_age_seconds:
                return True
        except Exception:
            continue
    return False


async def _merged_fleet_view(db_path: str, env_path: Optional[str] = None) -> list[dict]:
    """Combine .env slot configs with fleet_status DB snapshots."""
    configs = load_bot_configs_from_env_file(env_path)
    db_rows = {int(r["slot"]): r for r in await get_fleet_status_rows(db_path)}

    all_slots = sorted({int(c["slot"]) for c in configs} | set(db_rows.keys()))
    cfg_by_slot = {int(c["slot"]): c for c in configs}

    merged: list[dict] = []
    for s in all_slots:
        c = cfg_by_slot.get(s, {})
        r = db_rows.get(s, {})
        token = str(c.get("token") or "")
        masked = str(c.get("masked") or c.get("masked_token") or r.get("token_masked") or mask_token(token))
        uname = str(r.get("username") or c.get("hint_username") or "").strip().lstrip("@")
        if not uname and token:
            uname = await _lookup_cached_username(token, db_path)
        merged.append({
            "slot": s,
            "token": token,
            "masked_token": masked,
            "username": uname,
            "status": str(r.get("status") or ("configured" if token else "unknown")),
            "last_error": str(r.get("last_error") or ""),
            "updated_at": str(r.get("updated_at") or ""),
            "channel_identifier": c.get("channel_identifier"),
            "max_message_id": c.get("max_message_id"),
        })
    return merged


async def resolve_target_slot(
    target: str,
    db_path: str,
    env_path: Optional[str] = None,
) -> tuple[Optional[dict], list[dict], str]:
    """Resolve a user-supplied slot identifier (#4, 4, @old_bot, or token/mask) to a fleet slot."""
    merged = await _merged_fleet_view(db_path, env_path=env_path)
    if not merged:
        return None, [], "No bot slots found in .env or fleet_status."

    raw = str(target or "").strip()
    if not raw:
        return None, merged, "Target slot or @bot_username is required."

    # 1. Numeric slot (#4, 4, slot4, slot#4)
    slot_m = re.fullmatch(r"(?:slot\s*#?|#)?(\d+)", raw, flags=re.IGNORECASE)
    if slot_m:
        want_slot = int(slot_m.group(1))
        for row in merged:
            if row["slot"] == want_slot:
                return row, merged, ""
        avail = ", ".join(f"#{r['slot']}" for r in merged)
        return None, merged, f"Slot #{want_slot} not found. Available slots: {avail}"

    # 2. Username match (@bot or bot)
    clean_uname = raw.lstrip("@").lower()
    for row in merged:
        if row["username"] and row["username"].lower() == clean_uname:
            return row, merged, ""

    # Fallback lookup in bot_tokens table (in case a slot started banned without fleet_status username)
    if db_path and os.path.exists(db_path):
        try:
            db = await _open_fleet_db(db_path)
            try:
                async with db.execute(
                    "SELECT token FROM bot_tokens WHERE LOWER(LTRIM(bot_username, '@')) = ? LIMIT 1",
                    (clean_uname,),
                ) as cur:
                    bt_row = await cur.fetchone()
                    if bt_row and bt_row[0]:
                        norm_bt = _norm_token(bt_row[0])
                        for row in merged:
                            if row["token"] and _norm_token(row["token"]) == norm_bt:
                                return row, merged, ""
            finally:
                await db.close()
        except Exception:
            pass

    # 3. Full token, masked token, or unique token prefix
    norm_raw = _norm_token(raw)
    for row in merged:
        if row["token"] and norm_raw and (_norm_token(row["token"]) == norm_raw or (len(norm_raw) >= 8 and _norm_token(row["token"]).startswith(norm_raw))):
            return row, merged, ""
        if row["masked_token"] and row["masked_token"].lower() == raw.lower():
            return row, merged, ""

    return None, merged, f"Could not find bot slot matching '{raw}'."


async def enqueue_fleet_command(
    db_path: str,
    cmd_type: str,
    slot: int,
    old_token: str = "",
    old_username: str = "",
    new_token: str = "",
    new_username: str = "",
    requested_by: int = 0,
    extra: Optional[dict] = None,
) -> int:
    """Queue a live fleet management command (replace_token, add_bot, remove_bot) in SQLite."""
    await ensure_fleet_tables(db_path)
    now_iso = _now_utc().isoformat()
    extra_str = json.dumps(extra) if extra else ""
    db = await _open_fleet_db(db_path)
    try:
        await db.execute(
            "UPDATE fleet_commands SET status='superseded', result_msg=?, "
            "old_token=?, new_token=?, processed_at=? "
            "WHERE slot=? AND status='pending'",
            (
                f"Superseded by newer {cmd_type}",
                mask_token(old_token) if old_token else "",
                mask_token(new_token) if new_token else "",
                now_iso,
                int(slot),
            ),
        )
        cur = await db.execute(
            """
            INSERT INTO fleet_commands
                (cmd_type, slot, old_token, old_username, new_token, new_username, status, requested_by, extra_json, created_at)
            VALUES (?, ?, ?, ?, ?, ?, 'pending', ?, ?, ?)
            """,
            (
                str(cmd_type),
                int(slot),
                mask_token(old_token) if old_token else "",
                str(old_username or "").strip().lstrip("@"),
                _norm_token(new_token) if new_token else "",
                str(new_username or "").strip().lstrip("@"),
                int(requested_by or 0),
                extra_str,
                now_iso,
            ),
        )
        await db.commit()
        return int(cur.lastrowid or 0)
    finally:
        await db.close()


async def enqueue_replace_token_command(
    db_path: str,
    slot: int,
    old_token: str,
    old_username: str,
    new_token: str,
    new_username: str = "",
    requested_by: int = 0,
) -> int:
    """Queue a live hot-swap command in premium_shared.db for BotFleetManager."""
    return await enqueue_fleet_command(
        db_path=db_path,
        cmd_type="replace_token",
        slot=slot,
        old_token=old_token,
        old_username=old_username,
        new_token=new_token,
        new_username=new_username,
        requested_by=requested_by,
    )


async def enqueue_add_bot_command(
    db_path: str,
    slot: int,
    new_token: str,
    new_username: str = "",
    channel_id: Optional[int] = None,
    max_message_id: Optional[int] = None,
    requested_by: int = 0,
) -> int:
    """Queue a live add_bot command in premium_shared.db."""
    extra = {}
    if channel_id is not None:
        extra["channel_id"] = int(channel_id)
    if max_message_id is not None:
        extra["max_message_id"] = int(max_message_id)
    return await enqueue_fleet_command(
        db_path=db_path,
        cmd_type="add_bot",
        slot=slot,
        new_token=new_token,
        new_username=new_username,
        requested_by=requested_by,
        extra=extra or None,
    )


async def enqueue_remove_bot_command(
    db_path: str,
    slot: int,
    old_token: str = "",
    old_username: str = "",
    requested_by: int = 0,
) -> int:
    """Queue a live remove_bot command in premium_shared.db."""
    return await enqueue_fleet_command(
        db_path=db_path,
        cmd_type="remove_bot",
        slot=slot,
        old_token=old_token,
        old_username=old_username,
        requested_by=requested_by,
    )


async def delete_fleet_status_slot(db_path: str, slot: int) -> None:
    """Delete a slot row from fleet_status when removing an offline bot."""
    if not db_path or not os.path.exists(db_path):
        return
    try:
        db = await _open_fleet_db(db_path)
        try:
            await db.execute("DELETE FROM fleet_status WHERE slot = ?", (int(slot),))
            await db.commit()
        finally:
            await db.close()
    except Exception:
        pass


async def format_fleet_status_from_db(
    db_path: str,
    env_path: Optional[str] = None,
) -> str:
    """Format an HTML fleet overview message for Admin Bot (/fleet / /managebots)."""
    merged = await _merged_fleet_view(db_path, env_path=env_path)
    if not merged:
        return "⚠️ No bot slots configured in <code>.env</code> yet."

    alive = await is_fleet_process_alive(db_path)
    status_icons = {
        "running": "🟢 RUNNING",
        "starting": "🟡 STARTING",
        "degraded": "🟠 DEGRADED",
        "conflict": "⚠️ CONFLICT",
        "dead": "🔴 DEAD",
        "banned": "🚨 BANNED",
        "stopped": "⏹️ STOPPED",
        "configured": "⚪ NOT RUNNING",
    }

    lines = [
        f"🤖 <b>FLEET STATUS ({sum(1 for r in merged if r['status'] == 'running')}/{len(merged)} active)</b>",
        f"📡 <b>Script Heartbeat:</b> {'🟢 Online' if alive else '🔴 Offline / Stale'}",
        "━━━━━━━━━━━━━━━━━━━━",
    ]
    for r in merged:
        icon = status_icons.get(r["status"], f"⚪ {r['status'].upper()}")
        uname = f"@{r['username']}" if r["username"] else "(unknown)"
        is_bc_only = is_broadcast_only_bot_username(r.get("username"))
        bc_tag = " 📣[Broadcast Only]" if is_bc_only else ""
        ch_info = "" if is_bc_only else (f" | ch=<code>{html.escape(str(r['channel_identifier']))}</code>" if r.get("channel_identifier") is not None else "")
        max_info = "" if is_bc_only else (f" | max=<code>{r['max_message_id']}</code>" if r.get("max_message_id") is not None else "")
        err_part = f"\n   ↳ <i>{html.escape(r['last_error'][:90])}</i>" if r["last_error"] else ""
        lines.append(
            f"<b>#{r['slot']}</b> {html.escape(uname)}{bc_tag} — {icon} | <code>{html.escape(r['masked_token'])}</code>{ch_info}{max_info}{err_part}"
        )

    lines.append("━━━━━━━━━━━━━━━━━━━━")
    lines.append("💡 Manage live: <code>/managebots</code> or <code>/replacetoken &lt;slot|@bot&gt; &lt;token&gt;</code>")
    return "\n".join(lines)


@dataclass
class BotSlotState:
    slot: int
    token: str
    masked_token: str
    hint_username: str = ""
    username: str = ""
    channel_id: Optional[int] = None
    channel_username: str = ""
    channel_identifier: object = None
    min_message_id: int = 1
    max_message_id: int = 10
    broadcast_only: bool = False
    bot_id: Optional[int] = None
    application: object = None
    status: str = "starting"  # starting | running | degraded | dead | banned | conflict | stopped
    started_at: Optional[datetime] = None
    last_ok_at: Optional[datetime] = None
    consecutive_failures: int = 0
    last_error: str = ""
    alerted_kind: Optional[str] = None  # None | 'banned' | 'dead' | 'conflict'
    _lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    @property
    def display_username(self) -> str:
        uname = (self.username or self.hint_username).strip().lstrip("@")
        return f"@{uname}" if uname else "(unknown)"

    @property
    def is_broadcast_only(self) -> bool:
        return bool(self.broadcast_only or is_broadcast_only_bot_username(self.username or self.hint_username))


class BotFleetManager:
    """Orchestrates N bot Applications cleanly with health probing & Admin Bot alerts."""

    def __init__(
        self,
        configs: list[dict],
        shared_db_path: Optional[str] = None,
        working_bots_path: Optional[str] = None,
        check_interval: Optional[int] = None,
        max_transient_failures: Optional[int] = None,
        session_getter: Optional[Callable[[], Awaitable[aiohttp.ClientSession]]] = None,
    ):
        self.slots: list[BotSlotState] = [
            BotSlotState(
                slot=cfg["slot"],
                token=cfg["token"],
                masked_token=cfg["masked"],
                hint_username=cfg.get("hint_username", ""),
                username=cfg.get("hint_username", ""),
                channel_id=cfg.get("channel_id"),
                channel_username=cfg.get("channel_username", ""),
                channel_identifier=cfg.get("channel_identifier"),
                min_message_id=int(cfg.get("min_message_id") or 1),
                max_message_id=int(cfg.get("max_message_id") or 10),
                broadcast_only=bool(cfg.get("broadcast_only", False)),
            )
            for cfg in configs
        ]
        self._by_token: dict[str, BotSlotState] = {s.token: s for s in self.slots}
        self.shared_db_path = shared_db_path
        self.working_bots_path = working_bots_path or WORKING_BOTS_FILE
        self.check_interval = HEALTH_CHECK_INTERVAL if check_interval is None else check_interval
        self.max_transient_failures = (
            HEALTH_MAX_FAILS if max_transient_failures is None else max_transient_failures
        )
        self._session_getter = session_getter
        self._stop_event = asyncio.Event()
        self._monitor_task: Optional[asyncio.Task] = None
        self._command_task: Optional[asyncio.Task] = None
        self._start_single_bot_fn = None
        self._boot_iso: str = _now_utc().isoformat()

    def get_slot_by_token(self, token: Optional[str]) -> Optional[BotSlotState]:
        """Look up a managed BotSlotState by bot token."""
        if not token:
            return None
        return self._by_token.get(_norm_token(token))

    async def _get_session(self) -> Optional[aiohttp.ClientSession]:
        if self._session_getter:
            try:
                return await self._session_getter()
            except Exception:
                pass
        return None

    async def _enrich_username(self, slot: BotSlotState) -> None:
        if not slot.username and slot.hint_username:
            slot.username = slot.hint_username
        if not slot.username:
            cached = await _lookup_cached_username(slot.token, self.shared_db_path)
            if cached:
                slot.username = cached

    async def stop_slot(self, slot: BotSlotState) -> None:
        """Stop a single bot slot's updater and application cleanly without affecting others."""
        app = slot.application
        if not app:
            return
        try:
            if getattr(app, "updater", None) and app.updater.running:
                await app.updater.stop()
        except Exception as e:
            logger.debug("[Fleet] Bot #%d updater stop note: %s", slot.slot, e)
        try:
            if getattr(app, "running", False):
                await app.stop()
        except Exception as e:
            logger.debug("[Fleet] Bot #%d app stop note: %s", slot.slot, e)
        try:
            await app.shutdown()
        except Exception as e:
            logger.debug("[Fleet] Bot #%d app shutdown note: %s", slot.slot, e)
        slot.application = None

    def active_count(self) -> int:
        return sum(1 for s in self.slots if s.status in ("running", "degraded"))

    async def _stop_and_alert_banned(self, slot: BotSlotState, exc: BaseException, reason_label: str) -> None:
        async with slot._lock:
            if slot.alerted_kind == "banned":
                await self.stop_slot(slot)
                return

            await self._enrich_username(slot)
            slot.status = "banned"
            slot.last_error = str(exc)[:300]
            slot.alerted_kind = "banned"

            await self.stop_slot(slot)

            candidates = [u for u in (slot.username, slot.hint_username) if u]
            removed = remove_bot_from_working_list(candidates, self.working_bots_path)
            wb_status = (
                f"Removed {', '.join(removed)}"
                if removed
                else "Not present in working_bots.json"
            )

            now_ist = (_now_utc() + _IST_OFFSET).strftime("%d %b %Y, %I:%M %p IST")
            alert_html = (
                f"🚨 <b>BOT {html.escape(reason_label)} ALERT</b>\n"
                "━━━━━━━━━━━━━━━━━━━━\n"
                f"🤖 <b>Bot Slot:</b> #{slot.slot}\n"
                f"🔖 <b>Username:</b> {html.escape(slot.display_username)}\n"
                f"🔑 <b>Token:</b> <code>{html.escape(slot.masked_token)}</code>\n"
                f"❌ <b>Status:</b> {html.escape(reason_label)}\n"
                f"📝 <b>Error:</b> <code>{html.escape(str(exc)[:180])}</code>\n"
                f"🗑️ <b>working_bots.json:</b> {html.escape(wb_status)}\n"
                f"📊 <b>Fleet Active:</b> {self.active_count()}/{len(self.slots)} bots\n"
                f"⏰ <b>Time:</b> {now_ist}\n"
                "━━━━━━━━━━━━━━━━━━━━\n"
                f"💡 Replace live: <code>/replacetoken {slot.slot} &lt;NEW_BOT_TOKEN&gt;</code>"
            )
            sess = await self._get_session()
            await send_admin_bot_alert(alert_html, session=sess)
            logger.error(
                "🚨 [Fleet] Bot #%d (%s) %s: %s",
                slot.slot,
                slot.display_username,
                reason_label,
                exc,
            )

    async def _record_transient_failure(self, slot: BotSlotState, exc: BaseException, label: str) -> None:
        async with slot._lock:
            if slot.status in ("banned", "stopped"):
                return
            await self._enrich_username(slot)
            slot.consecutive_failures += 1
            slot.last_error = str(exc)[:300]

            if label == "POLLING CONFLICT":
                slot.status = "conflict"
                if slot.consecutive_failures >= self.max_transient_failures and slot.alerted_kind != "conflict":
                    slot.alerted_kind = "conflict"
                    alert_html = (
                        "⚠️ <b>BOT POLLING CONFLICT ALERT</b>\n"
                        "━━━━━━━━━━━━━━━━━━━━\n"
                        f"🤖 <b>Bot Slot:</b> #{slot.slot} ({html.escape(slot.display_username)})\n"
                        f"🔑 <b>Token:</b> <code>{html.escape(slot.masked_token)}</code>\n"
                        f"📝 <b>Error:</b> <code>{html.escape(str(exc)[:180])}</code>\n"
                        "💡 Another script/server may be polling the same token."
                    )
                    sess = await self._get_session()
                    await send_admin_bot_alert(alert_html, session=sess)
                return

            slot.status = "degraded" if slot.consecutive_failures < self.max_transient_failures else "dead"
            if slot.consecutive_failures >= self.max_transient_failures and slot.alerted_kind != "dead":
                slot.alerted_kind = "dead"
                now_ist = (_now_utc() + _IST_OFFSET).strftime("%d %b %Y, %I:%M %p IST")
                alert_html = (
                    "🔴 <b>BOT DEAD / UNREACHABLE ALERT</b>\n"
                    "━━━━━━━━━━━━━━━━━━━━\n"
                    f"🤖 <b>Bot Slot:</b> #{slot.slot}\n"
                    f"🔖 <b>Username:</b> {html.escape(slot.display_username)}\n"
                    f"🔑 <b>Token:</b> <code>{html.escape(slot.masked_token)}</code>\n"
                    f"❌ <b>Status:</b> DEAD ({slot.consecutive_failures} consecutive failed checks)\n"
                    f"📝 <b>Last Error:</b> <code>{html.escape(str(exc)[:180])}</code>\n"
                    f"📊 <b>Fleet Active:</b> {self.active_count()}/{len(self.slots)} bots\n"
                    f"⏰ <b>Time:</b> {now_ist}"
                )
                sess = await self._get_session()
                await send_admin_bot_alert(alert_html, session=sess)
                logger.error(
                    "🔴 [Fleet] Bot #%d (%s) DEAD after %d failures: %s",
                    slot.slot,
                    slot.display_username,
                    slot.consecutive_failures,
                    exc,
                )

    async def handle_bot_error(self, slot: BotSlotState, exc: BaseException, from_get_me: bool = False) -> None:
        """Route a bot exception to immediate ban-shutdown or transient failure tracking."""
        label, is_fatal = classify_bot_error(exc, from_get_me=from_get_me)
        if label == "USER_ERROR":
            return
        if is_fatal:
            await self._stop_and_alert_banned(slot, exc, label)
        else:
            await self._record_transient_failure(slot, exc, label)
        await self._sync_fleet_status_db()

    def make_polling_error_callback(self, slot: BotSlotState) -> Callable[[Exception], None]:
        """Return a non-async PTB error_callback for updater.start_polling()."""
        def _on_polling_error(err) -> None:
            label, is_fatal = classify_bot_error(err, from_get_me=False)
            if is_fatal or label == "POLLING CONFLICT":
                try:
                    loop = asyncio.get_running_loop()
                    loop.create_task(self.handle_bot_error(slot, err, from_get_me=False))
                except RuntimeError:
                    pass
        return _on_polling_error

    def make_app_error_handler(self, slot: BotSlotState):
        """Return a PTB application.add_error_handler coroutine."""
        async def _on_app_error(update, context) -> None:
            err = getattr(context, "error", None)
            if not err:
                return
            label, is_fatal = classify_bot_error(err, from_get_me=False)
            if is_fatal:
                await self.handle_bot_error(slot, err, from_get_me=False)
            elif label != "USER_ERROR":
                logger.warning("[Fleet] Bot #%d (%s) handler error: %s", slot.slot, slot.display_username, err)
        return _on_app_error

    async def check_slot_health(self, slot: BotSlotState) -> None:
        """Probe one active bot slot via get_me() and polling state."""
        if slot.status in ("banned", "stopped", "starting") or not slot.application:
            return

        app = slot.application
        try:
            # Verify polling did not silently terminate
            if not getattr(app, "running", False) or (
                getattr(app, "updater", None) and not app.updater.running
            ):
                raise RuntimeError("Polling/Application stopped unexpectedly")

            me = await asyncio.wait_for(app.bot.get_me(), timeout=15.0)
            if me and me.username:
                slot.username = me.username.lstrip("@")
                slot.bot_id = me.id

            was_alerted = slot.alerted_kind in ("dead", "conflict")
            slot.consecutive_failures = 0
            slot.last_error = ""
            slot.last_ok_at = _now_utc()
            slot.status = "running"

            if was_alerted:
                slot.alerted_kind = None
                alert_html = (
                    "✅ <b>BOT RECOVERED</b>\n"
                    "━━━━━━━━━━━━━━━━━━━━\n"
                    f"🤖 <b>Bot Slot:</b> #{slot.slot} ({html.escape(slot.display_username)})\n"
                    f"📊 <b>Fleet Active:</b> {self.active_count()}/{len(self.slots)} bots"
                )
                sess = await self._get_session()
                await send_admin_bot_alert(alert_html, session=sess)
                logger.info("✅ [Fleet] Bot #%d (%s) recovered", slot.slot, slot.display_username)

            await self._sync_fleet_status_db()

        except Exception as exc:
            await self.handle_bot_error(slot, exc, from_get_me=True)

    async def _sync_fleet_status_db(self) -> None:
        """Persist current fleet slot snapshots and heartbeat into premium_shared.db."""
        db_path = self.shared_db_path or _get_shared_db_path()
        if not db_path:
            return
        try:
            await ensure_fleet_tables(db_path)
            now_iso = _now_utc().isoformat()
            db = await _open_fleet_db(db_path)
            try:
                for slot in list(self.slots):
                    uname = (slot.username or slot.hint_username or "").strip().lstrip("@")
                    started_iso = slot.started_at.isoformat() if slot.started_at else ""
                    await db.execute(
                        """
                        INSERT INTO fleet_status
                            (slot, token_masked, username, status, last_error, started_at, updated_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(slot) DO UPDATE SET
                            token_masked=excluded.token_masked,
                            username=excluded.username,
                            status=excluded.status,
                            last_error=excluded.last_error,
                            started_at=excluded.started_at,
                            updated_at=excluded.updated_at
                        """,
                        (
                            int(slot.slot),
                            slot.masked_token,
                            uname,
                            slot.status,
                            (slot.last_error or "")[:300],
                            started_iso,
                            now_iso,
                        ),
                    )
                active_slot_nums = [int(s.slot) for s in self.slots]
                if active_slot_nums:
                    ph = ",".join("?" for _ in active_slot_nums)
                    await db.execute(f"DELETE FROM fleet_status WHERE slot NOT IN ({ph})", active_slot_nums)
                else:
                    await db.execute("DELETE FROM fleet_status")
                await db.commit()
            finally:
                await db.close()
        except Exception as e:
            logger.debug("[Fleet] _sync_fleet_status_db error: %s", e)

    async def _supersede_pending_commands(self, up_to_iso: str) -> None:
        """Mark stale pre-boot pending fleet commands as superseded."""
        db_path = self.shared_db_path or _get_shared_db_path()
        if not db_path or not os.path.exists(db_path):
            return
        try:
            await ensure_fleet_tables(db_path)
            now_iso = _now_utc().isoformat()
            db = await _open_fleet_db(db_path)
            try:
                await db.execute(
                    "UPDATE fleet_commands SET status='superseded', "
                    "result_msg='Superseded by fleet startup (.env reload)', processed_at=? "
                    "WHERE status='pending' AND created_at <= ?",
                    (now_iso, up_to_iso),
                )
                await db.commit()
            finally:
                await db.close()
        except Exception as e:
            logger.debug("[Fleet] _supersede_pending_commands error: %s", e)

    async def replace_slot_token(
        self,
        slot_num: int,
        new_token: str,
        new_username: str = "",
        start_fn: Optional[Callable[[BotSlotState, "BotFleetManager"], Awaitable[None]]] = None,
    ) -> tuple[bool, str]:
        """Hot-swap a single bot slot's token cleanly without restarting sibling bots."""
        target: Optional[BotSlotState] = next((s for s in self.slots if s.slot == int(slot_num)), None)
        if target is None:
            return False, f"Slot #{slot_num} not found in running fleet."

        norm_new = _norm_token(new_token)
        if not _TOKEN_FORMAT_RE.match(norm_new):
            return False, "Invalid Telegram bot token format."

        for other in self.slots:
            if other.slot != target.slot and _norm_token(other.token) == norm_new and other.status not in ("banned", "stopped"):
                return False, f"Token already active in Slot #{other.slot} ({other.display_username})."

        boot_fn = start_fn or getattr(self, "_start_single_bot_fn", None)
        if boot_fn is None:
            return False, "Fleet start handler not initialized."

        start_exc: Optional[Exception] = None
        old_display = target.display_username

        async with target._lock:
            old_norm = _norm_token(target.token)
            if old_norm == norm_new and target.status == "running" and target.application:
                return True, f"Slot #{target.slot} is already running with {target.display_username}"

            await self.stop_slot(target)

            if old_norm and self._by_token.get(old_norm) is target:
                self._by_token.pop(old_norm, None)
            self._by_token[norm_new] = target

            clean_new_uname = str(new_username or "").strip().lstrip("@")
            target.token = norm_new
            target.masked_token = mask_token(norm_new)
            target.hint_username = clean_new_uname
            target.username = clean_new_uname
            target.bot_id = None
            target.application = None
            target.status = "starting"
            target.started_at = None
            target.last_ok_at = None
            target.consecutive_failures = 0
            target.last_error = ""
            target.alerted_kind = None

            os.environ[f"BOT_TOKEN_{target.slot}"] = norm_new
            if target.slot == 1 and _norm_token(os.getenv("BOT_TOKEN", "")) == old_norm:
                os.environ["BOT_TOKEN"] = norm_new

            # Refresh channel/message-range overrides from .env on disk if updated
            try:
                for env_cfg in load_bot_configs_from_env_file():
                    if int(env_cfg["slot"]) == target.slot:
                        target.channel_id = env_cfg.get("channel_id")
                        target.channel_username = env_cfg.get("channel_username", "")
                        target.channel_identifier = env_cfg.get("channel_identifier")
                        target.min_message_id = int(env_cfg.get("min_message_id") or 1)
                        target.max_message_id = int(env_cfg.get("max_message_id") or 10)
                        break
            except Exception:
                pass

            try:
                await boot_fn(target, self)
                target.status = "running"
                target.started_at = _now_utc()
                target.last_ok_at = _now_utc()
                target.consecutive_failures = 0
                target.last_error = ""
                target.alerted_kind = None
            except Exception as exc:
                start_exc = exc

        if start_exc is None:
            uname_final = (target.username or clean_new_uname).strip().lstrip("@")
            old_clean = old_display.lstrip("@") if old_display != "(unknown)" else ""
            if uname_final:
                upsert_bot_in_working_list(
                    uname_final,
                    old_username=old_clean,
                    working_bots_path=self.working_bots_path,
                )
            await self._sync_fleet_status_db()
            now_ist = (_now_utc() + _IST_OFFSET).strftime("%d %b %Y, %I:%M %p IST")
            alert_html = (
                "✅ <b>LIVE BOT HOT-SWAP COMPLETE</b>\n"
                "━━━━━━━━━━━━━━━━━━━━\n"
                f"🤖 <b>Bot Slot:</b> #{target.slot}\n"
                f"🔄 <b>Replaced:</b> {html.escape(old_display)} → <b>{html.escape(target.display_username)}</b>\n"
                f"🔑 <b>New Token:</b> <code>{html.escape(target.masked_token)}</code>\n"
                f"📊 <b>Fleet Active:</b> {self.active_count()}/{len(self.slots)} bots\n"
                f"⏰ <b>Time:</b> {now_ist}"
            )
            sess = await self._get_session()
            await send_admin_bot_alert(alert_html, session=sess)
            logger.info("✅ [Fleet] Live hot-swapped Slot #%d (%s -> %s)", target.slot, old_display, target.display_username)
            return True, f"Slot #{target.slot} live as {target.display_username}"

        label, is_fatal = classify_bot_error(start_exc, from_get_me=True)
        target.last_error = str(start_exc)[:300]
        if is_fatal:
            await self._stop_and_alert_banned(target, start_exc, label)
        else:
            async with target._lock:
                await self.stop_slot(target)
                target.status = "dead"
                target.alerted_kind = "dead"
            now_ist = (_now_utc() + _IST_OFFSET).strftime("%d %b %Y, %I:%M %p IST")
            alert_html = (
                "🔴 <b>LIVE HOT-SWAP FAILED</b>\n"
                "━━━━━━━━━━━━━━━━━━━━\n"
                f"🤖 <b>Bot Slot:</b> #{target.slot} ({html.escape(target.display_username)})\n"
                f"🔑 <b>New Token:</b> <code>{html.escape(target.masked_token)}</code>\n"
                f"❌ <b>Error ({html.escape(label)}):</b> <code>{html.escape(str(start_exc)[:180])}</code>\n"
                f"⏰ <b>Time:</b> {now_ist}"
            )
            sess = await self._get_session()
            await send_admin_bot_alert(alert_html, session=sess)
        await self._sync_fleet_status_db()
        return False, f"Slot #{target.slot} failed to start ({label}): {str(start_exc)[:180]}"

    async def add_slot_live(
        self,
        slot_num: int,
        new_token: str,
        new_username: str = "",
        channel_id: Optional[int] = None,
        max_message_id: Optional[int] = None,
        start_fn: Optional[Callable[[BotSlotState, "BotFleetManager"], Awaitable[None]]] = None,
    ) -> tuple[bool, str]:
        """Add and start a new bot slot live without restarting sibling bots."""
        existing = next((s for s in self.slots if s.slot == int(slot_num)), None)
        if existing is not None:
            return await self.replace_slot_token(
                slot_num=int(slot_num),
                new_token=new_token,
                new_username=new_username,
                start_fn=start_fn,
            )

        norm_new = _norm_token(new_token)
        if not _TOKEN_FORMAT_RE.match(norm_new):
            return False, "Invalid Telegram bot token format."

        for other in self.slots:
            if _norm_token(other.token) == norm_new and other.status not in ("banned", "stopped"):
                return False, f"Token already active in Slot #{other.slot} ({other.display_username})."

        boot_fn = start_fn or getattr(self, "_start_single_bot_fn", None)
        if boot_fn is None:
            return False, "Fleet start handler not initialized."

        # Resolve per-slot channel & max_message_id from args or .env defaults
        env_map = _read_env_map()
        env_cfgs = load_bot_configs_from_env_file()
        matched_cfg = next((c for c in env_cfgs if int(c["slot"]) == int(slot_num)), None)
        ch_id = channel_id if channel_id is not None else (matched_cfg.get("channel_id") if matched_cfg else _parse_int_opt(env_map.get("CHANNEL_ID")))
        ch_uname = str(matched_cfg.get("channel_username", "") if matched_cfg else env_map.get("CHANNEL_USERNAME", "")).strip().lstrip("@")
        ch_ident = ch_id if ch_id is not None else (matched_cfg.get("channel_identifier") if matched_cfg else (f"@{ch_uname}" if ch_uname else None))
        min_id = int(matched_cfg.get("min_message_id") or 1) if matched_cfg else max(1, _parse_int_opt(env_map.get("MIN_MESSAGE_ID"), 1) or 1)
        max_id = int(max_message_id) if max_message_id is not None else (int(matched_cfg.get("max_message_id") or 10) if matched_cfg else max(min_id, _parse_int_opt(env_map.get("MAX_MESSAGE_ID"), 10) or 10))
        clean_uname = str(new_username or "").strip().lstrip("@")

        new_slot = BotSlotState(
            slot=int(slot_num),
            token=norm_new,
            masked_token=mask_token(norm_new),
            hint_username=clean_uname,
            username=clean_uname,
            channel_id=ch_id,
            channel_username=ch_uname,
            channel_identifier=ch_ident,
            min_message_id=min_id,
            max_message_id=max_id,
            broadcast_only=is_broadcast_only_bot_username(clean_uname),
            status="starting",
        )
        self.slots.append(new_slot)
        self.slots.sort(key=lambda s: s.slot)
        self._by_token[norm_new] = new_slot

        os.environ[f"BOT_TOKEN_{new_slot.slot}"] = norm_new
        if ch_id is not None:
            os.environ[f"CHANNEL_ID_{new_slot.slot}"] = str(ch_id)
        os.environ[f"MAX_MESSAGE_ID_{new_slot.slot}"] = str(max_id)

        start_exc: Optional[Exception] = None
        async with new_slot._lock:
            try:
                await boot_fn(new_slot, self)
                new_slot.status = "running"
                new_slot.started_at = _now_utc()
                new_slot.last_ok_at = new_slot.started_at
                new_slot.consecutive_failures = 0
                new_slot.last_error = ""
                new_slot.alerted_kind = None
            except Exception as exc:
                start_exc = exc

        if start_exc is None:
            uname_final = (new_slot.username or clean_uname).strip().lstrip("@")
            if uname_final:
                upsert_bot_in_working_list(uname_final, working_bots_path=self.working_bots_path)
            await self._sync_fleet_status_db()
            now_ist = (_now_utc() + _IST_OFFSET).strftime("%d %b %Y, %I:%M %p IST")
            alert_html = (
                "✅ <b>LIVE BOT ADDED</b>\n"
                "━━━━━━━━━━━━━━━━━━━━\n"
                f"🤖 <b>Bot Slot:</b> #{new_slot.slot}\n"
                f"🔖 <b>Username:</b> {html.escape(new_slot.display_username)}\n"
                f"📡 <b>Channel:</b> <code>{html.escape(str(new_slot.channel_identifier))}</code> (max={new_slot.max_message_id})\n"
                f"📊 <b>Fleet Active:</b> {self.active_count()}/{len(self.slots)} bots\n"
                f"⏰ <b>Time:</b> {now_ist}"
            )
            sess = await self._get_session()
            await send_admin_bot_alert(alert_html, session=sess)
            logger.info("✅ [Fleet] Live added Slot #%d (%s)", new_slot.slot, new_slot.display_username)
            return True, f"Slot #{new_slot.slot} ({new_slot.display_username}) added live"

        label, is_fatal = classify_bot_error(start_exc, from_get_me=True)
        new_slot.last_error = str(start_exc)[:300]
        if is_fatal:
            await self._stop_and_alert_banned(new_slot, start_exc, label)
        else:
            async with new_slot._lock:
                await self.stop_slot(new_slot)
                new_slot.status = "dead"
                new_slot.alerted_kind = "dead"
        await self._sync_fleet_status_db()
        return False, f"Slot #{new_slot.slot} failed to start ({label}): {str(start_exc)[:180]}"

    async def remove_slot_live(self, slot_num: int) -> tuple[bool, str]:
        """Stop and remove a bot slot live without restarting sibling bots."""
        target: Optional[BotSlotState] = next((s for s in self.slots if s.slot == int(slot_num)), None)
        if target is None:
            await self._sync_fleet_status_db()
            return True, f"Slot #{slot_num} was not active (cleaned state)."

        async with target._lock:
            old_display = target.display_username
            old_clean = old_display.lstrip("@") if old_display != "(unknown)" else ""
            old_norm = _norm_token(target.token)

            await self.stop_slot(target)
            target.status = "stopped"
            target.application = None

            if old_norm and self._by_token.get(old_norm) is target:
                self._by_token.pop(old_norm, None)
            if target in self.slots:
                self.slots.remove(target)

        if old_clean:
            remove_bot_from_working_list([old_clean], self.working_bots_path)

        for prefix in ("BOT_TOKEN", "BOT_USERNAME", "CHANNEL_ID", "CHANNEL_USERNAME", "MAX_MESSAGE_ID", "MIN_MESSAGE_ID"):
            os.environ.pop(f"{prefix}_{target.slot}", None)
        if target.slot == 1 and _norm_token(os.getenv("BOT_TOKEN", "")) == old_norm:
            os.environ.pop("BOT_TOKEN", None)

        await self._sync_fleet_status_db()
        now_ist = (_now_utc() + _IST_OFFSET).strftime("%d %b %Y, %I:%M %p IST")
        alert_html = (
            "🗑️ <b>LIVE BOT REMOVED</b>\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            f"🤖 <b>Bot Slot:</b> #{target.slot}\n"
            f"🔖 <b>Username:</b> {html.escape(old_display)}\n"
            f"📊 <b>Fleet Active:</b> {self.active_count()}/{len(self.slots)} bots\n"
            f"⏰ <b>Time:</b> {now_ist}"
        )
        sess = await self._get_session()
        await send_admin_bot_alert(alert_html, session=sess)
        logger.info("🗑️ [Fleet] Live removed Slot #%d (%s)", target.slot, old_display)
        return True, f"Slot #{target.slot} ({old_display}) stopped and removed"

    async def process_pending_commands_once(self) -> int:
        """Process any pending fleet_commands rows once; returns count handled."""
        db_path = self.shared_db_path or _get_shared_db_path()
        if not db_path or not os.path.exists(db_path):
            return 0

        await ensure_fleet_tables(db_path)
        db = await _open_fleet_db(db_path)
        try:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                "SELECT id, cmd_type, slot, old_token, old_username, new_token, new_username, extra_json "
                "FROM fleet_commands WHERE status='pending' ORDER BY id ASC"
            ) as cur:
                rows = [dict(r) for r in await cur.fetchall()]
        finally:
            await db.close()

        handled = 0
        for row in rows:
            cmd_id = int(row["id"])
            ctype = str(row["cmd_type"])
            slot_num = int(row["slot"])
            extra = {}
            if row.get("extra_json"):
                try:
                    extra = json.loads(row["extra_json"]) or {}
                except Exception:
                    extra = {}

            if ctype == "replace_token":
                ok, msg = await self.replace_slot_token(
                    slot_num=slot_num,
                    new_token=str(row["new_token"]),
                    new_username=str(row.get("new_username") or ""),
                )
            elif ctype == "add_bot":
                ok, msg = await self.add_slot_live(
                    slot_num=slot_num,
                    new_token=str(row["new_token"]),
                    new_username=str(row.get("new_username") or ""),
                    channel_id=extra.get("channel_id"),
                    max_message_id=extra.get("max_message_id"),
                )
            elif ctype == "remove_bot":
                ok, msg = await self.remove_slot_live(slot_num=slot_num)
            else:
                continue

            now_iso = _now_utc().isoformat()
            db2 = await _open_fleet_db(db_path)
            try:
                await db2.execute(
                    "UPDATE fleet_commands SET status=?, result_msg=?, new_token=?, processed_at=? WHERE id=?",
                    (
                        "done" if ok else "failed",
                        msg[:300],
                        mask_token(str(row["new_token"])) if row.get("new_token") else "",
                        now_iso,
                        cmd_id,
                    ),
                )
                await db2.commit()
            finally:
                await db2.close()
            handled += 1
        return handled

    async def command_poll_loop(self) -> None:
        """Background loop polling premium_shared.db for Admin Bot hot-swap commands."""
        last_hb = 0.0
        while not self._stop_event.is_set():
            try:
                await self.process_pending_commands_once()
                now_mono = asyncio.get_running_loop().time()
                if now_mono - last_hb >= 20.0:
                    await self._sync_fleet_status_db()
                    last_hb = now_mono
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.warning("[Fleet] command_poll_loop error: %s", e)

            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=COMMAND_POLL_INTERVAL)
            except asyncio.TimeoutError:
                continue

    async def health_monitor_loop(self) -> None:
        """Periodic health check loop over all configured bot slots."""
        logger.info(
            "🩺 [Fleet] Health monitor started (bots=%d, interval=%ds, max_transient_fails=%d)",
            len(self.slots),
            self.check_interval,
            self.max_transient_failures,
        )
        while not self._stop_event.is_set():
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=self.check_interval)
                break
            except asyncio.TimeoutError:
                pass

            for slot in list(self.slots):
                if self._stop_event.is_set():
                    break
                if slot.status in ("banned", "stopped"):
                    continue
                await self.check_slot_health(slot)

    async def start_all(self, start_single_bot_fn: Callable[[BotSlotState, "BotFleetManager"], Awaitable[None]]) -> int:
        """Start every configured bot slot independently, isolating any bad/banned tokens."""
        started = 0
        startup_failures: list[tuple[BotSlotState, BaseException, str, bool]] = []

        for slot in self.slots:
            try:
                await start_single_bot_fn(slot, self)
                slot.status = "running"
                slot.started_at = _now_utc()
                slot.last_ok_at = slot.started_at
                slot.consecutive_failures = 0
                started += 1
            except Exception as exc:
                label, is_fatal = classify_bot_error(exc, from_get_me=True)
                slot.status = "banned" if is_fatal else "dead"
                await self.stop_slot(slot)
                startup_failures.append((slot, exc, label, is_fatal))

        # Send alerts after all slots settle so Fleet Active count (e.g. 9/10) is accurate
        for slot, exc, label, is_fatal in startup_failures:
            if is_fatal:
                await self._stop_and_alert_banned(slot, exc, label)
            else:
                slot.consecutive_failures = self.max_transient_failures
                slot.alerted_kind = None
                await self._record_transient_failure(slot, exc, label)

        self._start_single_bot_fn = start_single_bot_fn
        await self._supersede_pending_commands(getattr(self, "_boot_iso", _now_utc().isoformat()))
        await self._sync_fleet_status_db()

        self._monitor_task = asyncio.create_task(self.health_monitor_loop(), name="bot_fleet_health_monitor")
        self._command_task = asyncio.create_task(self.command_poll_loop(), name="bot_fleet_command_poll")
        return started

    async def stop_all(self) -> None:
        """Stop the health monitor and gracefully shut down every bot in the fleet."""
        self._stop_event.set()
        for t in (self._monitor_task, getattr(self, "_command_task", None)):
            if t and not t.done():
                t.cancel()
                try:
                    await t
                except asyncio.CancelledError:
                    pass

        for slot in self.slots:
            slot.status = "stopped"
            await self.stop_slot(slot)
        await self._sync_fleet_status_db()

    def format_status_report(self) -> str:
        """Render an HTML status summary of all bot slots for /botstatus."""
        now_ist = (_now_utc() + _IST_OFFSET).strftime("%d %b %Y, %I:%M %p IST")
        icon_map = {
            "running":  "🟢",
            "degraded": "🟡",
            "starting": "🔵",
            "dead":     "🔴",
            "banned":   "⛔",
            "conflict": "🟠",
            "stopped":  "⚫",
        }
        lines = [
            f"🤖 <b>Bot Fleet Status ({self.active_count()}/{len(self.slots)} Active)</b>",
            f"⏰ <code>{now_ist}</code>",
            "━━━━━━━━━━━━━━━━━━━━",
        ]
        for s in self.slots:
            icon = icon_map.get(s.status, "❓")
            up_str = ""
            if s.status in ("running", "degraded") and s.started_at:
                mins = int((_now_utc() - s.started_at).total_seconds() // 60)
                hrs, rem_m = divmod(mins, 60)
                up_str = f" · up {hrs}h {rem_m}m" if hrs else f" · up {rem_m}m"
            err_note = f"\n   ↳ <code>{html.escape(s.last_error[:90])}</code>" if s.last_error and s.status != "running" else ""
            bc_badge = " 📣[Broadcast Only]" if s.is_broadcast_only else ""
            lines.append(
                f"{icon} <b>#{s.slot}</b> {html.escape(s.display_username)}{bc_badge} "
                f"[<code>{html.escape(s.masked_token)}</code>] — <b>{s.status.upper()}</b>{up_str}{err_note}"
            )
        return "\n".join(lines)
