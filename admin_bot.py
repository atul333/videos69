import os
import json
import copy
import html as _html
import asyncio
from dotenv import load_dotenv
import re as _re
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    Application, CommandHandler, CallbackQueryHandler, MessageHandler,
    filters, ContextTypes
)
from telegram.request import HTTPXRequest

from bot_fleet import (
    DEFAULT_ENV_FILE,
    _get_shared_db_path,
    _norm_token,
    mask_token,
    validate_bot_token,
    resolve_target_slot,
    update_env_bot_token,
    add_env_bot_slot,
    remove_env_bot_slot,
    upsert_bot_in_working_list,
    remove_bot_from_working_list,
    enqueue_replace_token_command,
    enqueue_add_bot_command,
    enqueue_remove_bot_command,
    delete_fleet_status_slot,
    is_fleet_process_alive,
    format_fleet_status_from_db,
    _merged_fleet_view,
)
from premium_sync import (
    record_user_bot_start,
    sync_user_action_fast,
    get_recent_shared_users,
)

load_dotenv(
    dotenv_path=os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"),
    override=True,
)

ADMIN_BOT_TOKEN = "8655582748:AAEyQ7ircQeVJGOmBxiWKDkwZDfqNAUA25g"
ADMIN_USER_ID   = 7708376300  # @Deep12048


async def users_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Admin-only: /users — show starter @usernames saved across all bots in shared DB."""
    user = update.effective_user
    if not user or user.id != ADMIN_USER_ID:
        if update.message:
            await update.message.reply_text("⛔ This command is restricted to the Admin.")
        return

    total, with_uname, rows = await get_recent_shared_users(limit=25)
    lines = [
        f"👥 <b>SHARED USERS DIRECTORY</b>",
        f"📊 <b>Total Users:</b> {total} | <b>With @username:</b> {with_uname}",
        "━━━━━━━━━━━━━━━━━━━━",
    ]
    if not rows:
        lines.append("<i>No users recorded yet.</i>")
    else:
        for idx, r in enumerate(rows, start=1):
            uname = r.get("username") or "(no username)"
            fname = _html.escape(str(r.get("first_name") or ""))
            bots = _html.escape(str(r.get("bots_list") or r.get("started_bot") or "—"))
            lines.append(
                f"{idx}. <code>{r['user_id']}</code> | <b>{_html.escape(uname)}</b>"
                + (f" ({fname})" if fname else "")
                + f" — <i>{bots}</i>"
            )
    await update.message.reply_text("\n".join(lines), parse_mode='HTML')


async def fleet_status_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Show live fleet slot statuses from premium_shared.db + .env (/fleet, /botstatus)."""
    user = update.effective_user
    if not user or user.id != ADMIN_USER_ID:
        if update.message:
            await update.message.reply_text("⛔ This command is restricted to the Admin.")
        return

    db_path = _get_shared_db_path(DEFAULT_ENV_FILE)
    text_html = await format_fleet_status_from_db(db_path, env_path=DEFAULT_ENV_FILE)
    await update.message.reply_text(text_html, parse_mode='HTML')


def _managebots_menu_markup() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("📊 Check Status", callback_data="bm_refresh"),
            InlineKeyboardButton("➕ Add Bot", callback_data="bm_add"),
        ],
        [
            InlineKeyboardButton("➖ Remove Bot", callback_data="bm_rem_menu"),
            InlineKeyboardButton("🔑 Replace Token", callback_data="bm_rep_help"),
        ],
    ])


async def _execute_add_bot(raw_args_text: str, user_id: int) -> str:
    """Validate token, add bot to .env + working_bots.json, and queue live start."""
    env_path = DEFAULT_ENV_FILE
    db_path = _get_shared_db_path(env_path)
    wb_path = WORKING_BOTS_FILE

    parts = [p.strip() for p in str(raw_args_text or "").strip().split() if p.strip()]
    if not parts:
        return (
            "⚠️ <b>Missing Bot Token</b>\n\n"
            "Send: <code>&lt;BOT_TOKEN&gt; [CHANNEL_ID] [MAX_MESSAGE_ID] [EMOJI]</code>"
        )

    explicit_slot = None
    slot_m = _re.fullmatch(r"(?:slot=?#?|#)(\d+)", parts[0], flags=_re.IGNORECASE)
    if slot_m and len(parts) >= 2:
        explicit_slot = int(slot_m.group(1))
        parts = parts[1:]

    new_token = _norm_token(parts[0])
    channel_id = None
    max_message_id = None
    tag_parts = []

    for item in parts[1:]:
        if channel_id is None and item.lstrip("-").isdigit() and (item.startswith("-100") or len(item) >= 6):
            channel_id = int(item)
        elif max_message_id is None and item.isdigit() and int(item) >= 1:
            max_message_id = int(item)
        else:
            tag_parts.append(item)

    custom_tag = " ".join(tag_parts).strip()

    ok, bot_info, err_msg = await validate_bot_token(new_token)
    if not ok or not bot_info:
        return (
            f"❌ <b>Token Validation Failed</b>\n\n{_html.escape(err_msg)}\n\n"
            "No changes were made to <code>.env</code> or <code>working_bots.json</code>."
        )

    new_username = str(bot_info.get("username") or "").strip().lstrip("@")
    bot_id = bot_info.get("id", "")

    env_ok, assigned_slot, env_note = add_env_bot_slot(
        token=new_token,
        new_username=new_username,
        channel_id=channel_id,
        max_message_id=max_message_id,
        target_slot=explicit_slot,
        env_path=env_path,
    )
    if not env_ok:
        return f"❌ <b>Could Not Add Bot</b>\n\n{_html.escape(env_note)}"

    wb_action, wb_tag = upsert_bot_in_working_list(
        new_username=new_username,
        tag=custom_tag,
        working_bots_path=wb_path,
        default_data=DEFAULT_BOTS_DATA,
        emojis_pool=UNIQUE_BOT_EMOJIS,
    )

    try:
        cmd_id = await enqueue_add_bot_command(
            db_path=db_path,
            slot=assigned_slot,
            new_token=new_token,
            new_username=new_username,
            channel_id=channel_id,
            max_message_id=max_message_id,
            requested_by=user_id,
        )
        fleet_alive = await is_fleet_process_alive(db_path)
        live_line = (
            f"🚀 <b>Live Start:</b> Queued (#{cmd_id}) — bot starts in ~3s without restarting others."
            if fleet_alive
            else f"⏸️ <b>Live Start:</b> Queued (#{cmd_id}) — <i>fleet script offline; bot will run on next start.</i>"
        )
    except Exception as exc:
        live_line = f"⚠️ <b>Queue Warning:</b> Saved in .env, but DB queue failed ({_html.escape(str(exc)[:120])})."

    new_disp = f"@{new_username}" if new_username else "(no username)"
    ch_disp = str(channel_id) if channel_id is not None else "default (.env CHANNEL_ID)"
    max_disp = str(max_message_id) if max_message_id is not None else "default (.env MAX_MESSAGE_ID)"

    return (
        "✅ <b>BOT ADDED TO FLEET</b>\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        f"🤖 <b>Bot Slot:</b> #{assigned_slot}\n"
        f"🆕 <b>Bot:</b> {_html.escape(new_disp)} (ID: <code>{_html.escape(str(bot_id))}</code>)\n"
        f"🔑 <b>Token:</b> <code>{_html.escape(mask_token(new_token))}</code>\n"
        f"📡 <b>Channel ID:</b> <code>{_html.escape(ch_disp)}</code>\n"
        f"🎞️ <b>Max Msg ID:</b> <code>{_html.escape(max_disp)}</code>\n"
        f"⚙️ <b>.env:</b> {_html.escape(env_note)}\n"
        f"📋 <b>working_bots.json:</b> {_html.escape(wb_action)} ({_html.escape(wb_tag or '—')})\n"
        f"{live_line}"
    )


async def _execute_remove_bot(target_arg: str, user_id: int) -> tuple[bool, str]:
    """Remove bot from .env + working_bots.json and queue live stop in fleet."""
    env_path = DEFAULT_ENV_FILE
    db_path = _get_shared_db_path(env_path)
    wb_path = WORKING_BOTS_FILE

    slot_info, merged, resolve_err = await resolve_target_slot(target_arg, db_path=db_path, env_path=env_path)
    if not slot_info:
        return False, f"❌ {_html.escape(resolve_err)}"

    slot_num = int(slot_info["slot"])
    old_token = str(slot_info.get("token") or "")
    old_username = str(slot_info.get("username") or "").strip().lstrip("@")

    env_ok, env_note = remove_env_bot_slot(
        target_slot=slot_num,
        old_token=old_token,
        env_path=env_path,
    )
    if not env_ok:
        return False, f"❌ Failed updating <code>.env</code>: {_html.escape(env_note)}"

    removed_wb = remove_bot_from_working_list([old_username], working_bots_path=wb_path) if old_username else []

    try:
        cmd_id = await enqueue_remove_bot_command(
            db_path=db_path,
            slot=slot_num,
            old_token=old_token,
            old_username=old_username,
            requested_by=user_id,
        )
        fleet_alive = await is_fleet_process_alive(db_path)
        if not fleet_alive:
            await delete_fleet_status_slot(db_path, slot_num)
        stop_line = (
            f"🛑 <b>Live Stop:</b> Queued (#{cmd_id}) — stopping Slot #{slot_num} in ~3s without restarting others."
            if fleet_alive
            else f"⏹️ <b>Offline Cleanup:</b> Cleared from <code>.env</code> &amp; <code>fleet_status</code>."
        )
    except Exception as exc:
        stop_line = f"⚠️ <b>Queue Warning:</b> Cleared from .env, but DB queue failed ({_html.escape(str(exc)[:120])})."

    old_disp = f"@{old_username}" if old_username else f"Slot #{slot_num}"
    wb_line = f"Removed {', '.join(removed_wb)}" if removed_wb else "Not in working_bots.json"
    return True, (
        "🗑️ <b>BOT REMOVED FROM FLEET</b>\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        f"🤖 <b>Bot Slot:</b> #{slot_num}\n"
        f"🔖 <b>Bot:</b> {_html.escape(old_disp)}\n"
        f"⚙️ <b>.env:</b> {_html.escape(env_note)}\n"
        f"📋 <b>working_bots.json:</b> {_html.escape(wb_line)}\n"
        f"{stop_line}"
    )


async def _build_remove_menu_markup(db_path: str, env_path: str) -> InlineKeyboardMarkup:
    merged = await _merged_fleet_view(db_path, env_path=env_path)
    rows = []
    for r in merged:
        uname = f"@{r['username']}" if r["username"] else "(unknown)"
        status = str(r.get("status") or "").upper()
        rows.append([
            InlineKeyboardButton(
                f"🗑️ #{r['slot']} {uname} ({status})",
                callback_data=f"bm_rem_ask:{r['slot']}",
            )
        ])
    rows.append([InlineKeyboardButton("⬅️ Back to Status", callback_data="bm_refresh")])
    return InlineKeyboardMarkup(rows)


async def managebots_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Unified Admin command (/managebots) to check bot status, add bots, and remove bots."""
    user = update.effective_user
    if not user or user.id != ADMIN_USER_ID:
        if update.message:
            await update.message.reply_text("⛔ This command is restricted to the Admin.")
        return

    pending_map = context.bot_data.setdefault("managebots_pending", {})
    pending_map.pop(user.id, None)

    env_path = DEFAULT_ENV_FILE
    db_path = _get_shared_db_path(env_path)
    args = list(context.args or [])

    if not args or args[0].lower() in ("status", "check", "list", "info"):
        text_html = await format_fleet_status_from_db(db_path, env_path=env_path)
        await update.message.reply_text(
            text_html,
            parse_mode='HTML',
            reply_markup=_managebots_menu_markup(),
        )
        return

    sub = args[0].lower()
    if sub == "add":
        if len(args) < 2:
            await update.message.reply_text(
                "➕ <b>Add Bot Usage:</b>\n"
                "<code>/managebots add &lt;BOT_TOKEN&gt; [CHANNEL_ID] [MAX_MESSAGE_ID] [EMOJI]</code>\n\n"
                "<b>Example:</b>\n"
                "<code>/managebots add 8123456789:AAF... -1001234567890 5000 🔥</code>",
                parse_mode='HTML',
                reply_markup=_managebots_menu_markup(),
            )
            return
        res_html = await _execute_add_bot(" ".join(args[1:]), user.id)
        await update.message.reply_text(res_html, parse_mode='HTML', reply_markup=_managebots_menu_markup())
        return

    if sub in ("remove", "del", "delete", "rm"):
        if len(args) < 2:
            markup = await _build_remove_menu_markup(db_path, env_path)
            await update.message.reply_text(
                "🗑️ <b>Select a bot to remove:</b>\n\n"
                "<i>Or run:</i> <code>/managebots remove &lt;slot|@bot&gt;</code>",
                parse_mode='HTML',
                reply_markup=markup,
            )
            return
        _, res_html = await _execute_remove_bot(args[1], user.id)
        await update.message.reply_text(res_html, parse_mode='HTML', reply_markup=_managebots_menu_markup())
        return

    await update.message.reply_text(
        "🎛️ <b>BOT MANAGER COMMAND</b>\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "• <code>/managebots</code> — Interactive Status + Add + Remove\n"
        "• <code>/managebots status</code> — Check all bots\n"
        "• <code>/managebots add &lt;token&gt; [channel_id] [max_msg_id] [emoji]</code>\n"
        "• <code>/managebots remove &lt;slot|@bot&gt;</code>",
        parse_mode='HTML',
        reply_markup=_managebots_menu_markup(),
    )


async def managebots_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle interactive inline button clicks for /managebots."""
    query = update.callback_query
    if not query:
        return
    user = query.from_user
    if not user or user.id != ADMIN_USER_ID:
        await query.answer("⛔ Not authorized.", show_alert=True)
        return

    data = query.data or ""
    env_path = DEFAULT_ENV_FILE
    db_path = _get_shared_db_path(env_path)
    pending_map = context.bot_data.setdefault("managebots_pending", {})

    if data == "bm_refresh":
        pending_map.pop(user.id, None)
        await query.answer("🔄 Status refreshed")
        text_html = await format_fleet_status_from_db(db_path, env_path=env_path)
        try:
            await query.message.edit_text(
                text_html,
                parse_mode='HTML',
                reply_markup=_managebots_menu_markup(),
            )
        except Exception as e:
            if "Message is not modified" not in str(e):
                await context.bot.send_message(
                    chat_id=query.message.chat_id,
                    text=text_html,
                    parse_mode='HTML',
                    reply_markup=_managebots_menu_markup(),
                )
        return

    if data == "bm_add":
        pending_map[user.id] = {"action": "add_bot"}
        await query.answer()
        await query.message.edit_text(
            "➕ <b>ADD A NEW BOT LIVE</b>\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            "Send the bot details in <b>one message</b>:\n"
            "<code>&lt;BOT_TOKEN&gt; [CHANNEL_ID] [MAX_MESSAGE_ID] [EMOJI]</code>\n\n"
            "<b>With separate channel:</b>\n"
            "<code>8123456789:AAF... -1001234567890 5000 🔥</code>\n\n"
            "<b>Token only (uses default channel):</b>\n"
            "<code>8123456789:AAF...</code>\n\n"
            "Send /cancel or tap Cancel below to abort.",
            parse_mode='HTML',
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("❌ Cancel", callback_data="bm_refresh")]]),
        )
        return

    if data == "bm_rem_menu":
        pending_map.pop(user.id, None)
        await query.answer()
        markup = await _build_remove_menu_markup(db_path, env_path)
        await query.message.edit_text(
            "🗑️ <b>REMOVE A BOT</b>\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            "Tap the bot slot you want to stop and remove from <code>.env</code> + <code>working_bots.json</code>:",
            parse_mode='HTML',
            reply_markup=markup,
        )
        return

    if data.startswith("bm_rem_ask:"):
        slot_arg = data.split(":", 1)[1]
        await query.answer()
        slot_info, _, err_msg = await resolve_target_slot(slot_arg, db_path=db_path, env_path=env_path)
        if not slot_info:
            await query.message.edit_text(
                f"❌ {_html.escape(err_msg)}",
                parse_mode='HTML',
                reply_markup=_managebots_menu_markup(),
            )
            return
        uname = f"@{slot_info['username']}" if slot_info.get("username") else "(unknown)"
        confirm_kb = InlineKeyboardMarkup([
            [
                InlineKeyboardButton(f"✅ Yes, Remove #{slot_info['slot']}", callback_data=f"bm_rem_go:{slot_info['slot']}"),
                InlineKeyboardButton("❌ Cancel", callback_data="bm_refresh"),
            ]
        ])
        await query.message.edit_text(
            "⚠️ <b>CONFIRM BOT REMOVAL</b>\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            f"Stop &amp; remove <b>Slot #{slot_info['slot']}</b> ({_html.escape(uname)})?\n\n"
            "Other running bots will NOT be restarted.",
            parse_mode='HTML',
            reply_markup=confirm_kb,
        )
        return

    if data.startswith("bm_rem_go:"):
        slot_arg = data.split(":", 1)[1]
        await query.answer("Removing bot…")
        _, res_html = await _execute_remove_bot(slot_arg, user.id)
        await query.message.edit_text(
            res_html,
            parse_mode='HTML',
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Back to Bot Manager", callback_data="bm_refresh")]]),
        )
        return

    if data == "bm_rep_help":
        await query.answer()
        await query.message.edit_text(
            "🔑 <b>REPLACE BANNED BOT TOKEN</b>\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            "Use:\n"
            "<code>/replacetoken &lt;slot|@old_bot&gt; &lt;new_token&gt; [emoji]</code>\n\n"
            "<b>Example:</b>\n"
            "<code>/replacetoken 4 8123456789:AAF...</code>",
            parse_mode='HTML',
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Back to Bot Manager", callback_data="bm_refresh")]]),
        )
        return


async def cancel_managebots_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Cancel any pending /managebots prompt."""
    user = update.effective_user
    if not user or user.id != ADMIN_USER_ID:
        return
    pending = context.bot_data.get("managebots_pending", {})
    if pending.pop(user.id, None):
        await update.message.reply_text("❌ Bot Manager action cancelled.", reply_markup=_managebots_menu_markup())
    else:
        await update.message.reply_text("ℹ️ Nothing to cancel.")


async def replacetoken_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Validate a new bot token, update .env + working_bots.json, and hot-swap live (/replacetoken)."""
    user = update.effective_user
    if not user or user.id != ADMIN_USER_ID:
        if update.message:
            await update.message.reply_text("⛔ This command is restricted to the Admin.")
        return

    env_path = DEFAULT_ENV_FILE
    db_path = _get_shared_db_path(env_path)
    wb_path = WORKING_BOTS_FILE

    args = list(context.args or [])
    if len(args) < 2:
        status_block = await format_fleet_status_from_db(db_path, env_path=env_path)
        await update.message.reply_text(
            "🔑 <b>REPLACE BANNED BOT TOKEN LIVE</b>\n\n"
            "<b>Usage:</b>\n"
            "<code>/replacetoken &lt;slot|@old_bot&gt; &lt;new_token&gt; [emoji]</code>\n\n"
            "<b>Examples:</b>\n"
            "• <code>/replacetoken 4 8123456789:AA...</code>\n"
            "• <code>/replacetoken @oldbannedbot 8123456789:AA... 🔥</code>\n\n"
            "<i>Validates via Telegram getMe, updates .env &amp; working_bots.json, "
            "and hot-starts only that bot slot without restarting the other bots.</i>\n\n"
            f"{status_block}",
            parse_mode='HTML',
        )
        return

    target_arg = args[0].strip()
    new_token = args[1].strip()
    custom_tag = " ".join(args[2:]).strip() if len(args) >= 3 else ""

    slot_info, merged, resolve_err = await resolve_target_slot(target_arg, db_path=db_path, env_path=env_path)
    if not slot_info:
        avail_lines = "\n".join(
            f"• <b>#{r['slot']}</b> {_html.escape('@' + r['username'] if r['username'] else '(unknown)')} "
            f"({_html.escape(r['status'])})"
            for r in merged[:15]
        )
        msg = f"❌ {_html.escape(resolve_err)}"
        if avail_lines:
            msg += f"\n\n<b>Known Slots:</b>\n{avail_lines}"
        await update.message.reply_text(msg, parse_mode='HTML')
        return

    target_slot = int(slot_info["slot"])
    old_token = str(slot_info.get("token") or "")
    old_username = str(slot_info.get("username") or "").strip().lstrip("@")
    norm_new = _norm_token(new_token)

    for other in merged:
        if int(other["slot"]) != target_slot and other.get("token") and _norm_token(other["token"]) == norm_new:
            other_u = f"@{other['username']}" if other.get("username") else f"Slot #{other['slot']}"
            await update.message.reply_text(
                f"⚠️ This token is already configured in <b>Slot #{other['slot']}</b> ({_html.escape(other_u)}).\n"
                "Please supply a unique bot token.",
                parse_mode='HTML',
            )
            return

    ok, bot_info, err_msg = await validate_bot_token(norm_new)
    if not ok or not bot_info:
        await update.message.reply_text(
            f"❌ <b>Token Validation Failed</b>\n\n{_html.escape(err_msg)}\n\n"
            "No changes were made to <code>.env</code> or <code>working_bots.json</code>.",
            parse_mode='HTML',
        )
        return

    new_username = str(bot_info.get("username") or "").strip().lstrip("@")
    bot_id = bot_info.get("id", "")

    env_ok, env_note = update_env_bot_token(
        target_slot=target_slot,
        old_token=old_token,
        new_token=norm_new,
        new_username=new_username,
        env_path=env_path,
    )
    if not env_ok:
        await update.message.reply_text(
            f"❌ Failed updating <code>.env</code>: {_html.escape(env_note)}",
            parse_mode='HTML',
        )
        return

    wb_action, wb_tag = upsert_bot_in_working_list(
        new_username=new_username,
        old_username=old_username,
        tag=custom_tag,
        working_bots_path=wb_path,
        default_data=DEFAULT_BOTS_DATA,
        emojis_pool=UNIQUE_BOT_EMOJIS,
    )

    try:
        cmd_id = await enqueue_replace_token_command(
            db_path=db_path,
            slot=target_slot,
            old_token=old_token,
            old_username=old_username,
            new_token=norm_new,
            new_username=new_username,
            requested_by=user.id,
        )
        fleet_alive = await is_fleet_process_alive(db_path)
        swap_line = (
            f"🚀 <b>Live Hot-Swap:</b> Queued (#{cmd_id}) — starting in ~3s without restarting other bots."
            if fleet_alive
            else f"⏸️ <b>Live Hot-Swap:</b> Queued (#{cmd_id}) — <i>fleet script appears offline; new token will run on next start.</i>"
        )
    except Exception as db_exc:
        print(f"⚠️ Failed enqueueing replace_token command: {db_exc}", flush=True)
        swap_line = f"⚠️ <b>Queue Warning:</b> Updated .env, but DB queue failed ({_html.escape(str(db_exc)[:120])})."

    old_disp = f"@{old_username}" if old_username else f"Slot #{target_slot}"
    new_disp = f"@{new_username}" if new_username else "(no username)"
    wb_labels = {
        "replaced": f"Replaced {old_disp} -> {new_disp} ({wb_tag})",
        "added": f"Added {new_disp} ({wb_tag})",
        "updated": f"Updated tag for {new_disp} ({wb_tag})",
        "already_present": f"{new_disp} already present ({wb_tag})",
        "skipped": "Skipped (no username)",
        "error": "Failed updating working_bots.json",
    }

    await update.message.reply_text(
        "✅ <b>BOT TOKEN REPLACED</b>\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        f"🤖 <b>Bot Slot:</b> #{target_slot}\n"
        f"🔄 <b>Old Bot:</b> {_html.escape(old_disp)}\n"
        f"🆕 <b>New Bot:</b> {_html.escape(new_disp)} (ID: <code>{_html.escape(str(bot_id))}</code>)\n"
        f"🔑 <b>New Token:</b> <code>{_html.escape(mask_token(norm_new))}</code>\n"
        f"⚙️ <b>.env:</b> {_html.escape(env_note)}\n"
        f"📋 <b>working_bots.json:</b> {_html.escape(wb_labels.get(wb_action, wb_action))}\n"
        f"{swap_line}",
        parse_mode='HTML',
    )

WORKING_BOTS_FILE = os.path.join(os.path.dirname(__file__), "working_bots.json")
MSG_MAP_FILE      = os.path.join(os.path.dirname(__file__), "msg_map.json")

def _get_official_channel_link() -> str:
    """Read official/fallback channel invite link strictly from .env (empty if unset)."""
    return (
        os.getenv("OFFICIAL_CHANNEL_LINK", "")
        or os.getenv("MANDATORY_CHANNEL_1_LINK", "")
    ).strip()


def _build_official_channel_markup(data: dict):
    """Build official channel inline button only when a channel link is configured."""
    channel_link = str((data or {}).get("channel_link") or _get_official_channel_link()).strip()
    if not channel_link:
        return None
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("📢 Join Official Channel 🚀", url=channel_link)]
    ])


# Default template data if working_bots.json is missing
DEFAULT_BOTS_DATA = {
    "header": "♨️ <b>Videos69 Working Bots List</b> 🤖",
    "channel_link": _get_official_channel_link(),
    "bots": [],
    "footer": "💡 <i>Dear users aap inme se kisi bhi bot se unlimited videos access kr sakte hai. Jo bot band ho uska report hame yahan message kr dia kijie 👍</i>",
    "seen_users": []
}

# Distinct single emojis for bots (no words, no brackets, single clean emoji per bot)
UNIQUE_BOT_EMOJIS = [
    "⚡",
    "🔥",
    "💎",
    "🚀",
    "👑",
    "🌟",
    "🎯",
    "🔮",
    "💫",
    "🍿",
    "🏆",
    "🌀",
    "🛡️",
    "🤖",
    "💥",
    "✨",
    "🎬",
    "🌈"
]

# In-memory cache of forward map: admin-side fwd_message_id -> original user_id
_msg_map: dict[int, int] = {}

# Robust timeouts — prevents false "Timed out" on slow connections
request = HTTPXRequest(
    connection_pool_size=8,
    connect_timeout=20.0,
    read_timeout=20.0,
    write_timeout=20.0,
    pool_timeout=10.0,
)


def load_msg_map() -> dict[str, int]:
    if os.path.exists(MSG_MAP_FILE):
        try:
            with open(MSG_MAP_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return {}


def save_msg_map(m_map: dict[str, int]):
    try:
        with open(MSG_MAP_FILE, "w", encoding="utf-8") as f:
            json.dump(m_map, f, indent=2)
    except Exception as e:
        print(f"⚠️ Error saving {MSG_MAP_FILE}: {e}")


def record_forward_map(fwd_msg_id: int, user_id: int):
    """Store forwarded message ID to user ID mapping in memory and disk."""
    _msg_map[fwd_msg_id] = user_id
    try:
        m_map = load_msg_map()
        m_map[str(fwd_msg_id)] = user_id
        if len(m_map) > 2000:
            keys = list(m_map.keys())
            for k in keys[:-2000]:
                del m_map[k]
        save_msg_map(m_map)
    except Exception as e:
        print(f"⚠️ Failed to save forward map: {e}")


def get_user_from_map(fwd_msg_id: int) -> int | None:
    """Retrieve original user ID from in-memory cache or persistent disk map."""
    if fwd_msg_id in _msg_map:
        return _msg_map[fwd_msg_id]
    m_map = load_msg_map()
    uid = m_map.get(str(fwd_msg_id))
    if uid:
        _msg_map[fwd_msg_id] = uid
        return uid
    return None


def extract_forward_sender_id(msg) -> int | None:
    """Safely extract user ID from forwarded message across all PTB versions."""
    if not msg:
        return None

    # Check forward_from (PTB < 21.0)
    try:
        forward_from = getattr(msg, 'forward_from', None)
        if forward_from and getattr(forward_from, 'id', None):
            return forward_from.id
    except Exception:
        pass

    # Check forward_origin (PTB >= 21.0)
    try:
        origin = getattr(msg, 'forward_origin', None)
        if origin:
            sender_user = getattr(origin, 'sender_user', None)
            if sender_user and getattr(sender_user, 'id', None):
                return sender_user.id
            user = getattr(origin, 'user', None)
            if user and getattr(user, 'id', None):
                return user.id
            chat = getattr(origin, 'chat', None) or getattr(origin, 'sender_chat', None)
            if chat and getattr(chat, 'id', None):
                return chat.id
    except Exception:
        pass

    return None


def load_bots_data() -> dict:
    if os.path.exists(WORKING_BOTS_FILE):
        try:
            with open(WORKING_BOTS_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception as e:
            print(f"⚠️ Error loading {WORKING_BOTS_FILE}: {e}")
    # Initialize default
    data = copy.deepcopy(DEFAULT_BOTS_DATA)
    save_bots_data(data)
    return data


def save_bots_data(data: dict):
    try:
        with open(WORKING_BOTS_FILE, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
    except Exception as e:
        print(f"❌ Error saving {WORKING_BOTS_FILE}: {e}")


def is_first_time_user(user_id: int) -> bool:
    data = load_bots_data()
    seen = set(data.get("seen_users", []))
    return user_id not in seen


def mark_user_seen(user_id: int):
    data = load_bots_data()
    seen = set(data.get("seen_users", []))
    if user_id not in seen:
        seen.add(user_id)
        data["seen_users"] = list(seen)
        save_bots_data(data)


def format_bots_message(extra_top_msg: str = "", extra_bottom_msg: str = "") -> str:
    data = load_bots_data()
    header = data.get("header", "♨️ <b>Videos69 Working Bots List</b> 🤖")
    bots = data.get("bots", [])
    footer = data.get("footer", "")

    lines = []
    if extra_top_msg:
        lines.append(extra_top_msg.strip() + "\n")

    lines.append(header)
    lines.append("")  # 1 blank line after header

    if bots:
        for idx, b in enumerate(bots, start=1):
            uname = b.get("username", "").strip()
            tag = b.get("tag", "").strip()
            if not uname.startswith("@"):
                uname = f"@{uname}"

            # Clean emoji: if tag is empty or has brackets/words, use single clean emoji
            if not tag or "(" in tag or ")" in tag:
                tag = UNIQUE_BOT_EMOJIS[(idx - 1) % len(UNIQUE_BOT_EMOJIS)]

            lines.append(f"{idx}. {uname} {tag}")
            lines.append("")  # 1 space between each bot
    else:
        lines.append("<i>(Bots will be listed here. Use the button below to join our official channel!)</i>")
        lines.append("")

    if footer:
        lines.append(footer)

    if extra_bottom_msg:
        lines.append("\n━━━━━━━━━━━━━━━━━━━━\n" + extra_bottom_msg.strip())

    return "\n".join(lines).strip()


async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user       = update.effective_user
    user_id    = user.id
    first_name = user.first_name or "there"
    bot_uname  = getattr(getattr(context, "bot", None), "username", None) or "videos69Admin_Bot"

    await record_user_bot_start(user_id, user.username, first_name, bot_username=bot_uname)

    if user_id == ADMIN_USER_ID:
        await update.message.reply_text(
            f"👨‍💼 <b>Welcome Admin!</b>\n\n"
            f"Hello {first_name}! 🙏\n\n"
            f"📨 <b>How user support works:</b>\n"
            f"1. Users send questions or error screenshots here\n"
            f"2. They are forwarded directly to you\n"
            f"3. <b>Reply</b> to any forwarded message to respond\n\n"
            f"🤖 <b>Bot Management Commands:</b>\n"
            f"🎛️ <code>/managebots</code> — Check status, add &amp; remove bots\n"
            f"📡 <code>/fleet</code> — View live status of all bot slots\n"
            f"👥 <code>/users</code> — View saved user @usernames across all bots\n"
            f"🔑 <code>/replacetoken &lt;slot|@old&gt; &lt;token&gt;</code> — Hot-swap banned bot token live\n"
            f"➕ <code>/addbot @bot [tag]</code> — Add/update bot\n"
            f"🔄 <code>/replacebot @old @new [tag]</code> — Replace banned bot\n"
            f"➖ <code>/delbot @bot</code> — Remove a bot\n"
            f"📋 <code>/bots</code> — View working bots list\n"
            f"🔗 <code>/setlink [url]</code> — Change button channel link\n"
            f"🏷️ <code>/setheader [text]</code> — Change list header\n"
            f"📝 <code>/setfooter [text]</code> — Change list footer\n"
            f"🔄 <code>/resetbots</code> — Reset to default list\n\n"
            f"✅ Waiting for user messages…",
            parse_mode='HTML'
        )
    else:
        mark_user_seen(user_id)
        support_help_text = (
            "💬 <b>Need Admin Support?</b>\n"
            "📩 Send your message or 📸 <b>error screenshot of facing issue</b> below, and our admin will reply shortly! 👇"
        )
        msg_text = format_bots_message(
            extra_top_msg=f"🙏 <b>Welcome {first_name}!</b> ✨\n",
            extra_bottom_msg=support_help_text
        )
        data = load_bots_data()
        reply_markup = _build_official_channel_markup(data)

        await update.message.reply_text(
            msg_text,
            parse_mode='HTML',
            reply_markup=reply_markup,
            disable_web_page_preview=True
        )


async def bots_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """View working bots list."""
    user = update.effective_user
    user_id = user.id
    msg_text = format_bots_message()

    data = load_bots_data()
    reply_markup = _build_official_channel_markup(data)

    await update.message.reply_text(
        msg_text,
        parse_mode='HTML',
        reply_markup=reply_markup,
        disable_web_page_preview=True
    )

    if user_id == ADMIN_USER_ID:
        await update.message.reply_text(
            "👨‍💼 <b>Admin Quick Actions:</b>\n"
            "➕ <code>/addbot @bot [tag]</code>\n"
            "🔄 <code>/replacebot @old @new [tag]</code>\n"
            "➖ <code>/delbot @bot</code>",
            parse_mode='HTML'
        )


async def addbot_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Admin command: Add a new bot or update existing bot."""
    if update.effective_user.id != ADMIN_USER_ID:
        return

    if not context.args:
        await update.message.reply_text(
            "⚠️ <b>Usage:</b>\n"
            "<code>/addbot @bot_username [emoji]</code>\n\n"
            "<b>Examples:</b>\n"
            "<code>/addbot @Videos1_69_bot ⚡</code>\n"
            "<code>/addbot @Videos2_69_bot 🔥</code>\n"
            "<code>/addbot @Videos3_69_bot</code> <i>(auto-assigns distinct emoji)</i>",
            parse_mode='HTML'
        )
        return

    bot_username = context.args[0].strip()
    if not bot_username.startswith("@"):
        bot_username = f"@{bot_username}"

    data = load_bots_data()
    bots = data.get("bots", [])

    tag = " ".join(context.args[1:]).strip() if len(context.args) > 1 else UNIQUE_BOT_EMOJIS[len(bots) % len(UNIQUE_BOT_EMOJIS)]

    updated = False
    for b in bots:
        if b.get("username", "").lower() == bot_username.lower():
            b["username"] = bot_username
            b["tag"] = tag
            updated = True
            break

    if not updated:
        bots.append({"username": bot_username, "tag": tag})

    data["bots"] = bots
    save_bots_data(data)

    action = "Updated" if updated else "Added"
    await update.message.reply_text(
        f"✅ <b>{action} working bot:</b>\n"
        f"<code>{bot_username} {tag}</code>\n\n"
        f"📊 Total working bots: <b>{len(bots)}</b>\n"
        f"Type /bots to preview the updated list.",
        parse_mode='HTML'
    )


async def replacebot_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Admin command: Replace a banned bot with a new bot."""
    if update.effective_user.id != ADMIN_USER_ID:
        return

    if len(context.args) < 2:
        await update.message.reply_text(
            "⚠️ <b>Usage:</b>\n"
            "<code>/replacebot @old_bot @new_bot [emoji]</code>\n\n"
            "<b>Example:</b>\n"
            "<code>/replacebot @old_bot @new_bot ⚡</code>",
            parse_mode='HTML'
        )
        return

    old_bot = context.args[0].strip()
    if not old_bot.startswith("@"):
        old_bot = f"@{old_bot}"

    new_bot = context.args[1].strip()
    if not new_bot.startswith("@"):
        new_bot = f"@{new_bot}"

    data = load_bots_data()
    bots = data.get("bots", [])

    custom_tag = " ".join(context.args[2:]).strip() if len(context.args) > 2 else None

    found = False
    for b in bots:
        if b.get("username", "").lower() == old_bot.lower():
            b["username"] = new_bot
            if custom_tag is not None:
                b["tag"] = custom_tag
            found = True
            break

    if not found:
        tag = custom_tag if custom_tag is not None else UNIQUE_BOT_EMOJIS[len(bots) % len(UNIQUE_BOT_EMOJIS)]
        bots.append({"username": new_bot, "tag": tag})

    data["bots"] = bots
    save_bots_data(data)

    if found:
        status_txt = f"Replaced <code>{old_bot}</code> ➔ <code>{new_bot}</code>"
    else:
        status_txt = f"Added <code>{new_bot}</code> (old bot <code>{old_bot}</code> was not in list)"

    await update.message.reply_text(
        f"✅ <b>{status_txt}</b>\n\n"
        f"📊 Total working bots: <b>{len(bots)}</b>\n"
        f"Type /bots to preview the updated list.",
        parse_mode='HTML'
    )


async def delbot_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Admin command: Remove a bot from the working list."""
    if update.effective_user.id != ADMIN_USER_ID:
        return

    if not context.args:
        await update.message.reply_text(
            "⚠️ <b>Usage:</b>\n"
            "<code>/delbot @bot_username</code>\n\n"
            "<b>Example:</b>\n"
            "<code>/delbot @old_bot</code>",
            parse_mode='HTML'
        )
        return

    bot_username = context.args[0].strip()
    if not bot_username.startswith("@"):
        bot_username = f"@{bot_username}"

    data = load_bots_data()
    bots = data.get("bots", [])

    new_bots = [b for b in bots if b.get("username", "").lower() != bot_username.lower()]

    if len(new_bots) == len(bots):
        await update.message.reply_text(
            f"⚠️ Bot <code>{bot_username}</code> was not found in the list.",
            parse_mode='HTML'
        )
        return

    data["bots"] = new_bots
    save_bots_data(data)

    await update.message.reply_text(
        f"🗑️ <b>Removed bot:</b> <code>{bot_username}</code>\n\n"
        f"📊 Total remaining working bots: <b>{len(new_bots)}</b>\n"
        f"Type /bots to preview the updated list.",
        parse_mode='HTML'
    )


async def setlink_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Admin command: Set channel link for the button."""
    if update.effective_user.id != ADMIN_USER_ID:
        return

    if not context.args:
        await update.message.reply_text(
            "⚠️ <b>Usage:</b> <code>/setlink https://t.me/+...</code>",
            parse_mode='HTML'
        )
        return

    link = context.args[0].strip()
    data = load_bots_data()
    data["channel_link"] = link
    save_bots_data(data)
    await update.message.reply_text(f"✅ Channel button link updated to:\n{link}")


async def setheader_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Admin command: Set list header."""
    if update.effective_user.id != ADMIN_USER_ID:
        return

    text = update.message.text.partition(" ")[2].strip()
    if not text:
        await update.message.reply_text(
            "⚠️ <b>Usage:</b> <code>/setheader <header text></code>",
            parse_mode='HTML'
        )
        return

    data = load_bots_data()
    data["header"] = text
    save_bots_data(data)
    await update.message.reply_text("✅ Header updated successfully!")


async def setfooter_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Admin command: Set list footer."""
    if update.effective_user.id != ADMIN_USER_ID:
        return

    text = update.message.text.partition(" ")[2].strip()
    if not text:
        await update.message.reply_text(
            "⚠️ <b>Usage:</b> <code>/setfooter <footer text></code>",
            parse_mode='HTML'
        )
        return

    data = load_bots_data()
    data["footer"] = text
    save_bots_data(data)
    await update.message.reply_text("✅ Footer updated successfully!")


async def resetbots_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Admin command: Reset bots list to default."""
    if update.effective_user.id != ADMIN_USER_ID:
        return

    data = copy.deepcopy(DEFAULT_BOTS_DATA)
    save_bots_data(data)
    await update.message.reply_text(
        "✅ Reset working bots list to default!\nType /bots to view.",
        parse_mode='HTML'
    )


async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle text, photo, and media messages from both users and admin."""
    user    = update.effective_user
    user_id = user.id
    message = update.message

    if not message:
        return

    bot_uname = getattr(getattr(context, "bot", None), "username", None) or "videos69Admin_Bot"
    sync_user_action_fast(user_id, user.username, user.first_name or "", bot_username=bot_uname)

    # Determine message type
    is_photo = bool(message.photo)
    is_text  = bool(message.text)

    # ── ADMIN PATH ────────────────────────────────────────────────────────────
    if user_id == ADMIN_USER_ID:
        if not message.reply_to_message:
            pending_action = context.bot_data.get("managebots_pending", {}).get(user_id)
            if pending_action and pending_action.get("action") == "add_bot" and is_text:
                context.bot_data["managebots_pending"].pop(user_id, None)
                res_html = await _execute_add_bot(message.text, user_id)
                await message.reply_text(res_html, parse_mode='HTML', reply_markup=_managebots_menu_markup())
                return
            await message.reply_text(
                "ℹ️ <b>How to reply to a user:</b>\n\n"
                "Simply <b>Reply</b> to their forwarded message (text, photo, or media).\n"
                "Your reply will be sent directly to them.",
                parse_mode='HTML'
            )
            return

        replied_msg_id = message.reply_to_message.message_id

        # 1. Look up user from persistent forward map
        target_user_id = get_user_from_map(replied_msg_id)

        # 2. Safe Fallback: extract from forward_from / forward_origin
        if not target_user_id:
            target_user_id = extract_forward_sender_id(message.reply_to_message)

        if not target_user_id:
            print(f"⚠️ [admin_bot] Reply to msg {replied_msg_id} — not in map")
            try:
                await message.reply_text(
                    "⚠️ <b>Cannot send reply.</b>\n\n"
                    "Could not identify the user for this message.\n"
                    "Please reply directly to their forwarded message.",
                    parse_mode='HTML'
                )
            except Exception:
                pass
            return

        # Deliver admin reply (photo, text, or any other media)
        sent_ok = False
        try:
            if is_photo:
                await context.bot.send_photo(
                    chat_id=target_user_id,
                    photo=message.photo[-1].file_id,
                    caption=(
                        f"👨‍💼 <b>Reply from Admin:</b>\n\n{message.caption}"
                        if message.caption else "👨‍💼 <b>Reply from Admin:</b>"
                    ),
                    parse_mode='HTML'
                )
            elif is_text:
                await context.bot.send_message(
                    chat_id=target_user_id,
                    text=f"👨‍💼 <b>Reply from Admin:</b>\n\n{message.text}",
                    parse_mode='HTML'
                )
            else:
                await context.bot.copy_message(
                    chat_id=target_user_id,
                    from_chat_id=message.chat_id,
                    message_id=message.message_id
                )
            sent_ok = True
            print(f"✅ Admin reply → user {target_user_id}")

        except Exception as e:
            err = str(e)
            print(f"❌ [admin_bot] Delivery failed to {target_user_id}: {err}")
            if "bot was blocked" in err.lower() or "user is deactivated" in err.lower():
                note = "The user has blocked this bot or their account is deactivated."
            elif "chat not found" in err.lower():
                note = "This user has never started a conversation with this bot."
            else:
                note = f"<code>{err}</code>"
            try:
                await message.reply_text(
                    f"❌ <b>Failed to send reply.</b>\n\n{note}",
                    parse_mode='HTML'
                )
            except Exception:
                pass
            return

        # Confirm to admin
        if sent_ok:
            try:
                await message.reply_text("✅ Reply sent!")
            except Exception:
                pass

    # ── USER PATH ─────────────────────────────────────────────────────────────
    else:
        first_name = user.first_name or "Unknown"
        data = load_bots_data()
        reply_markup = _build_official_channel_markup(data)

        # Users with hidden username can't be replied to — skip
        if not user.username:
            print(f"⚠️ [admin_bot] Skipped {first_name} ({user_id}) — no username")
            try:
                msg_text = format_bots_message(
                    extra_top_msg="⚠️ <b>Unable to forward your message to Admin.</b>\n"
                                  "Your Telegram username is hidden, so the admin cannot reply back to you.\n\n"
                                  "👉 Please set a public username in <b>Telegram Settings → Username</b> and send your message or 📸 <b>error screenshot of facing issue</b> again!\n"
                )
                await message.reply_text(
                    msg_text,
                    parse_mode='HTML',
                    reply_markup=reply_markup,
                    disable_web_page_preview=True
                )
            except Exception:
                pass
            return

        # Forward message to admin (works for text, photos, documents, etc.)
        try:
            fwd = await context.bot.forward_message(
                chat_id=ADMIN_USER_ID,
                from_chat_id=message.chat_id,
                message_id=message.message_id
            )
            # Store map persistently so admin reply can ALWAYS be routed back
            record_forward_map(fwd.message_id, user_id)

            kind = "photo" if is_photo else ("text" if is_text else "media")
            print(f"📨 Forwarded {kind} from {first_name} ({user_id}) → admin msg {fwd.message_id}")

        except Exception as e:
            print(f"❌ [admin_bot] forward_message failed for {user_id}: {e}")
            try:
                await message.reply_text(
                    "❌ <b>Error sending message.</b>\n\nPlease try again later.",
                    parse_mode='HTML'
                )
            except Exception:
                pass
            return

        # Check if 1st time user or returning user
        first_time = is_first_time_user(user_id)
        mark_user_seen(user_id)

        try:
            if first_time:
                # 1st time user: send full working bots list + confirmation
                full_promo_msg = format_bots_message(
                    extra_bottom_msg="✅ <b>Your message & screenshot have been sent to Admin!</b> 📩\n"
                                     "⏳ <i>Our support team will review and reply to you shortly.</i> 👨‍💼🙏"
                )
                await message.reply_text(
                    full_promo_msg,
                    parse_mode='HTML',
                    reply_markup=reply_markup,
                    disable_web_page_preview=True
                )
            else:
                # Returning user: concise confirmation with /bots tip
                await message.reply_text(
                    "✅ <b>Your message & screenshot have been sent to Admin!</b> 📩\n"
                    "⏳ <i>Please wait patiently, our support team will reply shortly.</i> 👨‍💼🙏\n\n"
                    "💡 <i>Tip: Type /bots anytime to view all working bots!</i>",
                    parse_mode='HTML',
                    reply_markup=reply_markup,
                    disable_web_page_preview=True
                )
        except Exception as e:
            print(f"⚠️ [admin_bot] Error sending confirmation to user {user_id}: {e}")


def main():
    print("🤖 Starting Admin Support Bot…")
    print(f"👨‍💼 Admin ID: {ADMIN_USER_ID}")

    # Ensure working_bots.json is initialized
    load_bots_data()

    try:
        application = (
            Application.builder()
            .token(ADMIN_BOT_TOKEN)
            .request(request)
            .build()
        )

        application.add_handler(CommandHandler("start", start_command))
        application.add_handler(CommandHandler("managebots", managebots_command))
        application.add_handler(CommandHandler("botmanager", managebots_command))
        application.add_handler(CommandHandler("cancel", cancel_managebots_command))
        application.add_handler(CallbackQueryHandler(managebots_callback, pattern=r"^bm_"))
        application.add_handler(CommandHandler("fleet", fleet_status_command))
        application.add_handler(CommandHandler("botstatus", fleet_status_command))
        application.add_handler(CommandHandler("users", users_command))
        application.add_handler(CommandHandler("replacetoken", replacetoken_command))
        application.add_handler(CommandHandler("bots", bots_command))
        application.add_handler(CommandHandler("botlist", bots_command))
        application.add_handler(CommandHandler("addbot", addbot_command))
        application.add_handler(CommandHandler("replacebot", replacebot_command))
        application.add_handler(CommandHandler("delbot", delbot_command))
        application.add_handler(CommandHandler("removebot", delbot_command))
        application.add_handler(CommandHandler("setlink", setlink_command))
        application.add_handler(CommandHandler("setheader", setheader_command))
        application.add_handler(CommandHandler("setfooter", setfooter_command))
        application.add_handler(CommandHandler("resetbots", resetbots_command))

        # Handle TEXT messages (excluding commands)
        application.add_handler(
            MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message)
        )
        # Handle PHOTO messages
        application.add_handler(
            MessageHandler(filters.PHOTO, handle_message)
        )
        # Handle OTHER media messages (document, video, audio, sticker, voice)
        application.add_handler(
            MessageHandler(filters.ALL & ~filters.COMMAND & ~filters.TEXT & ~filters.PHOTO, handle_message)
        )

        print("✅ Admin Support Bot is running!")
        print("📱 Bot: @videos69Admin_Bot")

        application.run_polling(
            allowed_updates=Update.ALL_TYPES,
            poll_interval=1.0,
            timeout=30,
            drop_pending_updates=True,
        )

    except Exception as e:
        print(f"\n❌ Error starting admin bot: {e}")
        print("1. Check internet connection")
        print("2. Verify ADMIN_BOT_TOKEN is correct")


if __name__ == '__main__':
    main()
